"""The group's stop: what the handler keeps and what a stop before the drive does."""

from __future__ import annotations

import asyncio
import faulthandler
import os
import signal
from typing import TYPE_CHECKING

import pytest

from card_stop import SIGNAL_EXIT_BASE, STOP_SIGNALS, GroupStop

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _no_stacks_dump_left() -> Iterator[None]:
    """A stop arms the process's one dump timer; no case leaves it running."""
    yield
    faulthandler.cancel_dump_traceback_later()


def test_the_first_stop_is_the_one_recorded() -> None:
    stop = GroupStop()

    stop.record(signal.SIGTERM)
    stop.record(signal.SIGINT)

    assert stop.recorded
    assert stop.signum == signal.SIGTERM


def test_a_stop_recorded_before_the_drive_ends_it_unrun_with_the_signals_status(
    tmp_path: Path,
) -> None:
    stop = GroupStop()
    stop.record(signal.SIGINT)
    handlers = [signal.getsignal(stopping) for stopping in STOP_SIGNALS]
    status = None
    ended: list[str] = []
    ran: list[str] = []

    async def drive() -> None:
        ran.append("started")

    with (tmp_path / "stacks").open("wb") as stacks, stop.stacks_into(stacks):
        try:
            stop.run_until_stopped(drive(), lambda: ended.append("service"))
        except SystemExit as ending:
            status = ending.code

    assert status == SIGNAL_EXIT_BASE + signal.SIGINT
    assert ended == ["service"]
    assert ran == []
    assert [signal.getsignal(stopping) for stopping in STOP_SIGNALS] == handlers


def test_a_second_stop_leaves_the_teardown_the_first_one_started_to_end(
    tmp_path: Path,
) -> None:
    stop = GroupStop()
    steps: list[str] = []

    async def drive() -> None:
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(3600)
        finally:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(0.2)
            steps.append("teardown ended")

    def run_stopped() -> None:
        with (
            (tmp_path / "stacks").open("wb") as stacks,
            stop.stacks_into(stacks),
        ):
            stop.run_until_stopped(drive(), lambda: steps.append("service stopped"))

    with pytest.raises(SystemExit):
        run_stopped()

    assert steps == ["service stopped", "teardown ended"]
