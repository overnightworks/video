"""A viewer's ICE: exactly its session's servers, and a failure that ends it alone.

A viewer whose ICE fails at once can leave the service's event loop spinning, and a
starved loop fires no timeout of its own, so those tests run the service in a process
of its own and judge it from outside.
"""

from __future__ import annotations

import asyncio
import socket
import struct
from dataclasses import dataclass, replace
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

import httpx2
import pytest
from aioice import stun
from aiortc import RTCPeerConnection

from card_identity import LOOK_NAMES, throwaway_identity
from support.runtime_support import session_terms
from support.service_support import (
    base_url_of,
    lines_in,
    running_service,
)
from support.session_support import ICE_SERVERS, session_url
from support.viewer_support import (
    Service,
    Watcher,
    offer_of,
    post_offer,
    session_at,
)
from support.wait_support import wait_until
from video_client.wire import RefusalCode
from video_service.media import ViewerEnd

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator
    from pathlib import Path

    from aiortc import RTCConfiguration

    from card_identity import Identity
    from support.viewer_support import OpenSession

pytestmark = pytest.mark.integration

_STUN_MAGIC_COOKIE = 0x2112A442
_STUN_HEADER = struct.Struct("!HHI")
_STUN_CLASS_BITS = 14


class _RecordingPeers:
    """A peer factory that notes every peer it builds and its configuration."""

    def __init__(self) -> None:
        self.configurations: list[RTCConfiguration] = []
        self.peers: list[RTCPeerConnection] = []

    def __call__(self, configuration: RTCConfiguration) -> RTCPeerConnection:
        self.configurations.append(configuration)
        peer = RTCPeerConnection(configuration)
        self.peers.append(peer)
        return peer

    def stun_servers(self) -> list[tuple[str, int] | None]:
        """The STUN server each peer's ICE connection was handed, `None` for none."""
        gatherers = [
            transceiver.sender.transport.transport.iceGatherer
            for peer in self.peers
            for transceiver in peer.getTransceivers()
        ]
        return [
            gatherer._connection.stun_server  # noqa: SLF001 - aiortc keeps it private
            for gatherer in gatherers
        ]


