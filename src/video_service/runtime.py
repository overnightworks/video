"""The runtime: the provider, the looks, and the one readiness they share.

`load` runs once at start, on a thread of its own, while the service already
answers health: it starts the provider, then fetches and prepares each look. Nothing
is ready until `load` ends, since no session could open before. A look that fails
stays not ready and the others serve; a provider that fails leaves every look not
ready.

A session takes a place while it runs and keeps it until its provider session is
closed: `open_session` checks the look and the limit in the order the wire refuses
them, and an upgrade that finds every place held by sessions that have ended waits for
one to be given back. `begin_drain` stops new places and new viewers and tells every
open session to finish. `enrol` makes an open session findable
by its id, for the route of its viewers.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Final

from aiortc import RTCPeerConnection
from logline import StepTimer
from video_provider_contract import ProviderFailedError

from video_client.wire import (
    Health,
    LookHealth,
    ProviderHealth,
    RefusalCode,
    SessionsHealth,
    Verb,
    VideoFormat,
)
from video_service.card import card_memory_mb
from video_service.looks import (
    LookFailure,
    LookLimits,
    LookRefusedError,
    fetch_image,
    read_look_file,
)
from video_service.providers import provider_for

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from video_provider_contract import Provider, ProviderInfo, ProviderSession

    from video_service.config import Settings
    from video_service.looks import LookSource
    from video_service.media import PeerFactory
    from video_service.providers import ProviderName
    from video_service.session import Session

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SessionLimits:
    """The bounds every session keeps."""

    max_queued_audio_seconds: float
    max_lag_ms: int
    max_viewers: int


@dataclass(frozen=True, slots=True)
class Offer:
    """What a started provider plays and draws, as the wire names it."""

    plays: tuple[Verb, ...]
    video: VideoFormat


def offer_of(info: ProviderInfo) -> Offer:
    """The wire's form of what a provider reported, the one place it is mapped."""
    return Offer(
        plays=tuple(Verb(verb.value) for verb in info.plays),
        video=VideoFormat(
            width=info.video.width,
            height=info.video.height,
            frame_rate=info.video.frame_rate,
        ),
    )


@dataclass(frozen=True, slots=True)
class Pacing:
    """The session's clock: its time, and its waits for a frame and a viewer."""

    now: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


REAL_TIME: Final = Pacing()


@dataclass(frozen=True, slots=True)
class SessionTerms:
    """What every session keeps: how many run, their bounds, clock and peers."""

    max_sessions: int
    limits: SessionLimits
    pacing: Pacing = REAL_TIME
    peers: PeerFactory = RTCPeerConnection


@dataclass(frozen=True, slots=True)
class ProviderSeat:
    """The provider a runtime offers: its catalogue name, itself, its failure."""

    name: ProviderName
    provider: Provider
    failed: Callable[[], bool] = lambda: False


@dataclass(frozen=True, slots=True)
class PlaceHooks:
    """What a place calls back into its runtime: the drain it watches, end, release."""

    draining: asyncio.Event
    end: Callable[[], None]
    release: Callable[[], None]


def settle[Result](outcome: Future[Result], work: Callable[[], Result]) -> None:
    """Run `work` and give `outcome` its result, or the error it raised.

    The error goes to whoever awaits `outcome`; the thread that runs this survives it.
    """
    try:
        outcome.set_result(work())
    except Exception as error:  # noqa: BLE001 - handed to the waiting future
        outcome.set_exception(error)


def in_daemon_thread[Result](work: Callable[[], Result], name: str) -> Future[Result]:
    """Run `work` on a daemon thread, which never holds the process back at its exit.

    A call on the loop's default executor would: `asyncio.run` joins it at the end.
    The work always runs: the future is running before the thread starts, so a waiter
    that is cancelled drops the result instead of the work.
    """
    outcome: Future[Result] = Future()
    outcome.set_running_or_notify_cancel()

    threading.Thread(
        target=settle, args=(outcome, work), daemon=True, name=name
    ).start()
    return outcome


