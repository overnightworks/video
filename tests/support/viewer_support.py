"""A live service, its sessions over WebSocket and its viewers as aiortc peers."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import struct
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Protocol

import httpx2
from aiortc import (
    RTCConfiguration,
    RTCPeerConnection,
    RTCRtpReceiver,
    RTCSessionDescription,
)
from aiortc.mediastreams import MediaStreamError
from av.audio.frame import AudioFrame
from av.video.frame import VideoFrame
from websockets.asyncio.client import connect

from support.identity_support import valid_headers
from support.service_support import (
    READY_WITHIN_SECONDS,
    base_url_of,
    free_port,
    logged_field,
    start_service,
)
from support.session_support import sentence_events
from video_client.session_wire import SessionCreated, parse_server_event
from video_client.wire import SDP_CONTENT_TYPE, viewers_path
from video_service.config import Settings
from video_service.providers import ProviderName

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from aiortc.mediastreams import MediaStreamTrack
    from av.frame import Frame
    from av.packet import Packet
    from av.stream import Stream
    from websockets.asyncio.client import ClientConnection

    from video_service.media import Media
    from video_service.runtime import Runtime

WITHIN_SECONDS: Final = 15.0
FRAME_RATE: Final = 25
VIDEO_TICKS_PER_FRAME: Final = 90_000 // FRAME_RATE
BEEP_PEAK: Final = 20_000
TONE_HZ: Final = 1_000
_LOUD_AUDIO: Final = 2_000
_BRIGHT_LUMA: Final = 128
_LUMA_SAMPLE: Final = 64
_SAMPLE_BYTES: Final = 2


def beep(milliseconds: int, rate: int = 16_000) -> bytes:
    """Loud PCM16 mono audio of `milliseconds`: a square wave."""
    samples = rate * milliseconds // 1000
    return struct.pack(f"<{samples}h", *([BEEP_PEAK, -BEEP_PEAK] * samples)[:samples])


def tone(tone_ms: int, total_ms: int, rate: int = 16_000) -> bytes:
    """PCM16 mono audio of `total_ms`: a 1 kHz sine for `tone_ms`, then silence."""
    samples = rate * total_ms // 1000
    loud = rate * tone_ms // 1000
    return struct.pack(
        f"<{samples}h",
        *(
            int(BEEP_PEAK * math.sin(2 * math.pi * TONE_HZ * index / rate))
            if index < loud
            else 0
            for index in range(samples)
        ),
    )


def turn_server(port: int, transport: str = "tcp") -> list[dict[str, object]]:
    """An ICE configuration of one TURN server on the loopback `port`."""
    return [
        {
            "urls": [f"turn:127.0.0.1:{port}?transport={transport}"],
            "username": "u",
            "credential": "c",
        }
    ]


class Logged(logging.Handler):
    """Notes the lines written, and lets a test wait for one."""

    def __init__(self) -> None:
        """Listen from the start."""
        super().__init__(logging.INFO)
        self.records: list[logging.LogRecord] = []
        self._written = asyncio.Event()

    def emit(self, record: logging.LogRecord) -> None:
        """Keep the line and wake the waiters."""
        self.records.append(record)
        self._written.set()

    def lines(self, event: str) -> list[logging.LogRecord]:
        """The lines of `event` written so far."""
        return [record for record in self.records if record.getMessage() == event]

    async def wait_for(
        self, event: str, count: int = 1, within_seconds: float = WITHIN_SECONDS
    ) -> list[logging.LogRecord]:
        """The lines of `event` once `count` of them are written."""
        async with asyncio.timeout(within_seconds):
            while len(self.lines(event)) < count:
                self._written.clear()
                await self._written.wait()
        return self.lines(event)


@dataclass
class Received:
    """What a viewer decoded: video timestamps and brightness, audio loudness."""

    video_pts: list[int] = field(default_factory=list[int])
    bright: list[bool] = field(default_factory=list[bool])
    loud: list[bool] = field(default_factory=list[bool])
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    async def until(self, condition: Callable[[Received], bool]) -> None:
        """Wait until `condition` holds of what has arrived."""
        async with asyncio.timeout(WITHIN_SECONDS):
            while not condition(self):
                self.changed.clear()
                await self.changed.wait()


class _Track(Protocol):
    """A received track, whose frames aiortc's signature leaves partly untyped."""

    @property
    def kind(self) -> str:
        """`audio` or `video`."""
        ...

    async def recv(self) -> Frame | Packet[Stream]:
        """The next of the track."""
        ...


