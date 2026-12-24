"""A session that has ended frees its place for the next upgrade."""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import replace
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from aiortc import RTCPeerConnection
from video_provider_fake import FakeBehaviour, FakeProvider
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from support.clock_support import FakeClock
from support.identity_support import valid_headers
from support.images import picture
from support.runtime_support import session_terms
from support.scripted_session import SessionScenario, play, scripted
from support.service_support import (
    READY_WITHIN_SECONDS,
    base_url_of,
    free_port,
    health_of,
    open_session,
    speak,
    start_service,
)
from support.wait_support import until
from video_service.config import Settings
from video_service.providers import ProviderName
from video_service.runtime import Pacing

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from websockets.asyncio.client import ClientConnection

    from support.look_server import LookServer
    from support.runtime_support import BuildRuntime
    from support.viewer_support import Service
    from video_client.wire import Health

pytestmark = pytest.mark.integration

_STILL_WAITING_SECONDS = 0.3
_MAX_LAG_MS = 150


class _Service:
    """The started service, whose provider holds a sentence's last frames at `gate`."""

    def __init__(
        self, url: str, port: int, provider: FakeProvider, gate: threading.Event
    ) -> None:
        self.url = url
        self.provider = provider
        self.gate = gate
        self._port = port

    async def open_holding_a_call(self) -> ClientConnection:
        """Open a session and speak a sentence whose last frames wait for the gate."""
        session = await open_session(self.url)
        await speak(session, "held", 100)
        held = self.provider.sessions[-1].finishing
        assert await asyncio.to_thread(held.wait, READY_WITHIN_SECONDS)
        return session

    async def leave_holding_a_call(self) -> Health:
        """Open a session as above, close it, and read health once it counts zero."""
        leaving = await self.open_holding_a_call()
        await leaving.close()

        async def health_without_open_sessions() -> Health | None:
            health = await asyncio.to_thread(health_of, base_url_of(self._port))
            return health if health and health.sessions.open == 0 else None

        async with asyncio.timeout(READY_WITHIN_SECONDS):
            return await until(health_without_open_sessions, poll_seconds=0.01)

    def upgrade(self) -> asyncio.Task[ClientConnection]:
        """Start an upgrade, which the caller awaits."""
        return _upgrading(self.url)


def _upgrading(url: str) -> asyncio.Task[ClientConnection]:
    async def upgraded() -> ClientConnection:
        return await connect(url, additional_headers=valid_headers())

    return asyncio.create_task(upgraded())


type Scenario = Callable[[_Service], Awaitable[None]]


@pytest.fixture
def run_on_service(
    source: LookServer, build_runtime: BuildRuntime
) -> Callable[[Scenario], None]:
    """Run a scenario on the service over a real socket, with one place."""

    async def serve(scenario: Scenario) -> None:
        gate = threading.Event()
        provider = FakeProvider(FakeBehaviour(finish_gate=gate))
        runtime = build_runtime(
            {"mozart": source.host("mozart.png", picture().data)},
            provider=provider,
            terms=session_terms(max_sessions=1, max_lag_ms=60_000),
        )
        settings = Settings(provider=ProviderName.FAKE, port=free_port())
        stop = asyncio.Event()
        serving, url = await start_service(runtime, settings, stop)
        try:
            await scenario(_Service(url, settings.port, provider, gate))
        finally:
            gate.set()
            stop.set()
            await serving

    return lambda scenario: asyncio.run(serve(scenario))


async def _still_waiting(upgrade: asyncio.Task[ClientConnection]) -> bool:
    done, _ = await asyncio.wait({upgrade}, timeout=_STILL_WAITING_SECONDS)
    return not done


async def _admitted_once_free(service: _Service) -> ClientConnection:
    """Upgrade until admitted: a session whose client left is open until it sees so."""

    async def upgraded_unless_busy() -> ClientConnection | None:
        try:
            return await service.upgrade()
        except InvalidStatus as refused:
            if refused.response.status_code != HTTPStatus.TOO_MANY_REQUESTS:
                raise
            return None

    return await until(upgraded_unless_busy)


def test_an_upgrade_after_a_session_ended_waits_for_its_place(
    run_on_service: Callable[[Scenario], None],
) -> None:
    """WIRE-3."""
    outcome: list[object] = []

    async def scenario(service: _Service) -> None:
        await service.leave_holding_a_call()
        upgrade = service.upgrade()
        outcome.append(await _still_waiting(upgrade))
        service.gate.set()
        async with asyncio.timeout(READY_WITHIN_SECONDS):
            admitted = await upgrade
        outcome.append(json.loads(await admitted.recv())["type"])
        await admitted.close()

    run_on_service(scenario)

    assert outcome == [True, "session.created"]


def test_health_counts_no_open_session_while_an_ended_one_holds_its_place(
    run_on_service: Callable[[Scenario], None],
) -> None:
    """WIRE-12."""
    outcome: list[object] = []

    async def scenario(service: _Service) -> None:
        health = await service.leave_holding_a_call()
        outcome.extend([health.sessions.open, service.provider.sessions[0].closed])

    run_on_service(scenario)

    assert outcome == [0, False]


