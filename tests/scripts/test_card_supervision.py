"""The card guard's knowledge of a group's service."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from card_drive import KERNEL, read_process
from card_supervision import (
    lineage_below_probe_run,
    pid_file,
    service_exists,
    service_pid_file,
    write_fragment,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

# A process that names itself, then starts the next layer, the last one sleeping.
_LAYERS = (
    "import os, subprocess, sys, time\n"
    "print(os.getpid(), flush=True)\n"
    "left = int(sys.argv[1])\n"
    "if left:\n"
    "    script = sys.argv[2]\n"
    "    subprocess.run([sys.executable, '-c', script, str(left - 1), script])\n"
    "else:\n"
    "    time.sleep(60)\n"
)


class _Group:
    """A group's process with the layers of children below it, none the service."""

    def __init__(self, fragment: Path, layers: int) -> None:
        self.fragment = fragment
        command = [sys.executable, "-c", _LAYERS, str(layers - 1), _LAYERS]
        self.process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True)  # noqa: S603
        assert self.process.stdout is not None
        self.pids = [int(self.process.stdout.readline()) for _ in range(layers)]
        pid_file(fragment).write_text(str(self.process.pid))

    @property
    def child(self) -> int:
        return self.pids[1]

    def name_in_service_file(self, content: str) -> None:
        service_pid_file(self.fragment).write_text(content)

    def end(self) -> None:
        for pid in reversed(self.pids):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        self.process.wait()


@pytest.fixture
def start_group(tmp_path: Path) -> Iterator[Callable[[int], _Group]]:
    started: list[_Group] = []

    def start(layers: int) -> _Group:
        started.append(_Group(tmp_path / "group.json", layers))
        return started[-1]

    yield start
    for group in started:
        group.end()


@pytest.fixture
def group(start_group: Callable[[int], _Group]) -> _Group:
    return start_group(2)


def test_a_child_of_the_group_is_no_service_while_no_service_file_names_it(
    group: _Group,
) -> None:
    assert not service_exists(group.fragment, KERNEL)


def test_the_process_the_service_file_names_is_the_service_when_it_is_the_groups_child(
    group: _Group,
) -> None:
    group.name_in_service_file(str(group.child))

    assert service_exists(group.fragment, KERNEL)


@pytest.fixture
def gone_pid() -> str:
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return str(process.pid)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(str(os.getpid()), id="a_live_process_that_is_not_its_child"),
        pytest.param("not a number", id="no_number"),
    ],
)
def test_a_service_file_that_does_not_name_a_child_of_the_group_leaves_no_service(
    group: _Group, content: str
) -> None:
    group.name_in_service_file(content)

    assert not service_exists(group.fragment, KERNEL)


def test_a_service_file_that_names_a_gone_process_leaves_no_service(
    group: _Group, gone_pid: str
) -> None:
    group.name_in_service_file(gone_pid)

    assert not service_exists(group.fragment, KERNEL)


def test_a_fragment_is_whole_or_absent_when_its_rename_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fragment = tmp_path / "wire.json"
    write_fragment(fragment, {"cells": {"first": 1}})

    def interrupted(*_arguments: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "replace", interrupted)
    with pytest.raises(KeyboardInterrupt):
        write_fragment(fragment, {"cells": {"first": 1, "second": 2}})

    assert json.loads(fragment.read_text()) == {"cells": {"first": 1}}


def test_the_lineage_below_probe_run_holds_every_layer_between_it_and_the_group(
    start_group: Callable[[int], _Group],
) -> None:
    innermost, middle, first = (
        read_process(pid) for pid in reversed(start_group(3).pids)
    )
    this_process = read_process(os.getpid())
    assert this_process is not None
    assert innermost is not None
    assert middle is not None
    assert first is not None

    lineage = lineage_below_probe_run(innermost, this_process, KERNEL)

    assert lineage == (innermost, middle, first, this_process)


def test_a_process_outside_probe_runs_ancestry_has_no_lineage_below_it(
    group: _Group,
) -> None:
    stranger = read_process(group.child)
    other = read_process(group.process.pid)
    assert stranger is not None
    assert other is not None

    assert lineage_below_probe_run(other, stranger, KERNEL) is None
