"""The end-of-group kill against real processes.

The kill ends every process below its caller, so each case runs it in a stand-in top,
a process the test starts, and never in the pytest worker.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import uuid
from typing import TYPE_CHECKING, Final, TypedDict

import pytest

from support.prove_card_support import (
    APPEARS_WITHIN_SECONDS,
    GONE_WITHIN_SECONDS,
    STAND_IN_PYTHON_PATH,
    ended,
    marked_processes,
    process_state,
)
from support.wait_support import ENDS_WITHIN_SECONDS, wait_until

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

pytestmark = pytest.mark.integration

MARKER: Final = "CARD_PROCESSES_TEST_MARKER"
TREE_PROCESSES: Final = 6
PARENT_OF_A_SLEEPER: Final = """
import subprocess

sleeper = subprocess.Popen(["sleep", "60"])
print(sleeper.pid, flush=True)
sleeper.wait()
"""
NAMED_WITH_A_SPLIT_LETTER: Final = """
import ctypes
import time

ctypes.CDLL(None).prctl(15, ("a" * 14 + "\\u00fc").encode())
print("named", flush=True)
time.sleep(60)
"""
# The stand-in top marks itself a subreaper through the code under test, starts what
# its mode needs and runs the kill when the test says so.
STAND_IN_TOP: Final = """
import dataclasses
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import card_processes
from support.wait_support import wait_until

directory = Path(sys.argv[1])
mode = sys.argv[2]


def wait_for(name):
    assert wait_until((directory / name).exists, ENDS_WITHIN_SECONDS, poll_seconds=0.01)


def report(result):
    (directory / "result.tmp").write_text(json.dumps(result))
    (directory / "result.tmp").replace(directory / "result.json")
    wait_for("end")


def level(depth):
    if depth:
        subprocess.Popen(
            [sys.executable, __file__, str(directory), "level", str(depth - 1)],
            start_new_session=True,
        )
        time.sleep(3600)
    while True:
        subprocess.Popen(["sleep", "5"])
        time.sleep(0.05)


def sleeper():
    return subprocess.Popen(["sleep", "60"])


def killed(control=card_processes.KERNEL, **keywords):
    kill = card_processes.end_processes_below(control, **keywords)
    return {
        "left": kill.processes_left,
        "alive": kill.processes_alive,
        "failed": kill.failed,
    }


if mode == "level":
    level(int(sys.argv[3]))
card_processes.KERNEL.become_subreaper()
if mode == "tree":
    subprocess.Popen([sys.executable, __file__, str(directory), "level", "2"])
    wait_for("go")
    report(killed())
elif mode == "guard":
    reused, reparented, unchanged = sleeper(), sleeper(), sleeper()
    seen = [card_processes.read_process(c.pid) for c in (reused, reparented, unchanged)]
    other_start = dataclasses.replace(seen[0], started=seen[0].started + 1)
    other_parent = dataclasses.replace(seen[1], parent=seen[1].parent + 1)
    card_processes.signal_if_unchanged((other_start,), signal.SIGKILL)
    card_processes.signal_if_unchanged((other_parent,), signal.SIGKILL)
    card_processes.signal_if_unchanged((seen[2],), signal.SIGKILL)
    report({"reused": seen[0].pid, "reparented": seen[1].pid, "unchanged": seen[2].pid})
elif mode in ("ancestry-stale", "ancestry-intact", "ancestry-term"):
    parent = subprocess.Popen(
        [sys.executable, "-c", PARENT_OF_A_SLEEPER], stdout=subprocess.PIPE, text=True
    )
    grandchild = int(parent.stdout.readline())
    lineage = (
        card_processes.read_process(grandchild),
        card_processes.read_process(parent.pid),
    )
    if mode == "ancestry-stale":
        # The parent the read showed is gone and its id names another process.
        replaced = dataclasses.replace(lineage[1], started=lineage[1].started + 1)
        lineage = (lineage[0], replaced)
    signals = []

    def recorded(pidfd, signum):
        signals.append(signum)
        card_processes.KERNEL.send_signal(pidfd, signum)

    control = dataclasses.replace(card_processes.KERNEL, send_signal=recorded)
    wanted = signal.SIGTERM if mode == "ancestry-term" else signal.SIGKILL
    card_processes.signal_if_unchanged(lineage, wanted, control)
    report({"grandchild": grandchild, "signals": signals})
elif mode == "spare":
    spared, reaped = sleeper(), sleeper()
    result = killed(spare=spared.pid)
    # The kill ends the spared child and reaps none but the others: only its own
    # `wait` collects the status.
    report(result | {"spared": spared.wait(), "reaped": reaped.pid})
elif mode == "raising":
    unkillable, killable = sleeper(), sleeper()

    def refused(pid):
        if pid == unkillable.pid:
            raise PermissionError
        return card_processes.KERNEL.open(pid)

    control = dataclasses.replace(card_processes.KERNEL, open=refused)
    report(killed(control) | {"unkillable": unkillable.pid, "killable": killable.pid})
