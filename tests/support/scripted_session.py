"""A session run to its end over a scripted client socket and a test's provider."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from support.clock_support import ClockedLoop
from support.runtime_support import session_terms
from support.scripted_socket import ScriptedSocket
from support.session_support import EVENT_WITHIN_SECONDS, update_event
from video_client.wire import VideoFormat
from video_service.callers import Opener
from video_service.runtime import Place, PlaceHooks, ProviderThread
from video_service.session import Session, SessionIdentity

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from starlette.websockets import WebSocket
    from video_provider_contract import Provider

    from support.scripted_socket import Step
    from video_client.session_wire import ServerEvent
    from video_service.runtime import Pacing

FRAME_RATE = 25


def scripted(
    script: Sequence[Mapping[str, object] | bytes | Step], sentences: int
) -> ScriptedSocket:
    """A client that opens with a valid update, then plays `script`."""
    return ScriptedSocket([update_event(), *script], sentences)


@dataclass(frozen=True, slots=True)
class SessionScenario:
    """What a scenario varies of a session: its provider, its clock and its hooks.

    The provider is called on `worker`, a thread of its own unless a test hands one;
    `end` is called when the session has ended.
    """

    provider: Provider
    pacing: Pacing
    max_lag_ms: int
    worker: ProviderThread | None = None
    frame_rate: int = FRAME_RATE
    end: Callable[[], None] = lambda: None


def play(socket: ScriptedSocket, scenario: SessionScenario) -> list[ServerEvent]:
    """The events a session sends over `socket` once it has run to its end."""
    place = Place(
        session=scenario.provider.open_session("mozart"),
        worker=scenario.worker or ProviderThread(),
        video=VideoFormat(width=256, height=256, frame_rate=scenario.frame_rate),
        terms=session_terms(max_lag_ms=scenario.max_lag_ms, pacing=scenario.pacing),
        hooks=PlaceHooks(
            draining=asyncio.Event(), end=scenario.end, release=lambda: None
        ),
    )

    async def run() -> None:
        async with asyncio.timeout(EVENT_WITHIN_SECONDS):
            await Session(
                identity=SessionIdentity(
                    session_id="s", look="mozart", provider="fake"
                ),
                socket=cast("WebSocket", socket),
                place=place,
                opener=Opener("client", "subject"),
            ).run()

    asyncio.run(run(), loop_factory=ClockedLoop)
    return socket.sent


def played(
    script: Sequence[Mapping[str, object] | bytes | Step],
    sentences: int,
    scenario: SessionScenario,
) -> list[ServerEvent]:
    """The events a session sends while it plays `sentences` under `scenario`.

    The session ends once the script is spent and `sentences` have stopped.
    """
    return play(scripted(script, sentences), scenario)
