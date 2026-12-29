"""A viewer ends alone or with its session, and the session goes on."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from http import HTTPStatus
from typing import TYPE_CHECKING, override

import pytest
from aiortc import RTCPeerConnection
from logline import Outcome

from support.identity_support import valid_headers
from support.runtime_support import session_terms
from support.service_support import logged_field
from support.viewer_support import (
    WITHIN_SECONDS,
    RecordingPeers,
    Service,
    beep,
    offer_of,
)
from video_client.session_wire import (
    OutputAudioBufferStarted,
    OutputAudioBufferStopped,
)
from video_service.media import ViewerEnd
from video_service.runtime import Pacing

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from aiortc import RTCSessionDescription

    from support.viewer_support import OpenSession

pytestmark = pytest.mark.integration

_FRAMES_AFTER = 5
_SPOKEN_MS = 200
# Every frame's wait is shorter than this, every wait for a connection longer.
_LONGER_THAN_A_FRAME_SECONDS = 1.0


class _ConnectTime:
    """A pacing whose frames are real and whose viewers' time the test runs out."""

    def __init__(self) -> None:
        self.running = 0
        self._started = asyncio.Event()
        self._over = asyncio.Event()
        self.pacing = Pacing(sleep=self._sleep)

    async def _sleep(self, seconds: float) -> None:
        if seconds < _LONGER_THAN_A_FRAME_SECONDS:
            await asyncio.sleep(seconds)
            return
        self.running += 1
        self._started.set()
        try:
            await self._over.wait()
        finally:
            self.running -= 1

    async def until_running(self, viewers: int) -> None:
        """Wait until the time of `viewers` viewers is running."""
        async with asyncio.timeout(WITHIN_SECONDS):
            while self.running != viewers:
                self._started.clear()
                await self._started.wait()

    def run_out(self) -> None:
        """End every time that is running now."""
        over, self._over = self._over, asyncio.Event()
        over.set()


def test_a_viewer_whose_peer_closes_ends_and_the_session_keeps_serving_the_others(
    live: Callable[..., None],
) -> None:
    async def scenario(service: Service) -> None:
        session = await service.open_session()
        leaving = await service.watch(session)
        staying = await service.watch(session)
        await staying.received.until(lambda got: len(got.video_pts) >= 1)

        await leaving.close()
        await service.logged.wait_for("viewer.ended")
        seen = len(staying.received.video_pts)
        await staying.received.until(
            lambda got: len(got.video_pts) >= seen + _FRAMES_AFTER
        )
        replacement = await service.post(session, await offer_of())

        assert service.viewer_ends() == [ViewerEnd.PEER_CLOSED]
        assert replacement.status_code == HTTPStatus.CREATED

    live(scenario, terms=session_terms(max_viewers=2))


def test_a_sentence_still_starts_and_stops_after_the_last_viewer_has_left(
    live: Callable[..., None],
) -> None:
    """WIRE-7."""

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        viewer = await service.watch(session)
        await viewer.received.until(lambda got: len(got.video_pts) >= 1)
        await viewer.close()
        await service.logged.wait_for("viewer.ended")

        await session.speak("s1", beep(_SPOKEN_MS))

        assert isinstance(await session.next_event(), OutputAudioBufferStarted)
        assert isinstance(await session.next_event(), OutputAudioBufferStopped)

    live(scenario)


async def _disconnects(session: OpenSession, service: Service) -> None:
    del service
    await session.socket.close()


async def _fails(session: OpenSession, service: Service) -> None:
    del service
    await session.socket.send(json.dumps({"type": "no.such.event"}))


async def _drains(session: OpenSession, service: Service) -> None:
    del session
    service.runtime.begin_drain()


@pytest.mark.parametrize(
    "ending",
    [_disconnects, _fails, _drains],
    ids=["the client's disconnect", "a failure", "the drain's 1012"],
)
def test_every_viewer_ends_with_its_session(
    live: Callable[..., None],
    ending: Callable[[OpenSession, Service], Awaitable[None]],
) -> None:
    async def scenario(service: Service) -> None:
        session = await service.open_session()
        first = await service.watch(session)
        second = await service.watch(session)
        await first.received.until(lambda got: len(got.video_pts) >= 1)
        await second.received.until(lambda got: len(got.video_pts) >= 1)

        await ending(session, service)

        await service.logged.wait_for("viewer.ended", 2)
        assert service.viewer_ends() == [ViewerEnd.SESSION_ENDED] * 2

    live(scenario)


