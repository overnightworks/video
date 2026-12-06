"""The card guard's knowledge of a group's service."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from card_drive import KERNEL, read_process
from card_supervision import (
    lineage_below_probe_run,
    pid_file,
    service_exists,
    service_pid_file,
    settled_at_group,
    write_fragment,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


class _Group:
    """A group's process with one sleeping child below it, neither the service."""

    def __init__(self, fragment: Path) -> None:
        self.fragment = fragment
        sleeper = "import time; time.sleep(60)"
        script = (
            "import os, subprocess, sys\n"
            f"child = subprocess.Popen([sys.executable, '-c', {sleeper!r}])\n"
            "print(os.getpid(), child.pid, flush=True)\n"
            "child.wait()\n"
        )
        command = [sys.executable, "-c", script]
        self.process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True)  # noqa: S603
        assert self.process.stdout is not None
        self.pids = [int(pid) for pid in self.process.stdout.readline().split()]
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
def group(tmp_path: Path) -> Iterator[_Group]:
    started = _Group(tmp_path / "group.json")
    yield started
    started.end()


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


def test_a_fragment_outside_the_scratch_directory_is_refused_and_written_nowhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(scratch))
    outside = tmp_path / "outside.json"

    with pytest.raises(ValueError, match="outside the scratch directory"):
        write_fragment(outside, {"cells": {}})

    assert not outside.exists()
    assert not outside.with_suffix(".tmp").exists()


def test_a_process_outside_probe_runs_ancestry_has_no_lineage_below_it(
    group: _Group,
) -> None:
    stranger = read_process(group.child)
    other = read_process(group.process.pid)
    assert stranger is not None
    assert other is not None

    assert lineage_below_probe_run(other, stranger, KERNEL) is None


@pytest.fixture
def namespace_id() -> int:
    return 3


def _status_naming(namespace_id: int, *holders: int) -> Callable[[int], bytes]:
    """The kernel's `status`, but each holder reads `namespace_id` as its own id."""

    def read_status(pid: int) -> bytes:
        if pid in holders:
            return f"Name:\tholder\nNSpid:\t{pid}\t{namespace_id}\n".encode()
        return KERNEL.read_status(pid)

    return read_status


def _stop_sent_to_the_group_named(
    group: _Group,
    namespace_id: int,
    below: int,
    read_status: Callable[[int], bytes],
    list_processes: Callable[[], list[int]] = KERNEL.list_processes,
) -> list[int]:
    """The signals a stop sends when the group's pid file holds `namespace_id`."""
    sent: list[int] = []
    control = dataclasses.replace(
        KERNEL,
        send_signal=lambda _pidfd, signum: sent.append(signum),
        read_status=read_status,
        list_processes=list_processes,
    )
    probe_run = read_process(below)
    assert probe_run is not None
    pid_file(group.fragment).write_text(str(namespace_id))

    assert settled_at_group(probe_run, group.fragment, signal.SIGTERM, control)

    return sent


def test_a_stop_reaches_the_group_whose_pid_file_holds_its_id_inside_its_namespace(
    group: _Group, namespace_id: int
) -> None:
    sent = _stop_sent_to_the_group_named(
        group,
        namespace_id,
        below=os.getpid(),
        read_status=_status_naming(namespace_id, group.process.pid),
    )

    assert sent == [signal.SIGTERM]


def test_a_stop_reaches_nothing_when_the_namespace_id_is_held_outside_probe_run(
    group: _Group, namespace_id: int
) -> None:
    sent = _stop_sent_to_the_group_named(
        group,
        namespace_id,
        below=group.process.pid,
        read_status=_status_naming(namespace_id, os.getpid()),
    )

    assert sent == []


def test_a_stop_reaches_nothing_when_no_process_status_lists_its_own_id(
    group: _Group, namespace_id: int
) -> None:
    sent = _stop_sent_to_the_group_named(
        group,
        namespace_id,
        below=os.getpid(),
        read_status=lambda _pid: b"Name:\tholder\n",
    )

    assert sent == []


def _stop_sent_with_a_vanished_process_listed_first(
    group: _Group, gone_pid: str, namespace_id: int, *holders_besides_the_group: int
) -> list[int]:
    return _stop_sent_to_the_group_named(
        group,
        namespace_id,
        below=os.getpid(),
        list_processes=lambda: [int(gone_pid), group.process.pid],
        read_status=_status_naming(
            namespace_id,
            group.process.pid,
            *holders_besides_the_group,
        ),
    )


def test_a_stop_reaches_the_group_listed_after_a_process_whose_status_is_gone(
    group: _Group, gone_pid: str, namespace_id: int
) -> None:
    sent = _stop_sent_with_a_vanished_process_listed_first(
        group, gone_pid, namespace_id
    )

    assert sent == [signal.SIGTERM]


def test_a_stop_reaches_the_group_listed_after_a_process_whose_stat_is_gone(
    group: _Group, gone_pid: str, namespace_id: int
) -> None:
    sent = _stop_sent_with_a_vanished_process_listed_first(
        group, gone_pid, namespace_id, int(gone_pid)
    )

    assert sent == [signal.SIGTERM]