class Watcher:
    """A viewer: an aiortc peer that only receives."""

    def __init__(self, *, audio: int = 1, video: int = 1) -> None:
        """Offer `audio` audio and `video` video sections, all recvonly."""
        self.peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.received = Received()
        self.location = ""
        self._tasks: list[asyncio.Task[None]] = []
        self.transceivers = [
            self.peer.addTransceiver(kind, direction="recvonly")
            for kind, count in (("audio", audio), ("video", video))
            for _ in range(count)
        ]
        self.peer.on("track", self._collect)

    def prefer(self, kind: str, mime_types: list[str]) -> None:
        """Offer only the codecs of `kind` named by `mime_types`, in that order."""
        capabilities = RTCRtpReceiver.getCapabilities(kind)
        assert capabilities is not None
        codecs = capabilities.codecs
        ordered = [
            codec
            for mime in mime_types
            for codec in codecs
            if codec.mimeType.lower() == mime.lower()
        ]
        for transceiver in self.transceivers:
            if transceiver.kind == kind:
                transceiver.setCodecPreferences(ordered)

    async def offer(self) -> str:
        """The SDP offer, with this peer's candidates."""
        await self.peer.setLocalDescription(await self.peer.createOffer())
        return self.peer.localDescription.sdp

    async def accept(self, answer: str) -> None:
        """Take the service's answer; frames start to arrive."""
        await self.peer.setRemoteDescription(RTCSessionDescription(answer, "answer"))

    def _collect(self, track: MediaStreamTrack) -> None:
        self._tasks.append(asyncio.ensure_future(self._receive(track)))

    async def _receive(self, track: _Track) -> None:
        while True:
            try:
                frame = await track.recv()
            except MediaStreamError:
                return
            received = self.received
            if isinstance(frame, VideoFrame):
                luma = bytes(frame.planes[0])[:_LUMA_SAMPLE]
                assert frame.pts is not None
                received.video_pts.append(frame.pts)
                received.bright.append(sum(luma) / len(luma) > _BRIGHT_LUMA)
            else:
                assert isinstance(frame, AudioFrame)
                size = frame.samples * len(frame.layout.channels) * _SAMPLE_BYTES
                samples: tuple[int, ...] = struct.unpack(
                    f"<{size // _SAMPLE_BYTES}h", bytes(frame.planes[0])[:size]
                )
                received.loud.append(max(map(abs, samples)) > _LOUD_AUDIO)
            received.changed.set()

    async def close(self) -> None:
        """Close the peer, which tells the service."""
        await self.peer.close()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


class RecordingPeers:
    """A peer factory that notes every peer it builds and its configuration."""

    def __init__(self) -> None:
        """Has built no peer yet."""
        self.configurations: list[RTCConfiguration] = []
        self.peers: list[RTCPeerConnection] = []

    def __call__(self, configuration: RTCConfiguration) -> RTCPeerConnection:
        """Build the peer and note it."""
        self.configurations.append(configuration)
        peer = RTCPeerConnection(configuration)
        self.peers.append(peer)
        return peer


@dataclass
class OpenSession:
    """A session opened over WebSocket and its id."""

    socket: ClientConnection
    session_id: str

    async def update(
        self, ice_servers: object = (), policy: str = "all", **fields: object
    ) -> None:
        """Send `session.update` and wait for `session.updated`."""
        await self.send_update(ice_servers, policy, **fields)
        await self.socket.recv()

    async def send_update(
        self, ice_servers: object = (), policy: str = "all", **fields: object
    ) -> None:
        """Send `session.update`."""
        await self.socket.send(
            json.dumps(
                {
                    "type": "session.update",
                    "session": {
                        "ice_servers": ice_servers,
                        "ice_transport_policy": policy,
                    },
                }
                | fields
            )
        )

    async def speak(self, sentence: str, audio: bytes) -> None:
        """Queue one sentence of `audio` (16 kHz)."""
        start, end = sentence_events(sentence)
        await self.socket.send(json.dumps(start))
        await self.socket.send(audio)
        await self.socket.send(json.dumps(end))

    async def next_event(self) -> object:
        """The next server event."""
        return parse_server_event(str(await self.socket.recv()))