class ProviderThread:
    """The daemon thread that makes one session's provider calls one at a time.

    A daemon, so a call that never returns holds back neither the end of its session
    nor the exit of the process.
    """

    def __init__(self) -> None:
        """Start the thread, which waits for its first call."""
        self._jobs: queue.SimpleQueue[Callable[[], None] | None] = queue.SimpleQueue()
        threading.Thread(target=self._run, daemon=True, name="provider").start()

    def submit[Result](self, work: Callable[[], Result]) -> Future[Result]:
        """Queue `work`; cancelling its future before its turn drops it."""
        outcome: Future[Result] = Future()
        self._jobs.put(partial(self._call, work, outcome))
        return outcome

    def stop(self) -> None:
        """End the thread once the calls queued before this one are done."""
        self._jobs.put(None)

    def _run(self) -> None:
        while (job := self._jobs.get()) is not None:
            job()

    def _call[Result](
        self, work: Callable[[], Result], outcome: Future[Result]
    ) -> None:
        if not outcome.set_running_or_notify_cancel():
            return
        settle(outcome, work)


class Place:
    """A session's place: its provider session, until `release`."""

    def __init__(
        self,
        *,
        session: ProviderSession,
        worker: ProviderThread,
        video: VideoFormat,
        terms: SessionTerms,
        hooks: PlaceHooks,
    ) -> None:
        """Hold the open provider session, the thread that calls it, and its format."""
        self.session = session
        self.worker = worker
        self.video = video
        self.limits = terms.limits
        self.pacing = terms.pacing
        self.peers = terms.peers
        self.draining = hooks.draining
        self._end = hooks.end
        self._release = hooks.release
        self._ended = False

    def end(self) -> None:
        """Note that the session has ended: it counts open no more, its place stays."""
        if not self._ended:
            self._ended = True
            self._end()

    def release(self) -> None:
        """Give the place back, the session ended or not."""
        self.end()
        self._release()


