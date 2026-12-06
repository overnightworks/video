"""PCM that is silent except for one loud sample at an end of a frame period."""

from __future__ import annotations

from video_provider_contract.grid import ticks_before
from video_provider_contract.protocol import BYTES_PER_SAMPLE

_LOUD = 32_767


def loud_sample_at_period_end(
    period: int, periods: int, rate: int, frame_rate: int, *, end: int
) -> bytes:
    """Silence for `periods` periods with one loud sample in `period`.

    `end` 0 puts it at the period's first tick, 1 at its last.
    """
    loud_at = ticks_before(period + end, rate, frame_rate) - end
    samples = bytearray(BYTES_PER_SAMPLE * ticks_before(periods, rate, frame_rate))
    samples[BYTES_PER_SAMPLE * loud_at : BYTES_PER_SAMPLE * (loud_at + 1)] = (
        _LOUD.to_bytes(BYTES_PER_SAMPLE, "little", signed=True)
    )
    return bytes(samples)