elif mode == "unreadable":
    unreadable, killable = sleeper(), sleeper()

    def refused(pid):
        if pid == unreadable.pid:
            raise PermissionError
        return card_processes.KERNEL.read_stat(pid)

    control = dataclasses.replace(card_processes.KERNEL, read_stat=refused)
    report(killed(control) | {"unreadable": unreadable.pid, "killable": killable.pid})
elif mode == "gone-before-open":
    ending = sleeper()

    def reaped_first(pid):
        if pid == ending.pid:
            ending.kill()
            ending.wait()
        return card_processes.KERNEL.open(pid)

    report(killed(dataclasses.replace(card_processes.KERNEL, open=reaped_first)))
elif mode == "gone-before-signal":
    ending = sleeper()

    def reaped_first(pidfd, signum):
        ending.kill()
        ending.wait()
        card_processes.KERNEL.send_signal(pidfd, signum)

    control = dataclasses.replace(card_processes.KERNEL, send_signal=reaped_first)
    report(killed(control))
elif mode == "unlistable":
    sleeper()

    def refused():
        raise PermissionError

    control = dataclasses.replace(card_processes.KERNEL, list_processes=refused)
    report(killed(control))
elif mode == "unlistable-briefly":
    sleeping = sleeper()
    refusals = [PermissionError]

    def refused_once():
        if refusals:
            raise refusals.pop()
        return card_processes.KERNEL.list_processes()

    control = dataclasses.replace(card_processes.KERNEL, list_processes=refused_once)
    report(killed(control) | {"sleeper": sleeping.pid})
elif mode == "unreadable-briefly":
    sleeping = sleeper()
    refusals = [PermissionError]

    def refused_once(pid):
        if pid == sleeping.pid and refusals:
            raise refusals.pop()
        return card_processes.KERNEL.read_stat(pid)

    control = dataclasses.replace(card_processes.KERNEL, read_stat=refused_once)
    report(killed(control) | {"sleeper": sleeping.pid})
elif mode == "split-name":
    # The kernel cuts a name at 15 bytes, here inside the two bytes of a letter.
    named = subprocess.Popen(
        [sys.executable, "-c", NAMED_WITH_A_SPLIT_LETTER],
        stdout=subprocess.PIPE,
        text=True,
    )
    named.stdout.readline()
    report(killed() | {"named": named.pid})
