"""The card guard's knowledge of a group's service and the group's fragment."""

from __future__ import annotations

import dataclasses
import importlib
import json
import tempfile
from pathlib import Path

import pytest

import prove_card
from card_memory import Stop
from card_processes import KERNEL
from card_record import StopReason
from card_supervision import (
    CHILD_MARKER,
    Stops,
    Supervision,
    ending,
    write_fragment,
    write_replacing,
)


def test_a_fragment_is_whole_or_absent_when_its_rename_is_interrupted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "wire.json"
    write_fragment(target, {"cells": {"n": 1}})

    def interrupted(*_arguments: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "replace", interrupted)
    with pytest.raises(KeyboardInterrupt):
        write_fragment(target, {"cells": {"n": 2}})

    assert json.loads(target.read_text()) == {"cells": {"n": 1}}


def test_a_write_leaves_a_sibling_with_the_same_stem_alone(tmp_path: Path) -> None:
    sibling = tmp_path / "record.tmp"
    sibling.write_text("kept")

    write_replacing(tmp_path / "record.json", "{}")

    assert sibling.read_text() == "kept"


@pytest.mark.parametrize(
    "command",
    [
        ("prove_card", "parse_arguments", ("--record", "r.json", "--audio", "a.wav")),
        ("watch_live", "_arguments", ("--log", "l.log", "--audio", "a.wav")),
    ],
    ids=["the card proof", "the live page"],
)
@pytest.mark.parametrize(
    "outside",
    [
        "/etc/fragment.json",
        f"{tempfile.gettempdir()}/../etc/fragment.json",
        f"{tempfile.gettempdir()}/fragment.json",
        tempfile.gettempdir(),
    ],
    ids=[
        "outside the temporary directory",
        "climbing out of it",
        "no scratch directory",
        "the temporary root itself",
    ],
)
def test_a_fragment_outside_a_scratch_directory_ends_the_command_before_it_writes(
    command: tuple[str, str, tuple[str, ...]],
    outside: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    script, parse_name, required = command
    parse = getattr(importlib.import_module(script), parse_name)
    with pytest.raises(SystemExit) as ended:
        parse([*required, "--fragment", outside])

    assert "fragment" in str(ended.value)
    assert not list(tmp_path.iterdir())


def test_an_argument_list_outside_a_scratch_directory_ends_the_group_before_it_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(CHILD_MARKER, "wire")
    with pytest.raises(SystemExit) as ended:
        prove_card.main(["/etc/fragment.arguments"])

    assert "argument list" in str(ended.value)
    assert "\n" not in str(ended.value)


def test_a_stop_is_reported_before_the_kill_reads_the_kernel() -> None:
    happened: list[str] = []

    def listed() -> list[int]:
        happened.append("the kill read the kernel")
        return []

    stop = Stop(
        StopReason.BELOW_FLOOR, refused=False, memory=None, cap_mb=2, floor_mb=1
    )
    supervision = Supervision(
        Stops(),
        dataclasses.replace(KERNEL, list_processes=listed),
        watch=None,
        report=happened.append,
    )

    ending(supervision, spare=None)(stop)

    assert happened == [stop.line(), "the kill read the kernel"]