class Runtime:
    """What the service offers now, and how far its start has come."""

    def __init__(
        self,
        *,
        seat: ProviderSeat,
        looks: Mapping[str, LookSource],
        limits: LookLimits,
        terms: SessionTerms,
        memory_probe: Callable[[], int] = card_memory_mb,
    ) -> None:
        """Offer the keys of `looks`, none of them ready until `load` ends."""
        self._seat = seat
        self._looks = dict(looks)
        self._limits = limits
        self._terms = terms
        self._memory_probe = memory_probe
        self._lock = threading.Lock()
        self._offer: Offer | None = None
        self._ready_looks: set[str] = set()
        self._held = 0
        self._open = 0
        self._given_back = asyncio.Event()
        self._sessions: dict[str, Session] = {}
        self._draining = False
        self._drain_begun = asyncio.Event()
        self._idle = asyncio.Event()

    @classmethod
    def from_settings(cls, settings: Settings) -> Runtime:
        """Compose what `VIDEO_PROVIDER` and the look file name; a bad file raises."""
        looks = (
            {} if settings.looks_file is None else read_look_file(settings.looks_file)
        )
        provider = provider_for(settings)
        return cls(
            seat=ProviderSeat(
                name=settings.provider,
                provider=provider,
                failed=lambda: provider.failed,
            ),
            looks=looks,
            limits=LookLimits(
                sources=settings.look_sources,
                max_bytes=settings.look_max_bytes,
                max_pixels=settings.look_max_pixels,
            ),
            terms=SessionTerms(
                max_sessions=settings.max_sessions,
                limits=SessionLimits(
                    max_queued_audio_seconds=settings.max_queued_audio_seconds,
                    max_lag_ms=settings.max_lag_ms,
                    max_viewers=settings.max_viewers,
                ),
            ),
        )

    @property
    def provider_name(self) -> str:
        """The catalogue name of the provider this instance runs."""
        return self._seat.name.value

    def load(self) -> None:
        """Start the provider, then prepare each look once; return when that is over."""
        info = self._start_provider()
        if info is not None:
            for name, source in self._looks.items():
                self._prepare(name, source)
        with self._lock:
            self._offer = None if info is None else offer_of(info)

    def _start_provider(self) -> ProviderInfo | None:
        with StepTimer(
            "provider_load.ended", logger, provider=self._seat.name.value
        ) as step:
            try:
                return self._seat.provider.start()
            except ProviderFailedError:
                step.fail("provider_failed")
                return None

    def _prepare(self, name: str, source: LookSource) -> None:
        with StepTimer("look_preparation.ended", logger, look=name) as step:
            step.handled()
            try:
                image = fetch_image(source, self._limits)
                self._seat.provider.prepare(name, image)
            except LookRefusedError as refused:
                step.fail(refused.failure.value)
            except ProviderFailedError:
                step.fail(LookFailure.PROVIDER_FAILED.value)
            else:
                with self._lock:
                    self._ready_looks.add(name)

    def close(self) -> None:
        """Release the provider."""
        self._seat.provider.close()

    async def open_session(self, look: str) -> Place | RefusalCode:
        """A place on `look`, or the refusal, checked in the order the wire names."""
        while True:
            with self._lock:
                admitted = self._admit(look)
                given_back = self._given_back
            if admitted is not None:
                break
            await given_back.wait()
        if isinstance(admitted, RefusalCode):
            return admitted
        # The session's own daemon thread, since a call stuck on the loop's default
        # executor would hold back the exit of `asyncio.run`.
        worker = ProviderThread()
        try:
            session = await asyncio.wrap_future(
                worker.submit(partial(self._seat.provider.open_session, look))
            )
        except ProviderFailedError:
            worker.stop()
            self._end_session()
            self._give_back()
            return RefusalCode.UNAVAILABLE
        return Place(
            session=session,
            worker=worker,
            video=admitted,
            terms=self._terms,
            hooks=PlaceHooks(
                draining=self._drain_begun,
                end=self._end_session,
                release=self._give_back,
            ),
        )

    def enrol(self, session_id: str, session: Session) -> Callable[[], None]:
        """Make `session` findable by its id; the returned call withdraws it."""
        self._sessions[session_id] = session

        def withdraw() -> None:
            self._sessions.pop(session_id, None)

        return withdraw

    def session(self, session_id: str) -> Session | None:
        """The open session with this id, if any."""
        return self._sessions.get(session_id)

    @property
    def accepts_viewers(self) -> bool:
        """Whether a new viewer is admitted: not while the service drains."""
        with self._lock:
            return not self._draining

    def begin_drain(self) -> None:
        """Stop new sessions, report not ready, and tell the open sessions to finish."""
        with self._lock:
            self._draining = True
            self._drain_begun.set()
            if self._held == 0:
                self._idle.set()

    async def wait_idle(self) -> None:
        """Return once the drain has begun and no place is held."""
        await self._idle.wait()

    def _admit(self, look: str) -> VideoFormat | RefusalCode | None:
        """Take a place on `look` and return the picture it draws, or refuse.

        Returns `None` only while the look is known and ready, the service serves and
        is not draining, fewer sessions are open than the most admitted, and every
        place is held, some by ended sessions. Such a place comes back once its
        provider session closes, once the close outlasts the lag limit, or at once
        when the session is cut.
        """
        offer = self._serving()
        if look not in self._looks:
            return RefusalCode.INVALID_REQUEST
        if self._draining or offer is None or look not in self._ready_looks:
            return RefusalCode.UNAVAILABLE
        if self._open >= self._terms.max_sessions:
            return RefusalCode.BUSY
        if self._held >= self._terms.max_sessions:
            return None
        self._open += 1
        self._held += 1
        return offer.video

    def _serving(self) -> Offer | None:
        """What the provider offers; `None` before its start and after its failure."""
        return None if self._seat.failed() else self._offer

    def _end_session(self) -> None:
        with self._lock:
            self._open -= 1

    def _give_back(self) -> None:
        with self._lock:
            self._held -= 1
            if self._draining and self._held == 0:
                self._idle.set()
            given_back, self._given_back = self._given_back, asyncio.Event()
        given_back.set()

    def health(self) -> Health:
        """`GET /health` as the service answers it now."""
        with self._lock:
            offer = self._serving()
            ready_looks = frozenset(self._ready_looks)
            open_sessions = self._open
            draining = self._draining
        return Health(
            ready=offer is not None and not draining,
            provider=ProviderHealth(
                name=self._seat.name.value,
                ready=offer is not None,
                plays=[] if offer is None else list(offer.plays),
                video=None if offer is None else offer.video,
            ),
            looks={
                name: LookHealth(
                    ready=offer is not None and not draining and name in ready_looks
                )
                for name in self._looks
            },
            sessions=SessionsHealth(open=open_sessions, limit=self._terms.max_sessions),
            card_memory_mb=self._memory_probe(),
        )