"""


class _Report(TypedDict):
    """What the stand-in reports; which of these it holds follows from its mode."""

    failed: bool
    left: int
    alive: int
    reused: int
    reparented: int
    unchanged: int
    signals: list[int]
    grandchild: int
    unkillable: int
    killable: int
    unreadable: int
    sleeper: int
    named: int
    spared: int
    reaped: int


class StandInTop:
    """A stand-in top the test started, and the processes marked as its own."""

    def __init__(self, directory: Path, script: str) -> None:
        """Write `script` into `directory` and prepare the marked environment."""
        self.directory = directory
        self.marker = uuid.uuid4().hex
        self.script = directory / "stand_in.py"
        self.script.write_text(script)
        self.environment = os.environ | {
            MARKER: self.marker,
            "PYTHONPATH": STAND_IN_PYTHON_PATH,
        }
        self.process: subprocess.Popen[bytes] | None = None

    def start(self, *arguments: str) -> subprocess.Popen[bytes]:
        """Start the script in a session of its own."""
        self.process = subprocess.Popen(  # noqa: S603 - this interpreter and a script the test wrote
            [sys.executable, str(self.script), str(self.directory), *arguments],
            env=self.environment,
            start_new_session=True,
        )
        return self.process

    def marked(self) -> dict[int, str]:
        """Every live process of this test, by pid, with its state letter."""
        return marked_processes(MARKER, self.marker)

    def result(self) -> _Report:
        """What the stand-in reported, once it has."""
        path = self.directory / "result.json"
        assert wait_until(path.exists, ENDS_WITHIN_SECONDS)
        return json.loads(path.read_text())

    def end(self) -> None:
        """Let the stand-in finish, then end what it left running.

        The stand-in ends on its own, so it saves its coverage data; what it left
        are sleepers and their parents, which do not end by themselves.
        """
        (self.directory / "end").touch()
        try:
            if self.process is not None:
                self.process.wait(timeout=ENDS_WITHIN_SECONDS)
        finally:
            for pid in self.marked():
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            if self.process is not None:
                self.process.kill()
                self.process.wait(timeout=ENDS_WITHIN_SECONDS)


@pytest.fixture
def top(tmp_path: Path) -> Iterator[StandInTop]:
    children = (
        f"PARENT_OF_A_SLEEPER = {PARENT_OF_A_SLEEPER!r}\n"
        f"NAMED_WITH_A_SPLIT_LETTER = {NAMED_WITH_A_SPLIT_LETTER!r}\n"
        f"ENDS_WITHIN_SECONDS = {ENDS_WITHIN_SECONDS}\n"
    )
    stand_in = StandInTop(tmp_path, children + STAND_IN_TOP)
    yield stand_in
    stand_in.end()


def test_the_kill_ends_a_tree_of_three_levels_and_spares_an_unrelated_sibling(
    top: StandInTop,
) -> None:
    sibling = subprocess.Popen(["sleep", "60"])
    try:
        process = top.start("tree")
        formed = wait_until(
            lambda: len(top.marked()) >= TREE_PROCESSES, APPEARS_WITHIN_SECONDS
        )
        tree = set(top.marked()) - {process.pid}
        (top.directory / "go").touch()
        stopped: list[int] = []

        def reported() -> bool:
            stopped.extend(
                pid for pid, state in top.marked().items() if state in {"T", "t"}
            )
            return (top.directory / "result.json").exists()

        wait_until(reported, ENDS_WITHIN_SECONDS)
        result = top.result()

        assert formed
        assert len(tree) >= TREE_PROCESSES - 1
        assert result["failed"] is False
        assert result["left"] > 0
        assert result["alive"] == 0
        assert all(ended(pid) for pid in tree)
        assert stopped == []
        assert sibling.poll() is None
    finally:
        sibling.kill()
        sibling.wait()


def test_a_pid_that_is_not_the_process_that_was_read_is_not_signalled(
    top: StandInTop,
) -> None:
    top.start("guard")

    result = top.result()

    assert process_state(result["reused"]) not in {None, "Z"}
    assert process_state(result["reparented"]) not in {None, "Z"}
    assert wait_until(lambda: ended(result["unchanged"]), GONE_WITHIN_SECONDS)


@pytest.mark.parametrize("mode", ["ancestry-stale", "ancestry-intact"])
def test_a_process_is_signalled_only_while_its_parents_are_still_those_that_were_read(
    top: StandInTop, mode: str
) -> None:
    ended_by_kill = mode == "ancestry-intact"
    top.start(mode)

    result = top.result()

    assert bool(result["signals"]) == ended_by_kill
    assert wait_until(
        lambda: ended(result["grandchild"]) == ended_by_kill, GONE_WITHIN_SECONDS
    )
    assert ended(result["grandchild"]) == ended_by_kill


def test_a_kill_that_raises_for_one_process_goes_on_with_the_others(
    top: StandInTop,
) -> None:
    top.start("raising")

    result = top.result()

    assert result["failed"] is True
    assert result["left"] == len({result["unkillable"], result["killable"]})
    assert result["alive"] == 1
    assert process_state(result["unkillable"]) not in {None, "Z"}
    assert ended(result["killable"])


def test_a_process_that_cannot_be_read_fails_the_kill_which_goes_on_with_the_others(
    top: StandInTop,
) -> None:
    top.start("unreadable")

    result = top.result()

    assert result["failed"] is True
    assert process_state(result["unreadable"]) not in {None, "Z"}
    assert ended(result["killable"])


@pytest.mark.parametrize("mode", ["gone-before-open", "gone-before-signal"])
def test_a_process_that_ends_before_it_is_opened_or_signalled_is_no_failure(
    top: StandInTop, mode: str
) -> None:
    top.start(mode)

    result = top.result()

    assert result["failed"] is False
    assert result["alive"] == 0


def test_a_kill_that_cannot_list_the_processes_fails_instead_of_raising(
    top: StandInTop,
) -> None:
    top.start("unlistable")

    assert top.result()["failed"] is True


@pytest.mark.parametrize("mode", ["unlistable-briefly", "unreadable-briefly"])
def test_a_kill_that_cannot_see_the_processes_at_first_retries_until_it_ends_them(
    top: StandInTop, mode: str
) -> None:
    top.start(mode)

    result = top.result()

    assert result["failed"] is True
    assert wait_until(lambda: ended(result["sleeper"]), GONE_WITHIN_SECONDS)


def test_a_process_whose_name_the_kernel_cut_inside_a_letter_is_ended(
    top: StandInTop,
) -> None:
    top.start("split-name")

    result = top.result()

    assert result["failed"] is False
    assert result["alive"] == 0
    assert wait_until(lambda: ended(result["named"]), GONE_WITHIN_SECONDS)


def test_a_process_is_sent_the_signal_asked_for_through_the_same_check(
    top: StandInTop,
) -> None:
    top.start("ancestry-term")

    result = top.result()

    assert result["signals"] == [signal.SIGTERM]
    assert wait_until(lambda: ended(result["grandchild"]), GONE_WITHIN_SECONDS)


def test_the_kill_ends_the_spared_child_but_leaves_its_status_to_its_own_wait(
    top: StandInTop,
) -> None:
    top.start("spare")

    result = top.result()

    assert result["failed"] is False
    assert result["alive"] == 0
    assert result["spared"] == -signal.SIGKILL
    assert wait_until(lambda: ended(result["reaped"]), GONE_WITHIN_SECONDS)
    assert process_state(result["reaped"]) is None
