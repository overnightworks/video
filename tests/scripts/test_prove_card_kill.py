"""The card proof's end-of-group kill, driven through the command's own entry point."""

from __future__ import annotations

import json
import os
import signal
import time
from typing import TYPE_CHECKING, Final

import pytest

import card_drive
from card_record import MEMORY_STOP, CompilerHome, Reason, StopReason, value_of
from support.kill_harness import top_command, with_group_hook
from support.prove_card_support import (
    APPEARS_WITHIN_SECONDS,
    BELOW_THE_FLOOR,
    CELLS_BY_GROUP,
    DEFAULT_LAG_MS,
    GONE_WITHIN_SECONDS,
    LAG_SERVICE,
    LOAD_SECONDS,
    Run,
    ended,
    is_cell_not_measured,
    is_not_measured,
    lines,
)
from support.wait_support import wait_until

if TYPE_CHECKING:
    import subprocess
    from pathlib import Path

TEST_MARGIN_SECONDS: Final = 15
GROUP_RUNS_THROUGH_SECONDS: Final = 240
TOP_ENDS_WITHIN_SECONDS: Final = 60
# A stop ends the group by its own teardown, far inside the grace the kill waits.
STOP_ENDS_WITHIN_SECONDS: Final = 10
# The cleanups of a stop end well inside it.
CLEANUPS_END_WITHIN_SECONDS: Final = 6
GROUP_FOLLOWS_SECONDS: Final = (
    card_drive.STOP_WITHIN_SECONDS
    + card_drive.KILL_MARGIN_SECONDS
    + TEST_MARGIN_SECONDS
)

# A thread that is no daemon, as aiortc's decoder threads are, keeps the group's process
# from ending after its cleanups.
LINGERING_THREAD: Final = """
import threading
import time

threading.Thread(target=time.sleep, args=(3600,)).start()
"""

# The service's status is being read, its lock held, when the stop arrives: the lock
# `Popen` takes to reap a child, which a handler that waits for the same child waits on
# forever.
POLL_HOLDING_ITS_LOCK: Final = """
import os
import subprocess
import time
from pathlib import Path


def poll_holding_the_lock(self):
    with self._waitpid_lock:
        Path(os.environ["POLL_HOLDS_THE_LOCK"]).touch()
        time.sleep(0.2)


subprocess.Popen.poll = poll_holding_the_lock
"""


def _stacks_after(seconds: int) -> str:
    """A group hook that has the stacks come `seconds` after the stop."""
    return f"""
import card_stop

card_stop.STACKS_AFTER_STOP_SECONDS = {seconds}
"""


# A service that does not stop on the group's stop keeps its teardown waiting.
SERVICE_THAT_KEEPS_RUNNING: Final = (
    _stacks_after(1)
    + """
import signal
import subprocess

send_signal = subprocess.Popen.send_signal


def send_but_the_stop(self, signum):
    if signum != signal.SIGTERM:
        send_signal(self, signum)


subprocess.Popen.send_signal = send_but_the_stop
"""
)


def _start_with(
    run: Run, harness: Path, mishap: str, *extra: str
) -> subprocess.Popen[bytes]:
    """Start the command as the top of the `HARNESS` case `mishap`."""
    return run.launch(
        top_command(harness, "prove_card", mishap, run.arguments(*extra)[2:])
    )


def test_a_worker_that_outlives_its_service_ends_with_the_namespace_of_the_group(
    run: Run,
) -> None:
    command = run.start("--dry-run", "--cells", "viewer")
    serving = wait_until(run.has_spoken, APPEARS_WITHIN_SECONDS)
    service = run.service_pid()
    workers = card_drive.worker_pids(service)
    # A stopped worker cannot act on its closed input, so it outlives the service.
    for worker in workers:
        os.killpg(worker, signal.SIGSTOP)
    os.kill(service, signal.SIGKILL)

    status, _ = run.finish(command)
    record = json.loads(run.record.read_text())
    entry = record["services"]["wire"]

    assert serving
    assert workers
    assert status != 0
    # The namespace's first process ends with the group's command, which takes every
    # process of the namespace with it before the top's kill counts any.
    assert entry["processes_left_after_stop"] == value_of(0)
    assert entry["processes_alive_after_kill"] == value_of(0)
    assert is_not_measured(entry["stop_to_exit_ms"], Reason.EXITED_BEFORE_STOP)
    assert is_not_measured(record["cells"]["viewer"], Reason.CELL_FAILED)
    assert run.processes() == []