async def session_at(ws_url: str, headers: dict[str, str] | None = None) -> OpenSession:
    """The session opened at `ws_url`, which the caller closes."""
    socket = await connect(ws_url, additional_headers=headers or valid_headers())
    created = parse_server_event(str(await socket.recv()))
    assert isinstance(created, SessionCreated)
    return OpenSession(socket, created.session.id)


async def post_offer(
    http: httpx2.AsyncClient,
    session: OpenSession | str,
    offer: str | bytes | AsyncIterator[bytes],
    *,
    headers: dict[str, str] | None = None,
    content_type: str = SDP_CONTENT_TYPE,
) -> httpx2.Response:
    """POST `offer` to the viewers of `session` over `http`."""
    session_id = session if isinstance(session, str) else session.session_id
    return await http.post(
        viewers_path(session_id),
        content=offer,
        headers=(valid_headers() if headers is None else headers)
        | {"Content-Type": content_type},
    )


@dataclass
class Service:
    """A running service: its address, its sessions and the peers of the scenario."""

    runtime: Runtime
    stop: asyncio.Event
    base_url: str
    ws_url: str
    http: httpx2.AsyncClient
    logged: Logged
    stack: AsyncExitStack

    def media_of(self, session: OpenSession) -> Media:
        """The media of the open `session`."""
        place = self.runtime.session(session.session_id)
        assert place is not None
        return place.media

    def viewer_ends(self) -> list[str]:
        """What ended each viewer, in the order of the `viewer.ended` lines."""
        return [
            str(logged_field(line, "ended_by"))
            for line in self.logged.lines("viewer.ended")
        ]

    async def open_session(
        self, headers: dict[str, str] | None = None, *, update: bool = True
    ) -> OpenSession:
        """Open a session; `update` sends a `session.update` with no ICE servers."""
        session = await session_at(self.ws_url, headers)
        self.stack.push_async_callback(session.socket.close)
        if update:
            await session.update()
        return session

    async def post(
        self,
        session: OpenSession | str,
        offer: str | bytes | AsyncIterator[bytes],
        *,
        headers: dict[str, str] | None = None,
        content_type: str = SDP_CONTENT_TYPE,
    ) -> httpx2.Response:
        """POST `offer` to the viewers of `session`."""
        return await post_offer(
            self.http, session, offer, headers=headers, content_type=content_type
        )

    async def watch(self, session: OpenSession, **sections: int) -> Watcher:
        """A connected viewer of `session`."""
        watcher = Watcher(**sections)
        self.stack.push_async_callback(watcher.close)
        response = await self.post(session, await watcher.offer())
        assert response.status_code == httpx2.codes.CREATED, response.text
        await watcher.accept(response.text)
        watcher.location = response.headers["Location"]
        return watcher


async def run_live(
    runtime: Runtime,
    scenario: Callable[[Service], Awaitable[None]],
    *,
    drain_seconds: float = 5.0,
) -> None:
    """Run `scenario` against `runtime` served the way the process serves it."""
    settings = Settings(
        provider=ProviderName.FAKE, port=free_port(), drain_seconds=drain_seconds
    )
    stop = asyncio.Event()
    serving, ws_url = await start_service(runtime, settings, stop)
    logged = Logged()
    root = logging.getLogger()
    level = root.level
    root.addHandler(logged)
    root.setLevel(min(level, logging.INFO) if level else logging.INFO)
    try:
        async with (
            AsyncExitStack() as stack,
            httpx2.AsyncClient(
                base_url=base_url_of(settings.port),
                timeout=READY_WITHIN_SECONDS,
            ) as http,
        ):
            service = Service(
                runtime,
                stop,
                base_url_of(settings.port),
                ws_url,
                http,
                logged,
                stack,
            )
            await scenario(service)
    finally:
        root.removeHandler(logged)
        root.setLevel(level)
        stop.set()
        await serving


async def offer_of(
    *,
    audio: int = 1,
    video: int = 1,
    audio_codecs: list[str] | None = None,
    video_codecs: list[str] | None = None,
) -> str:
    """An offer with `audio` audio and `video` video sections, all recvonly."""
    watcher = Watcher(audio=audio, video=video)
    if audio_codecs is not None:
        watcher.prefer("audio", audio_codecs)
    if video_codecs is not None:
        watcher.prefer("video", video_codecs)
    try:
        return await watcher.offer()
    finally:
        await watcher.close()
