"""The card proof's voice cell: speech's command beside a rendering session.

The command is a stand-in that honours the handshake, so no case loads a model or
touches a card.
"""

from __future__ import annotations

import dataclasses
import json
import os
import signal
import subprocess
import sys
from typing import Final

import pytest

import card_drive
import card_processes
import card_stop
import card_voice
from card_record import (
    VOICE_LINES,
    VOICE_ROUTE,
    MemoryFigure,
    Reason,
    Verdict,
    value_of,
)
from support.prove_card_support import (
    APPEARS_WITHIN_SECONDS,
    CAP_MB,
    GONE_WITHIN_SECONDS,
    NO_ROOM_FOR_THE_CAP,
    USED_MB,
    Run,
    is_cell_not_measured,
    lines,
)
from support.wait_support import wait_until

pytestmark = pytest.mark.integration

LOADED_SECONDS: Final = 2
# Beyond a sampling interval of the card, so a sample sees what the voice holds.
IDLE_SECONDS: Final = 2
FINAL_ROUTES: Final = 2
# Longer than any case waits, so a case ends the command before it ends itself.
LONG_SECONDS: Final = 120
VOICE_USED_MB: Final = USED_MB + 3000
GROWTH_BEYOND_THE_CAP_MB: Final = 500
VOICE_TOP_ENDS_WITHIN_SECONDS: Final = card_stop.KILL_GRACE_SECONDS + 15
NOISE_BYTES: Final = 300_000


def _voice_run(run: Run, *options: str, dry_run: bool = True) -> tuple[int, str]:
    """The command to its end with a stand-in voice scripted by `options`."""
    flags = ["--dry-run"] if dry_run else []
    return run.finish(run.start(*flags, *run.voice_arguments(*options)))


def _service_logs(run: Run) -> list[str]:
    """The names of the service logs beside the record, the voice command's apart."""
    return [log.name for log in run.logs() if "voice-command" not in log.name]


def test_a_voice_run_records_the_document_the_exit_status_and_the_frame_rate(
    run: Run,
) -> None:
    status, error = _voice_run(run, "--loaded-seconds", str(LOADED_SECONDS))
    voice = run.recorded()["cells"]["voice"]
    document = voice["voice_document"]["value"]

    assert status == 0, error
    assert voice["voice_exit_status"] == value_of(0)
    assert document["route"] == VOICE_ROUTE
    assert len(document["final_routes"]) == FINAL_ROUTES
    assert voice["rendered_seconds"]["value"] >= LOADED_SECONDS
    assert voice["fps"]["value"] > 0
    assert voice["fps"]["verdict"] == Verdict.NOT_MEASURED
    assert voice["voice_log"] == value_of("record.voice-command.log")
    assert str(run.directory / "record.voice-command.log") in run.printed()
    assert not run.voice_alive()
    assert run.processes() == []


def test_the_face_starts_only_after_the_voices_signal(run: Run) -> None:
    status, error = _voice_run(run, "--idle-seconds", str(IDLE_SECONDS))

    assert status == 0, error
    assert json.loads(run.voice_signal_file.read_text()) == []
    assert _service_logs(run)


def test_a_voice_that_misses_a_line_is_recorded_as_it_left(run: Run) -> None:
    status, error = _voice_run(run, "--exit-status", "3")
    voice = run.recorded()["cells"]["voice"]

    assert status == 0, error
    assert voice["voice_exit_status"] == value_of(3)
    assert voice["voice_document"]["value"]["met"] is False


def test_the_voice_is_started_with_two_halves_the_route_and_the_three_lines_once(
    run: Run,
) -> None:
    _voice_run(run)
    received = run.voice_arguments_received()

    assert received.count("--two-halves") == 1
    assert received.count("--route") == 1
    assert received[received.index("--route") + 1] == VOICE_ROUTE
    for flag, limit in VOICE_LINES.items():
        assert received.count(flag) == 1
        assert float(received[received.index(flag) + 1]) == limit


