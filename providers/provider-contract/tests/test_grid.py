"""Properties of the grid; they hold for floor, round and ceil alike."""

from __future__ import annotations

import pytest
from video_provider_contract.grid import periods_filled, ticks_before, ticks_in

_PERIODS = 120

# Clock rate and frame rate, named by the property that makes each a case.
_GRIDS = [
    pytest.param(48_000, 25, id="the-frame-rate-divides-the-clock"),
    pytest.param(16_000, 30, id="the-frame-rate-does-not-divide-the-clock"),
    pytest.param(100, 25, id="the-clock-is-slower-than-ten-times-the-frame-rate"),
    pytest.param(25, 25, id="the-clock-equals-the-frame-rate"),
]


@pytest.mark.parametrize(("clock_rate", "frame_rate"), _GRIDS)
def test_the_periods_tile_the_timeline(clock_rate: int, frame_rate: int) -> None:
    held = 0
    for period in range(_PERIODS):
        assert ticks_before(period, clock_rate, frame_rate) == held
        held += ticks_in(period, clock_rate, frame_rate)


@pytest.mark.parametrize(("clock_rate", "frame_rate"), _GRIDS)
def test_a_second_of_frames_holds_a_second_of_ticks_from_any_start(
    clock_rate: int, frame_rate: int
) -> None:
    for start in range(_PERIODS):
        held = sum(
            ticks_in(start + n, clock_rate, frame_rate) for n in range(frame_rate)
        )
        assert held == clock_rate


@pytest.mark.parametrize(("clock_rate", "frame_rate"), _GRIDS)
def test_no_period_differs_from_another_by_more_than_one_tick(
    clock_rate: int, frame_rate: int
) -> None:
    sizes = {ticks_in(period, clock_rate, frame_rate) for period in range(_PERIODS)}

    assert max(sizes) - min(sizes) <= 1


@pytest.mark.parametrize(("clock_rate", "frame_rate"), _GRIDS)
def test_the_ticks_before_a_period_fill_the_periods_before_it(
    clock_rate: int, frame_rate: int
) -> None:
    for period in range(_PERIODS):
        ticks = ticks_before(period, clock_rate, frame_rate)

        assert periods_filled(ticks, clock_rate, frame_rate) == period


@pytest.mark.parametrize(("clock_rate", "frame_rate"), _GRIDS)
def test_one_tick_into_a_period_fills_it(clock_rate: int, frame_rate: int) -> None:
    for period in range(_PERIODS):
        if not ticks_in(period, clock_rate, frame_rate):
            continue
        ticks = ticks_before(period, clock_rate, frame_rate) + 1

        assert periods_filled(ticks, clock_rate, frame_rate) == period + 1
