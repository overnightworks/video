"""The card guard's knowledge of a group's service and the group's fragment."""

from __future__ import annotations

import importlib
import json
import tempfile
from pathlib import Path

import pytest

from card_supervision import write_fragment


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