class _StunEgress:
    """Where the STUN packets sent from the event loop's UDP sockets go.

    Every ICE agent of the process, the service's and the test viewer's, opens its
    sockets through the loop's datagram endpoints, so this sees each STUN packet as
    it leaves its socket, and the address each socket is bound to.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.destinations: list[str] = []
        self.own_addresses: set[str] = set()
        self._open_endpoint = loop.create_datagram_endpoint
        loop.create_datagram_endpoint = self._recording_endpoint

    async def _recording_endpoint(
        self, *args: object, **options: object
    ) -> tuple[asyncio.DatagramTransport, asyncio.DatagramProtocol]:
        transport, protocol = await self._open_endpoint(*args, **options)
        self.own_addresses.add(transport.get_extra_info("sockname")[0])
        send = transport.sendto

        def sendto(data: bytes, address: tuple[str, int] | None = None) -> None:
            if _is_stun(data) and address is not None:
                self.destinations.append(address[0])
            send(data, address)

        transport.sendto = sendto
        return transport, protocol


def _is_stun(data: bytes) -> bool:
    """Whether `data` is a STUN message (RFC 8489, section 5)."""
    if len(data) < _STUN_HEADER.size:
        return False
    kind, _length, cookie = _STUN_HEADER.unpack_from(data)
    return not kind >> _STUN_CLASS_BITS and cookie == _STUN_MAGIC_COOKIE


def test_an_empty_ice_server_list_stays_empty_and_no_stun_packet_leaves_the_host(
    live: Callable[..., None],
) -> None:
    peers = _RecordingPeers()

    async def scenario(service: Service) -> None:
        egress = _StunEgress(asyncio.get_running_loop())
        session = await service.open_session()

        watcher = await service.watch(session)
        await watcher.received.until(lambda received: bool(received.video_pts))

        (configuration,) = peers.configurations
        assert configuration.iceServers == []
        assert peers.stun_servers()
        assert set(peers.stun_servers()) == {None}
        assert egress.destinations
        assert set(egress.destinations) <= egress.own_addresses

    live(scenario, terms=replace(session_terms(), peers=peers))


def test_the_session_s_ice_servers_and_policy_are_the_peer_s(
    live: Callable[..., None],
) -> None:
    peers = _RecordingPeers()

    async def scenario(service: Service) -> None:
        session = await service.open_session(update=False)
        await session.update(ICE_SERVERS, "relay")

        # A refused offer: the peer is built, and gathers nothing from relay.test.
        await service.post(session, "not an offer")

        (configuration,) = peers.configurations
        assert [
            (server.urls, server.username, server.credential)
            for server in configuration.iceServers
        ] == [
            (server["urls"], server["username"], server["credential"])
            for server in ICE_SERVERS
        ]
        assert configuration.iceTransportPolicy.value == "relay"

    live(scenario, terms=replace(session_terms(), peers=peers))


# What the service gets to answer or to write a line; a healthy one needs a fraction.
_ANSWERS_WITHIN_SECONDS: Final = 10.0


@pytest.fixture
def issuer(tmp_path: Path) -> Iterator[Identity]:
    """The throwaway issuer, its key set and looks served over its own HTTPS."""
    # A directory of its own: `process_port` writes a look file of the same name.
    directory = tmp_path / "issuer"
    directory.mkdir()
    with throwaway_identity(directory, "127.0.0.1") as identity:
        yield identity


@dataclass(frozen=True)
class _ServiceProcess:
    """A service in a process of its own, its lines and a caller it vouches for."""

    port: int
    log: Path
    headers: dict[str, str]

    async def session(self) -> OpenSession:
        """Open a session, which the caller closes."""
        url = f"ws://127.0.0.1:{self.port}{session_url(LOOK_NAMES[0])}"
        return await session_at(url, self.headers)


@pytest.fixture
def service_process(
    process_port: int,
    issuer: Identity,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[_ServiceProcess]:
    """A service process that admits one viewer a session."""
    monkeypatch.setenv("SSL_CERT_FILE", str(issuer.ca_file))
    monkeypatch.setenv("VIDEO_CONFIG_FILE", str(issuer.config_file))
    monkeypatch.setenv("VIDEO_LOOKS_FILE", str(issuer.looks_file))
    monkeypatch.setenv("VIDEO_LOOK_SOURCES", issuer.look_sources)
    monkeypatch.setenv("VIDEO_MAX_VIEWERS", "1")
    log = tmp_path / "service.log"
    with running_service(log):
        yield _ServiceProcess(process_port, log, issuer.headers())


def _turn_server(port: int) -> list[dict[str, object]]:
    return [
        {
            "urls": [f"turn:127.0.0.1:{port}?transport=tcp"],
            "username": "u",
            "credential": "c",
        }
    ]


def _no_server(port: int) -> list[dict[str, object]]:
    del port
    return []


@pytest.fixture
def refusing_port() -> Iterator[int]:
    """A loopback port that refuses every connection until the test ends."""
    with socket.socket() as held:  # bound and never listening, so no one can take it
        held.bind(("127.0.0.1", 0))
        yield held.getsockname()[1]


def _without(attribute: str) -> Callable[[str], str]:
    """A change of an offer that drops its lines of `attribute`."""

    def drop(offer: str) -> str:
        return "".join(
            line
            for line in offer.splitlines(keepends=True)
            if not line.startswith(attribute)
        )

    return drop


async def _answer(request: Awaitable[httpx2.Response]) -> httpx2.Response:
    try:
        return await request
    except httpx2.TimeoutException:
        pytest.fail("the service stopped answering")


def _line(log: Path, event: str) -> dict:
    """The first line of `event` the service writes."""
    assert wait_until(lambda: bool(lines_in(log, event)), _ANSWERS_WITHIN_SECONDS), (
        f"the service wrote no {event}"
    )
    return lines_in(log, event)[0]


@pytest.mark.parametrize(
    ("ice_servers", "policy", "offered"),
    [
        (_turn_server, "relay", str),
        (_no_server, "all", _without("a=candidate:")),
        # As Chromium sends it, even after its gathering is complete.
        (_turn_server, "relay", _without("a=end-of-candidates")),
    ],
    ids=[
        "relay-through-an-unreachable-turn-server",
        "offer-that-names-no-candidate",
        "offer-that-never-ends-its-candidates",
    ],
)
def test_a_viewer_whose_ice_fails_at_once_ends_and_frees_its_place(
    service_process: _ServiceProcess,
    refusing_port: int,
    ice_servers: Callable[[int], list[dict[str, object]]],
    policy: str,
    offered: Callable[[str], str],
) -> None:
    """WIRE-9, WIRE-10: a relay policy gathers no host candidate."""

    async def scenario() -> None:
        offer = offered(await offer_of())
        session = await service_process.session()
        async with (
            session.socket,
            httpx2.AsyncClient(
                base_url=base_url_of(service_process.port),
                timeout=_ANSWERS_WITHIN_SECONDS,
            ) as http,
        ):
            await session.update(ice_servers(refusing_port), policy)

            admitted = await _answer(
                post_offer(http, session, offer, headers=service_process.headers)
            )
            ended = _line(service_process.log, "viewer.ended")
            replacement = await _answer(
                post_offer(http, session, offer, headers=service_process.headers)
            )
            health = await _answer(http.get("/health"))

        assert admitted.status_code == HTTPStatus.CREATED, admitted.text
        assert "a=candidate:" not in admitted.text
        assert ended["ended_by"] == ViewerEnd.PEER_CLOSED
        assert replacement.status_code == HTTPStatus.CREATED, replacement.text
        assert health.status_code == HTTPStatus.OK

    asyncio.run(scenario())


def test_an_offer_that_names_no_candidate_and_does_not_end_them_still_connects(
    live: Callable[..., None],
) -> None:
    """WIRE-9: the viewer is reached through the checks its peer sends."""

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        watcher = Watcher()
        service.stack.push_async_callback(watcher.close)
        offer = _without("a=candidate:")(await watcher.offer())

        response = await service.post(session, _without("a=end-of-candidates")(offer))

        assert response.status_code == HTTPStatus.CREATED, response.text
        await watcher.accept(response.text)
        await watcher.received.until(lambda received: bool(received.video_pts))

    live(scenario)


class _SilentTurnServer:
    """A TURN server that answers the service's allocation only when told to."""

    def __init__(self) -> None:
        self._asked: asyncio.Future[tuple[stun.Message, asyncio.StreamWriter]] = (
            asyncio.get_running_loop().create_future()
        )

    async def serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._asked.set_result((stun.parse_message(await reader.read(2048)), writer))

    async def asked(self) -> None:
        """Wait for the allocation request: the service is gathering."""
        async with asyncio.timeout(_ANSWERS_WITHIN_SECONDS):
            await asyncio.shield(self._asked)

    def refuse(self) -> None:
        """Answer the allocation with an error, which ends the gathering."""
        request, writer = self._asked.result()
        response = stun.Message(
            message_method=request.message_method,
            message_class=stun.Class.ERROR,
            transaction_id=request.transaction_id,
        )
        response.attributes["ERROR-CODE"] = (500, "Server Error")
        writer.write(bytes(response))
        writer.close()


def test_a_session_that_ends_while_its_viewer_is_admitted_leaves_the_service_answering(
    service_process: _ServiceProcess,
) -> None:
    async def scenario() -> None:
        offer = await offer_of()
        turn = _SilentTurnServer()
        session = await service_process.session()
        async with (
            await asyncio.start_server(turn.serve, "127.0.0.1", 0) as server,
            session.socket,
            httpx2.AsyncClient(
                base_url=base_url_of(service_process.port),
                timeout=_ANSWERS_WITHIN_SECONDS,
            ) as http,
        ):
            port = server.sockets[0].getsockname()[1]
            await session.update(_turn_server(port), "relay")
            admitting = asyncio.create_task(
                post_offer(http, session, offer, headers=service_process.headers)
            )
            await turn.asked()

            await session.socket.close()
            _line(service_process.log, "session.ended")
            turn.refuse()
            refused = await _answer(admitting)
            health = await _answer(http.get("/health"))

        assert refused.status_code == HTTPStatus.NOT_FOUND, refused.text
        assert (
            _line(service_process.log, "viewer.ended")["reason"]
            == RefusalCode.NOT_FOUND
        )
        assert health.status_code == HTTPStatus.OK

    asyncio.run(scenario())