def test_a_viewer_whose_answer_is_never_applied_ends_when_its_time_runs_out(
    live: Callable[..., None],
) -> None:
    """WIRE-9."""
    connect_time = _ConnectTime()
    peers = RecordingPeers()

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        unapplied = await service.post(session, await offer_of())
        await connect_time.until_running(1)

        connect_time.run_out()
        (line,) = await service.logged.wait_for("viewer.ended")
        closed = peers.peers[0].connectionState
        deleted = await service.http.delete(
            unapplied.headers["Location"], headers=valid_headers()
        )
        replacement = await service.post(session, await offer_of())

        assert logged_field(line, "outcome") == Outcome.OK
        assert service.viewer_ends() == [ViewerEnd.NEVER_CONNECTED]
        assert closed == "closed"
        assert deleted.status_code == HTTPStatus.NOT_FOUND
        assert replacement.status_code == HTTPStatus.CREATED

    terms = session_terms(max_viewers=1, pacing=connect_time.pacing)
    live(scenario, terms=replace(terms, peers=peers))


def test_the_time_to_connect_starts_only_once_the_service_has_gathered(
    live: Callable[..., None],
) -> None:
    """WIRE-9."""
    connect_time = _ConnectTime()
    gathering = asyncio.Event()
    gathered = asyncio.Event()

    class Gathering(RTCPeerConnection):
        @override
        async def setLocalDescription(
            self, sessionDescription: RTCSessionDescription | None = None
        ) -> None:
            gathering.set()
            await gathered.wait()
            await super().setLocalDescription(sessionDescription)

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        posting = asyncio.create_task(service.post(session, await offer_of()))
        async with asyncio.timeout(WITHIN_SECONDS):
            await gathering.wait()
        running_while_gathering = connect_time.running
        gathered.set()
        answered = await posting
        await connect_time.until_running(1)

        assert running_while_gathering == 0
        assert answered.status_code == HTTPStatus.CREATED

    terms = session_terms(pacing=connect_time.pacing)
    live(scenario, terms=replace(terms, peers=Gathering))


def test_the_time_to_connect_ends_no_viewer_that_is_connected(
    live: Callable[..., None],
) -> None:
    """WIRE-9."""
    connect_time = _ConnectTime()

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        connected = await service.watch(session)
        await connected.received.until(lambda got: len(got.video_pts) >= 1)
        await service.post(session, await offer_of())
        await connect_time.until_running(2)

        connect_time.run_out()
        await service.logged.wait_for("viewer.ended")
        seen = len(connected.received.video_pts)
        await connected.received.until(
            lambda got: len(got.video_pts) >= seen + _FRAMES_AFTER
        )

        assert service.viewer_ends() == [ViewerEnd.NEVER_CONNECTED]

    live(scenario, terms=session_terms(pacing=connect_time.pacing))


def test_a_viewer_that_ends_before_its_time_runs_out_ends_once_and_leaves_no_wait(
    live: Callable[..., None],
) -> None:
    """WIRE-9."""
    connect_time = _ConnectTime()

    async def scenario(service: Service) -> None:
        staying = await service.open_session()
        leaving = await service.open_session()
        deleted = await service.post(staying, await offer_of())
        await service.post(leaving, await offer_of())
        await connect_time.until_running(2)

        await service.http.delete(deleted.headers["Location"], headers=valid_headers())
        await service.logged.wait_for("viewer.ended")
        await leaving.socket.close()
        await service.logged.wait_for("viewer.ended", 2)
        left_running = connect_time.running
        # A third viewer, whose line shows that the time has run out.
        await service.post(staying, await offer_of())
        await connect_time.until_running(1)
        connect_time.run_out()
        await service.logged.wait_for("viewer.ended", 3)

        assert left_running == 0
        assert service.viewer_ends() == [
            ViewerEnd.DELETED,
            ViewerEnd.SESSION_ENDED,
            ViewerEnd.NEVER_CONNECTED,
        ]

    live(scenario, terms=session_terms(pacing=connect_time.pacing))
