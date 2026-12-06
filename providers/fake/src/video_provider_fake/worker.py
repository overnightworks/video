"""The fake provider's process: the contract's worker loop over a `FakeProvider`."""

from __future__ import annotations

import os
from dataclasses import replace
from typing import TYPE_CHECKING, NoReturn

from video_provider_contract.worker import run_worker

from video_provider_fake import PLAIN, FakeBehaviour, FakeProvider

if TYPE_CHECKING:
    from collections.abc import Mapping

RENDER_SECONDS = "FAKE_RENDER_SECONDS"
IDLE_RENDER_SECONDS = "FAKE_IDLE_RENDER_SECONDS"
CHUNK_FRAMES = "FAKE_CHUNK_FRAMES"
WIDTH = "FAKE_WIDTH"
HEIGHT = "FAKE_HEIGHT"


def settings_from(environment: Mapping[str, str]) -> FakeBehaviour:
    """The behaviour `environment` names: render costs, chunk frames, picture size."""
    behaviour = PLAIN
    if RENDER_SECONDS in environment:
        behaviour = replace(
            behaviour, render_seconds=float(environment[RENDER_SECONDS])
        )
    if IDLE_RENDER_SECONDS in environment:
        behaviour = replace(
            behaviour, idle_render_seconds=float(environment[IDLE_RENDER_SECONDS])
        )
    if CHUNK_FRAMES in environment:
        behaviour = replace(behaviour, chunk_frames=int(environment[CHUNK_FRAMES]))
    if WIDTH in environment:
        behaviour = replace(behaviour, width=int(environment[WIDTH]))
    if HEIGHT in environment:
        behaviour = replace(behaviour, height=int(environment[HEIGHT]))
    return behaviour


def main() -> NoReturn:
    """Serve a fake provider the environment sets until the pipe closes."""
    run_worker(FakeProvider(settings_from(os.environ)))
