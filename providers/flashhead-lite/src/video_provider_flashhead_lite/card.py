"""The calls that need a card: its memory, the allocator, its waits and upstream's load.

This module holds nothing else, and the card proof drives it; the renderer is
handed these calls and imports neither this module nor torch's card API.
"""

from __future__ import annotations

from typing import Protocol, cast

import torch

from video_provider_flashhead_lite.upstream import Weights, import_inference
from video_provider_flashhead_lite.upstream_renderer import CardMemory, LoadedUpstream


class _Allocator(Protocol):
    """The allocator cap of `torch.cuda`, whose own type leaves `fraction` unknown."""

    def set_per_process_memory_fraction(self, fraction: float) -> None: ...


def memory() -> CardMemory | None:
    """The visible card's free and total memory, or `None` without a card."""
    if not torch.cuda.is_available():
        return None
    free, total = torch.cuda.mem_get_info()
    return CardMemory(free=free, total=total)


def limit_allocator(fraction: float) -> None:
    """Cap torch's allocator on the visible card at `fraction` of its total memory."""
    allocator: _Allocator = cast("_Allocator", torch.cuda)
    allocator.set_per_process_memory_fraction(fraction)


def sleep_while_waiting() -> None:
    """Make every wait for the card's queued work in this process block instead of spin.

    Upstream's `generate` calls `torch.cuda.synchronize()`, which spins the CPU in
    CUDA's default wait. A blocking event records on the current stream, the only one
    upstream uses, and sleeps until it completes.
    """
    torch.cuda.synchronize = _synchronize_asleep


def _synchronize_asleep(device: torch.types.Device = None) -> None:
    event = torch.cuda.Event(blocking=True)
    event.record(torch.cuda.current_stream(device))
    event.synchronize()


def load(weights: Weights, *, model_type: str, world_size: int) -> LoadedUpstream:
    """Import upstream and build its pipeline from `weights`."""
    inference = import_inference()
    pipeline = inference.get_pipeline(
        world_size, str(weights.checkpoint), model_type, str(weights.wav2vec)
    )
    return LoadedUpstream(inference=inference, pipeline=pipeline)