@pytest.mark.parametrize(
    "without", ["--voice-command", "--voice-signal", "--voice-wait-seconds"]
)
def test_a_voice_cell_without_one_of_its_options_ends_before_any_service(
    run: Run, without: str
) -> None:
    arguments = run.voice_arguments()
    position = arguments.index(without)
    del arguments[position : position + 2]

    status, error = run.finish(run.start("--dry-run", *arguments))

    assert status != 0
    assert lines(error) == [f"--cells voice needs {without}"]
    assert not run.probe_run_log.exists()
    assert not run.record.exists()


@pytest.mark.parametrize(
    "flag", ["--route", "--two-halves", "--first-audio-max", "--rtf-max", "--final-max"]
)
@pytest.mark.parametrize("form", ["apart", "joined"])
def test_a_command_that_carries_a_flag_the_cell_appends_ends_before_any_service(
    run: Run, flag: str, form: str
) -> None:
    options = [flag, "x"] if form == "apart" else [f"{flag}=x"]

    status, error = _voice_run(run, *options)

    assert status != 0
    assert len(lines(error)) == 1
    assert flag in error
    assert not run.probe_run_log.exists()
    assert not run.voice_pid_file.exists()


@pytest.mark.parametrize(
    ("command", "named"),
    [("'unbalanced", "--voice-command"), ("", "--voice-command")],
    ids=["unbalanced-quote", "empty"],
)
def test_a_command_line_that_names_no_command_ends_before_any_service(
    run: Run, command: str, named: str
) -> None:
    arguments = run.voice_arguments()
    arguments[arguments.index("--voice-command") + 1] = command

    status, error = run.finish(run.start("--dry-run", *arguments))

    assert status != 0
    assert len(lines(error)) == 1
    assert named in error
    assert not run.probe_run_log.exists()


@pytest.mark.parametrize(
    "token",
    ["", " ", " token", "token ", "two\nlines"],
    ids=["empty", "blank", "leading", "trailing", "two-lines"],
)
def test_a_signal_no_line_of_the_log_can_equal_ends_before_any_service(
    run: Run, token: str
) -> None:
    arguments = run.voice_arguments()
    arguments[arguments.index("--voice-signal") + 1] = token

    status, error = run.finish(run.start("--dry-run", *arguments))

    assert status != 0
    assert len(lines(error)) == 1
    assert "--voice-signal" in error
    assert not run.probe_run_log.exists()
    assert not run.voice_pid_file.exists()
    assert not run.record.exists()


@pytest.mark.parametrize("wait", ["10", "nan"], ids=["too-small", "not-a-number"])
def test_a_wait_the_face_may_outlast_ends_before_any_service_naming_both_figures(
    run: Run, wait: str
) -> None:
    arguments = run.voice_arguments()
    arguments[arguments.index("--voice-wait-seconds") + 1] = wait

    status, error = run.finish(run.start("--dry-run", *arguments))

    assert status != 0
    assert len(lines(error)) == 1
    assert f"--voice-wait-seconds {wait} " in error
    assert f"{card_voice.face_ready_and_rendering_seconds():g} s" in error
    assert not run.probe_run_log.exists()
    assert not run.voice_pid_file.exists()


def test_a_voice_that_ends_before_its_signal_fails_the_cell_and_no_face_starts(
    run: Run,
) -> None:
    status, error = _voice_run(run, "--exit-before-signal")

    assert status != 0
    assert "ended before its signal" in error
    assert is_cell_not_measured(
        run.recorded(), "voice", Reason.VOICE_EXITED_BEFORE_SIGNAL
    )
    assert _service_logs(run) == []
    assert run.processes() == []