def test_a_subreaper_that_cannot_be_set_ends_the_command_before_any_group_starts(
    run: Run, harness: Path
) -> None:
    status, error = run.finish(_start_with(run, harness, "subreaper", "--dry-run"))

    assert status != 0
    assert len(error.strip().splitlines()) == 1
    assert "subreaper" in error
    assert not run.probe_run_log.exists()
    assert not run.record.exists()
    assert run.processes() == []


def test_a_stop_during_the_end_of_group_kill_is_held_and_leaves_nothing(
    run: Run, harness: Path
) -> None:
    status, error = run.finish(
        _start_with(run, harness, "stop", "--dry-run", "--cells", "clear", "lag")
    )

    assert status != 0
    assert error.strip() == "interrupted by SIGTERM"
    assert not run.record.exists()
    assert len(run.probe_run_log.read_text().splitlines()) == 1
    # The process the stand-in left below the top is the kill's to end.
    assert run.processes() == []


def test_a_stop_during_the_wait_for_the_service_ends_the_group_by_its_teardown(
    run: Run, tmp_path: Path
) -> None:
    holding = tmp_path / "poll-holds-the-lock"
    run.environment["POLL_HOLDS_THE_LOCK"] = str(holding)
    run.environment["PYTHONPATH"] = with_group_hook(
        tmp_path / "hook", POLL_HOLDING_ITS_LOCK, run.environment["PYTHONPATH"]
    )
    run.in_card_mode()
    run.environment["WORKER_LOAD_SECONDS"] = str(LOAD_SECONDS)
    command = run.start("--cells", "lag")
    waiting = wait_until(holding.exists, APPEARS_WITHIN_SECONDS)
    stopped_at = time.monotonic()
    os.kill(command.pid, signal.SIGTERM)

    status, error = run.finish(command)

    assert waiting
    assert time.monotonic() - stopped_at < STOP_ENDS_WITHIN_SECONDS
    assert status != 0
    assert error.strip() == "interrupted by SIGTERM"
    assert not run.record.exists()
    assert run.processes() == []


# The stacks come after the cleanups, while the group's process joins a thread.
STACKS_AFTER_THE_CLEANUPS: Final = (
    _stacks_after(CLEANUPS_END_WITHIN_SECONDS) + LINGERING_THREAD
)


@pytest.mark.parametrize(
    ("hook", "stack_of"),
    [
        pytest.param(
            SERVICE_THAT_KEEPS_RUNNING,
            "most recent call first",
            id="a_service_that_keeps_running",
        ),
        pytest.param(
            STACKS_AFTER_THE_CLEANUPS,
            "in _shutdown",
            id="a_thread_after_the_cleanups",
        ),
    ],
)
def test_a_teardown_that_overruns_leaves_every_stack_in_the_groups_log(
    run: Run, tmp_path: Path, hook: str, stack_of: str
) -> None:
    run.environment["PYTHONPATH"] = with_group_hook(
        tmp_path / "hook", hook, run.environment["PYTHONPATH"]
    )
    command = run.start("--dry-run", "--cells", "clear", "lag")
    serving = wait_until(
        lambda: "process.ready" in _log_text(run, LAG_SERVICE), APPEARS_WITHIN_SECONDS
    )
    os.kill(command.pid, signal.SIGTERM)

    dumped = wait_until(
        lambda: stack_of in _log_text(run, LAG_SERVICE), GONE_WITHIN_SECONDS
    )
    command.kill()
    command.wait()

    assert serving
    assert dumped


def test_a_stop_while_probe_run_waits_for_the_load_goes_to_probe_run(
    run: Run, tmp_path: Path
) -> None:
    run.environment["PROBE_RUN_HOLD"] = str(tmp_path / "never-released")
    command = run.start("--dry-run", "--cells", "lag")
    held = wait_until(run.probe_run_log.exists, APPEARS_WITHIN_SECONDS)
    stopped_at = time.monotonic()
    os.kill(command.pid, signal.SIGTERM)

    status, error = run.finish(command)

    assert held
    assert time.monotonic() - stopped_at < STOP_ENDS_WITHIN_SECONDS
    assert status != 0
    assert error.strip() == "interrupted by SIGTERM"
    assert len(run.probe_run_log.read_text().splitlines()) == 1
    assert run.logs() == []
    assert run.processes() == []