def test_only_one_of_two_waiting_upgrades_takes_the_freed_place(
    run_on_service: Callable[[Scenario], None],
) -> None:
    """WIRE-3."""
    outcome: list[object] = []

    async def scenario(service: _Service) -> None:
        await service.leave_holding_a_call()
        upgrades = [service.upgrade(), service.upgrade()]
        outcome.extend([await _still_waiting(upgrade) for upgrade in upgrades])
        service.gate.set()
        async with asyncio.timeout(READY_WITHIN_SECONDS):
            results = await asyncio.gather(*upgrades, return_exceptions=True)
        admitted = [result for result in results if not isinstance(result, Exception)]
        refused = [result for result in results if isinstance(result, InvalidStatus)]
        outcome.extend([len(admitted), [late.response.status_code for late in refused]])
        for session in admitted:
            await session.close()

    run_on_service(scenario)

    assert outcome == [True, True, 1, [HTTPStatus.TOO_MANY_REQUESTS]]


def test_an_upgrade_while_a_live_session_holds_the_place_is_busy(
    run_on_service: Callable[[Scenario], None],
) -> None:
    """WIRE-3."""
    outcome: list[int] = []

    async def scenario(service: _Service) -> None:
        live = await connect(service.url, additional_headers=valid_headers())
        await live.recv()
        async with asyncio.timeout(READY_WITHIN_SECONDS):
            with pytest.raises(InvalidStatus) as refused:
                await service.upgrade()
        outcome.append(refused.value.response.status_code)
        await live.close()

    run_on_service(scenario)

    assert outcome == [HTTPStatus.TOO_MANY_REQUESTS]


def test_a_waiting_upgrade_whose_client_left_gives_the_place_to_the_next_one(
    run_on_service: Callable[[Scenario], None],
) -> None:
    """WIRE-3."""
    outcome: list[object] = []

    async def scenario(service: _Service) -> None:
        await service.leave_holding_a_call()
        gone = service.upgrade()
        outcome.append(await _still_waiting(gone))
        gone.cancel()
        service.gate.set()
        async with asyncio.timeout(READY_WITHIN_SECONDS):
            admitted = await _admitted_once_free(service)
        outcome.append(json.loads(await admitted.recv())["type"])
        await admitted.close()

    run_on_service(scenario)

    assert outcome == [True, "session.created"]


def test_the_place_counts_open_until_the_session_has_closed_its_socket() -> None:
    """WIRE-3."""
    clock = FakeClock()
    socket = scripted([{"type": "no.such.event"}], sentences=0)
    seen: list[int | None] = []

    play(
        socket,
        SessionScenario(
            provider=FakeProvider(FakeBehaviour(sleep=clock.advance)),
            pacing=clock.pacing,
            max_lag_ms=_MAX_LAG_MS,
            end=lambda: seen.append(socket.close_code),
        ),
    )

    assert seen == [socket.close_code]
    assert socket.close_code is not None


def test_a_session_whose_client_left_counts_open_no_more_while_its_viewers_wind_down(
    live: Callable[..., None],
) -> None:
    """WIRE-3."""
    winding_down = asyncio.Event()
    release = asyncio.Event()
    open_sessions: list[int] = []

    class Winding(RTCPeerConnection):
        async def close(self) -> None:
            winding_down.set()
            await release.wait()
            await super().close()

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        await service.watch(session)
        await session.socket.close()
        try:
            async with asyncio.timeout(READY_WITHIN_SECONDS):
                await winding_down.wait()
                health = await asyncio.to_thread(health_of, service.base_url)
            assert health is not None
            open_sessions.append(health.sessions.open)
        finally:
            release.set()

    live(scenario, terms=replace(session_terms(), peers=Winding))

    assert open_sessions == [0]


def test_an_upgrade_after_its_client_left_waits_while_the_session_winds_down(
    live: Callable[..., None],
) -> None:
    """WIRE-3."""
    hold_next_frame = asyncio.Event()
    holding = asyncio.Event()
    winding_down = asyncio.Event()
    release = asyncio.Event()
    outcome: list[object] = []

    async def frame_wait(seconds: float) -> None:
        if not hold_next_frame.is_set():
            await asyncio.sleep(seconds)
            return
        hold_next_frame.clear()
        holding.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            winding_down.set()
            await release.wait()
            raise

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        hold_next_frame.set()
        try:
            async with asyncio.timeout(READY_WITHIN_SECONDS):
                await holding.wait()
                await session.socket.close()
                await winding_down.wait()
                health = await asyncio.to_thread(health_of, service.base_url)
                assert health is not None
                upgrade = _upgrading(service.ws_url)
                outcome.extend([health.sessions.open, await _still_waiting(upgrade)])
                release.set()
                admitted = await upgrade
            outcome.append(json.loads(await admitted.recv())["type"])
            await admitted.close()
        finally:
            release.set()

    live(
        scenario,
        terms=session_terms(
            max_sessions=1, max_lag_ms=60_000, pacing=Pacing(sleep=frame_wait)
        ),
    )

    assert outcome == [0, True, "session.created"]
