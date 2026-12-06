"""The group's stop: what the handler keeps and what a stop before the drive does."""

from __future__ import annotations

import asyncio
import signal
from typing import TYPE_CHECKING

import card_stop
from card_stop import SIGNAL_EXIT_BASE, Stop, run_until_stopped

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_the_first_stop_is_the_one_recorded() -> None:
    stop = Stop()

    stop.record(signal.SIGTERM)
    stop.record(signal.SIGINT)

    assert stop.recorded
    assert stop.signum == signal.SIGTERM


def test_a_stop_recorded_before_the_drive_ends_it_unrun_with_the_signals_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stop = Stop()
    stop.record(signal.SIGINT)
    monkeypatch.setattr(card_stop, "STOP", stop)
    handlers = [signal.getsignal(stopping) for stopping in card_stop.STOP_SIGNALS]
    ended: list[str] = []
    ran: list[str] = []

    async def drive() -> None:
        ran.append("started")
        await asyncio.sleep(3600)

    with (tmp_path / "stacks").open("wb") as stacks, stop.stacks_into(stacks):
        try:
            run_until_stopped(drive(), lambda: ended.append("service"))
        except SystemExit as ending:
            status = ending.code

    assert status == SIGNAL_EXIT_BASE + signal.SIGINT
    assert ended == ["service"]
    assert ran == []
    assert [
        signal.getsignal(stopping) for stopping in card_stop.STOP_SIGNALS
    ] == handlers