def test_a_stop_that_arrives_before_the_top_forwards_stops_goes_to_probe_run(
    run: Run, harness: Path, tmp_path: Path
) -> None:
    run.environment["PROBE_RUN_HOLD"] = str(tmp_path / "never-released")

    status, error = run.finish(
        _start_with(run, harness, "stopped-at-start", "--dry-run", "--cells", "lag")
    )

    assert status != 0
    assert error.strip() == "interrupted by SIGTERM"
    assert len(run.probe_run_log.read_text().splitlines()) == 1
    assert run.logs() == []
    assert run.processes() == []


def test_a_stop_during_a_cell_ends_the_group_through_its_own_teardown(
    run: Run,
) -> None:
    command = run.start("--dry-run", "--cells", "clear", "lag")
    serving = wait_until(
        lambda: "process.ready" in _log_text(run, LAG_SERVICE), APPEARS_WITHIN_SECONDS
    )
    stopped_at = time.monotonic()
    os.kill(command.pid, signal.SIGTERM)

    status, error = run.finish(command)

    assert serving
    assert time.monotonic() - stopped_at < STOP_ENDS_WITHIN_SECONDS
    assert status != 0
    assert error.strip() == "interrupted by SIGTERM"
    assert not run.record.exists()
    assert len(run.probe_run_log.read_text().splitlines()) == 1
    assert "process.stopped" in _log_text(run, LAG_SERVICE)
    assert run.processes() == []


def test_a_kill_that_raises_is_recorded_as_failed_and_no_later_group_starts(
    run: Run, harness: Path
) -> None:
    status, error = run.finish(
        _start_with(run, harness, "raise", "--dry-run", "--cells", "clear", "lag")
    )
    record = json.loads(run.record.read_text())
    entry = record["services"][LAG_SERVICE]

    assert status != 0
    assert len(error.strip().splitlines()) == 1
    assert LAG_SERVICE in error
    assert is_not_measured(entry["processes_left_after_stop"], Reason.KILL_FAILED)
    assert is_not_measured(entry["processes_alive_after_kill"], Reason.KILL_FAILED)
    assert record["cells"]["lag"]["smallest_without_starvation_ms"] == value_of(
        DEFAULT_LAG_MS
    )
    assert is_cell_not_measured(record, "clear", Reason.EARLIER_GROUP_FAILED)
    assert len(run.probe_run_log.read_text().splitlines()) == 1


@pytest.mark.parametrize("mode", ["--dry-run", "card"])
def test_an_interrupt_during_the_second_group_ends_the_command_with_nothing_left(
    run: Run, mode: str
) -> None:
    if mode == "card":
        run.in_card_mode()
    command = run.start(
        *(["--dry-run"] if mode == "--dry-run" else []), "--cells", "clear", "lag"
    )
    second_group_serves = wait_until(
        lambda: "process.ready" in _log_text(run, "wire"), APPEARS_WITHIN_SECONDS
    )
    os.kill(command.pid, signal.SIGINT)

    status, error = run.finish(command)

    assert second_group_serves
    assert status != 0
    assert error.strip() == "interrupted by SIGINT"
    assert not run.record.exists()
    assert len(run.probe_run_log.read_text().splitlines()) == len(CELLS_BY_GROUP)
    assert wait_until(lambda: run.processes() == [], GONE_WITHIN_SECONDS)
    assert list(run.scratch.iterdir()) == []


def test_a_top_killed_while_a_group_runs_has_its_service_and_worker_stopped(
    run: Run,
) -> None:
    command = run.start("--dry-run", "--cells", "viewers")
    serving = wait_until(run.has_spoken, APPEARS_WITHIN_SECONDS)
    service = run.service_pid()
    group = [service, *card_drive.worker_pids(service)]
    os.kill(command.pid, signal.SIGKILL)
    bound = (
        card_drive.STOP_WITHIN_SECONDS
        + card_drive.KILL_MARGIN_SECONDS
        + TEST_MARGIN_SECONDS
    )

    run.finish(command)
    gone = wait_until(lambda: all(ended(pid) for pid in group), bound)

    assert serving
    assert len(group) > 1
    assert gone


def test_a_stop_during_the_breachs_kill_is_held_and_forwarded_to_no_process(
    run: Run, harness: Path
) -> None:
    run.in_card_mode()
    run.breach_while_loading()
    signals = run.directory / "signals.log"
    run.environment["SIGNALS_LOG"] = str(signals)

    status, error = run.finish(
        _start_with(run, harness, "breach-stop", "--cells", "lag")
    )
    record = json.loads(run.record.read_text())

    assert status == 1
    assert "watchdog breach" in error
    assert "interrupted" not in error
    assert is_cell_not_measured(record, "lag", Reason.WATCHDOG_BREACH)
    assert record["services"][LAG_SERVICE]["processes_alive_after_kill"] == value_of(0)
    assert set(_signals_sent(signals)) <= {signal.SIGKILL.value}
    assert run.processes() == []


