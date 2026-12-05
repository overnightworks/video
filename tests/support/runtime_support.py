"""The limits tests compose a runtime with, and what they read of its health."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from aiortc import RTCPeerConnection

from video_service.runtime import REAL_TIME, SessionLimits, SessionTerms

if TYPE_CHECKING:
    from video_client.wire import Health
    from video_service.runtime import Pacing, Runtime

MAX_BYTES = 4 * 1024
MAX_PIXELS = 10_000
MAX_SESSIONS = 2
MAX_VIEWERS = 2
MAX_LAG_MS = 5_000
MAX_QUEUED_AUDIO_SECONDS = 30.0
CARD_MEMORY_MB = 4096

type BuildRuntime = Callable[..., Runtime]


def session_terms(
    *,
    max_sessions: int = MAX_SESSIONS,
    max_viewers: int = MAX_VIEWERS,
    max_lag_ms: int = MAX_LAG_MS,
    max_queued_audio_seconds: float = MAX_QUEUED_AUDIO_SECONDS,
    pacing: Pacing = REAL_TIME,
) -> SessionTerms:
    """The terms tests compose a runtime with, the named ones set over the defaults."""
    return SessionTerms(
        max_sessions=max_sessions,
        limits=SessionLimits(
            max_queued_audio_seconds=max_queued_audio_seconds,
            max_lag_ms=max_lag_ms,
            max_viewers=max_viewers,
        ),
        pacing=pacing,
        peers=RTCPeerConnection,
    )


def ready_looks(health: Health) -> dict[str, bool]:
    """Whether each look of `health` is ready, by name."""
    return {name: look.ready for name, look in health.looks.items()}
