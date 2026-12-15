"""The grid of frame periods: which ticks of a clock belong to which frame.

A video of `frame_rate` frames a second is one frame per period, and a clock ticks
`clock_rate` times a second: sample by sample for audio, milliseconds for a
timestamp, 90 kHz for video. Period `n` starts at tick `n * clock_rate //
frame_rate` and holds the ticks up to the start of period `n + 1`, so the periods
tile the timeline with no tick lost or held twice, whether or not the frame rate
divides the clock. Whoever cuts audio for a frame, or stamps one, takes the cut
from here, so the sound and the picture of a frame agree on both sides of the port.
"""

from __future__ import annotations


def ticks_before(period: int, clock_rate: int, frame_rate: int) -> int:
    """The clock tick at which period `period` starts."""
    return period * clock_rate // frame_rate


def periods_filled(ticks: int, clock_rate: int, frame_rate: int) -> int:
    """The periods that hold any of the first `ticks` ticks.

    It is the smallest `n` with `ticks_before(n, ...) >= ticks`.
    """
    return -(-ticks * frame_rate // clock_rate)


def ticks_in(period: int, clock_rate: int, frame_rate: int) -> int:
    """The ticks period `period` holds."""
    return ticks_before(period + 1, clock_rate, frame_rate) - ticks_before(
        period, clock_rate, frame_rate
    )
