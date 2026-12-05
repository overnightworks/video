"""The limits tests compose a runtime with, and what they read of its health."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import fields, replace
from typing import TYPE_CHECKING, TypedDict, Unpack

from aiortc import RTCPeerConnection

from video_service.runtime import REAL_TIME, SessionLimits, SessionTerms

if TYPE_CHECKING:
    from video_client.wire import Health
    from video_service.media import PeerFactory
    from video_service.runtime import Pacing, Runtime

MAX_BYTES = 4 * 1024
MAX_PIXELS = 10_000
MAX_SESSIONS = 2
MAX_VIEWERS = 2
MAX_LAG_MS = 5_000
MAX_QUEUED_AUDIO_SECONDS = 30.0
CARD_MEMORY_MB = 4096

type BuildRuntime = Callable[..., Runtime]

_LIMIT_NAMES = frozenset(field.name for field in fields(SessionLimits))


class TermsChange(TypedDict, total=False):
    """What a scenario varies of the terms every session keeps."""

    max_sessions: int
    max_viewers: int
    max_lag_ms: int
    max_queued_audio_seconds: float
    pacing: Pacing
    peers: PeerFactory


def session_terms(**changes: Unpack[TermsChange]) -> SessionTerms:
    """The terms tests compose a runtime with, `changes` set over them."""
    limits = {name: value for name, value in changes.items() if name in _LIMIT_NAMES}
    terms = {name: value for name, value in changes.items() if name not in _LIMIT_NAMES}
    base = SessionTerms(
        max_sessions=MAX_SESSIONS,
        limits=SessionLimits(
            max_queued_audio_seconds=MAX_QUEUED_AUDIO_SECONDS,
            max_lag_ms=MAX_LAG_MS,
            max_viewers=MAX_VIEWERS,
        ),
        pacing=REAL_TIME,
        peers=RTCPeerConnection,
    )
    return replace(base, limits=replace(base.limits, **limits), **terms)


def ready_looks(health: Health) -> dict[str, bool]:
    """Whether each look of `health` is ready, by name."""
    return {name: look.ready for name, look in health.looks.items()}