def test_a_voice_whose_group_process_is_not_its_parent_never_starts(run: Run) -> None:
    run.with_voice_started_below_another_parent()

    status, error = _voice_run(run, "--loaded-seconds", str(LOADED_SECONDS))

    assert status != 0
    assert "before its signal" in error
    assert not run.voice_pid_file.exists()
    assert is_cell_not_measured(
        run.recorded(), "voice", Reason.VOICE_EXITED_BEFORE_SIGNAL
    )
    assert _service_logs(run) == []
    assert run.processes() == []


def test_a_voice_that_gives_up_before_its_line_fails_the_cell(run: Run) -> None:
    status, error = _voice_run(run, "--exit-after-signal")

    assert status != 0
    assert "gave up waiting" in error
    assert is_cell_not_measured(run.recorded(), "voice", Reason.VOICE_GAVE_UP_WAITING)
    assert run.processes() == []


def test_a_voice_that_fails_with_no_document_fails_the_cell(run: Run) -> None:
    status, error = _voice_run(run, "--no-document", "--exit-status", "1")

    assert status != 0
    assert "no document" in error
    assert is_cell_not_measured(run.recorded(), "voice", Reason.VOICE_FAILED)
    assert run.processes() == []


def test_a_face_that_fails_to_load_while_the_voice_waits_ends_the_voice(
    run: Run,
) -> None:
    run.in_card_mode()
    run.fail_the_load_of("voice")

    status, _ = _voice_run(run, dry_run=False)

    assert status != 0
    assert is_cell_not_measured(run.recorded(), "voice", Reason.PROVIDER_NOT_LOADED)
    assert not run.voice_alive()
    assert run.processes() == []


def test_a_session_that_ends_before_the_voice_does_fails_the_cell_and_ends_the_voice(
    run: Run,
) -> None:
    command = run.start(
        "--dry-run", *run.voice_arguments("--loaded-seconds", str(LONG_SECONDS))
    )
    loaded = wait_until(run.voice_has_its_line, APPEARS_WITHIN_SECONDS)
    for worker in card_processes.worker_pids(run.service_pid()):
        os.killpg(worker, signal.SIGKILL)

    status, error = run.finish(command)

    assert loaded
    assert status != 0
    assert "session ended before the voice command" in error
    assert is_cell_not_measured(
        run.recorded(), "voice", Reason.SESSION_ENDED_BEFORE_VOICE
    )
    assert not run.voice_alive()
    assert run.processes() == []


def test_a_voice_that_writes_much_to_standard_error_before_its_signal_stalls_nothing(
    run: Run,
) -> None:
    status, error = _voice_run(run, "--stderr-bytes", str(NOISE_BYTES))

    assert status == 0, error
    assert (run.directory / "record.voice-command.log").stat().st_size >= NOISE_BYTES


def test_a_card_with_no_room_while_the_voice_loads_refuses_the_group_before_any_face(
    run: Run,
) -> None:
    run.in_card_mode()

    status, error = _voice_run(
        run,
        *("--reading-file", str(run.reading)),
        *("--reading", NO_ROOM_FOR_THE_CAP),
        *("--idle-seconds", str(LONG_SECONDS)),
        dry_run=False,
    )
    entry = run.recorded()["services"]["voice"]

    assert status != 0
    assert "refused" in error
    assert is_cell_not_measured(run.recorded(), "voice", Reason.MEMORY_REFUSED)
    assert entry["memory_stop"]["refused"] is True
    assert _service_logs(run) == []
    assert not run.voice_alive()
    assert run.processes() == []


def test_the_memory_used_before_holds_the_voice_and_beyond_the_cap_what_came_after(
    run: Run,
) -> None:
    run.in_card_mode()
    # The face's session is the first to read more than the voice held; the load is
    # slow enough for a sample to see the service before then.
    run.environment["WORKER_LOAD_SECONDS"] = "2"
    run.environment["WORKER_READING_AT_SESSION"] = (
        f"{VOICE_USED_MB + CAP_MB + GROWTH_BEYOND_THE_CAP_MB}, 20000, 24576"
    )

    status, error = _voice_run(
        run,
        *("--reading-file", str(run.reading)),
        *("--reading", f"{VOICE_USED_MB}, 20000, 24576"),
        *("--idle-seconds", str(IDLE_SECONDS)),
        *("--loaded-seconds", str(LOADED_SECONDS)),
        dry_run=False,
    )
    entry = run.recorded()["services"]["voice"]

    assert status == 0, error
    assert entry[MemoryFigure.USED_BEFORE] == value_of(VOICE_USED_MB)
    assert entry[MemoryFigure.USED_BEYOND_CAP] == value_of(GROWTH_BEYOND_THE_CAP_MB)