def test_a_breach_replaces_the_group_ended_of_the_cells_a_failed_cell_left_unfinished(
    run: Run, harness: Path
) -> None:
    run.in_card_mode()
    command = _start_with(
        run,
        harness,
        "cell-failed-first",
        "--cells",
        "sentences",
        "viewer",
        "viewers",
    )
    first = wait_until(
        lambda: run.fragment_cells() == ["sentences"], APPEARS_WITHIN_SECONDS
    )
    run.write_reading(BELOW_THE_FLOOR)

    status, error = run.finish(command)
    cells = json.loads(run.record.read_text())["cells"]

    assert first
    assert status != 0
    assert "watchdog breach" in error
    assert is_not_measured(cells["viewer"], Reason.CELL_FAILED)
    assert is_not_measured(cells["viewers"], Reason.WATCHDOG_BREACH)
    assert cells["sentences"]["sentences"]
    assert wait_until(lambda: run.processes() == [], GONE_WITHIN_SECONDS)


def test_a_kill_that_fails_on_the_breach_path_is_closed_and_the_record_is_written(
    run: Run, harness: Path
) -> None:
    run.in_card_mode()
    run.breach_while_loading()
    # The group would run through only after this long: the top must not wait for it.
    run.environment["WORKER_LOAD_SECONDS"] = str(GROUP_RUNS_THROUGH_SECONDS)
    command = _start_with(run, harness, "refused", "--cells", "lag")

    ended = wait_until(lambda: command.poll() is not None, TOP_ENDS_WITHIN_SECONDS)
    assert ended
    # Its exit takes the parent-death chain to the group.
    group_follows = wait_until(lambda: run.processes() == [], GROUP_FOLLOWS_SECONDS)
    status, error = run.finish(command)
    record = json.loads(run.record.read_text())
    entry = record["services"][LAG_SERVICE]

    assert status != 0
    assert "watchdog breach" in error
    assert lines(error)[-1] == (
        f"the {LAG_SERVICE} group left a process below the top that was not ended"
    )
    assert is_not_measured(entry["processes_left_after_stop"], Reason.KILL_FAILED)
    assert is_not_measured(entry["processes_alive_after_kill"], Reason.KILL_FAILED)
    assert is_not_measured(
        entry[MEMORY_STOP]["seconds_to_no_process_left"], Reason.KILL_FAILED
    )
    assert entry[MEMORY_STOP]["reason"] == StopReason.BELOW_FLOOR
    # `probe-run` started and outlived the kill: its group's reading stands.
    assert entry["compiler_home_at_start"] == value_of(CompilerHome.EMPTY)
    assert group_follows


def _signals_sent(log: Path) -> list[int]:
    """The signal numbers the top sent through a pidfd, once it sent any."""
    return [int(line) for line in log.read_text().split()] if log.exists() else []


def test_a_stop_ends_the_command_when_the_group_cannot_end_after_it(
    run: Run, harness: Path, tmp_path: Path
) -> None:
    run.environment["PYTHONPATH"] = with_group_hook(
        tmp_path / "hook", LINGERING_THREAD, run.environment["PYTHONPATH"]
    )
    command = _start_with(
        run, harness, "short-grace", "--dry-run", "--cells", "clear", "lag"
    )
    serving = wait_until(
        lambda: "process.ready" in _log_text(run, LAG_SERVICE), APPEARS_WITHIN_SECONDS
    )
    os.kill(command.pid, signal.SIGTERM)
    # Signals of one kind sent before the first is handled coalesce into one stop.
    forwarded = wait_until(
        lambda: "process.stopped" in _log_text(run, LAG_SERVICE), GONE_WITHIN_SECONDS
    )
    os.kill(command.pid, signal.SIGTERM)

    status, error = run.finish(command)

    assert serving
    assert forwarded
    assert status != 0
    assert error.strip() == "interrupted by SIGTERM"
    assert not run.record.exists()
    assert wait_until(lambda: run.processes() == [], GONE_WITHIN_SECONDS)
    assert list(run.scratch.iterdir()) == []


def _log_text(run: Run, group: str) -> str:
    """What the service of `group` has logged, once its log exists."""
    log = run.directory / f"{run.record.stem}.{group}.log"
    return log.read_text(errors="replace") if log.exists() else ""