@pytest.mark.parametrize(
    ("options", "reached"),
    [
        (["--idle-seconds", str(LONG_SECONDS)], "idle"),
        (["--loaded-seconds", str(LONG_SECONDS)], "loaded"),
    ],
    ids=["idle-half", "loaded-half"],
)
def test_an_interrupt_during_either_half_leaves_no_voice_and_no_face(
    run: Run, options: list[str], reached: str
) -> None:
    command = run.start("--dry-run", *run.voice_arguments(*options))
    waiting = wait_until(
        run.voice_has_its_line if reached == "loaded" else run.voice_pid_file.exists,
        APPEARS_WITHIN_SECONDS,
    )
    os.kill(command.pid, signal.SIGTERM)

    told_in_time = wait_until(run.voice_was_told_to_end, card_drive.STOP_WITHIN_SECONDS)
    status, error = run.finish(command)

    assert waiting
    assert told_in_time
    assert status != 0
    assert error.strip() == "interrupted by SIGTERM"
    assert not run.record.exists()
    assert wait_until(lambda: not run.voice_alive(), GONE_WITHIN_SECONDS)
    assert wait_until(lambda: run.processes() == [], GONE_WITHIN_SECONDS)


@pytest.mark.parametrize("killed", ["before-the-signal", "face-loading", "loaded-half"])
def test_a_top_killed_outright_leaves_no_voice_and_no_face(
    run: Run, killed: str
) -> None:
    options = {
        "before-the-signal": ["--idle-seconds", str(LONG_SECONDS)],
        "face-loading": [],
        "loaded-half": ["--loaded-seconds", str(LONG_SECONDS)],
    }[killed]
    if killed == "face-loading":
        run.in_card_mode()
        run.environment["WORKER_LOAD_SECONDS"] = str(LONG_SECONDS)
    command = run.start(
        *([] if killed == "face-loading" else ["--dry-run"]),
        *run.voice_arguments(*options),
    )
    reached = {
        "before-the-signal": run.voice_pid_file.exists,
        "face-loading": lambda: any(
            "video_service" in line for line in run.processes()
        ),
        "loaded-half": run.voice_has_its_line,
    }[killed]
    waiting = wait_until(reached, APPEARS_WITHIN_SECONDS)
    os.kill(command.pid, signal.SIGKILL)

    run.finish(command)

    assert waiting
    assert wait_until(run.voice_was_told_to_end, VOICE_TOP_ENDS_WITHIN_SECONDS)
    assert wait_until(lambda: not run.voice_alive(), VOICE_TOP_ENDS_WITHIN_SECONDS)
    assert wait_until(lambda: run.processes() == [], VOICE_TOP_ENDS_WITHIN_SECONDS)


def test_a_voice_that_ignores_term_is_killed_after_its_grace(run: Run) -> None:
    quick_kernel = dataclasses.replace(card_processes.KERNEL, kill_grace_seconds=1)
    deaf = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "print('listening', flush=True)\n"
                "time.sleep(60)\n"
            ),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert deaf.stdout is not None
        deaf.stdout.readline()

        card_voice.Voice(
            deaf,
            run.directory / "log",
            run.directory / "output",
            quick_kernel.kill_grace_seconds,
        ).end()

        assert deaf.returncode == -signal.SIGKILL
    finally:
        deaf.kill()
        deaf.wait()
