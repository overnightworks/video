"""The card guard's knowledge of a group's service and the group's fragment."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from card_supervision import service_exists, service_started_file, write_fragment


def test_no_service_exists_before_the_group_has_started_it(tmp_path: Path) -> None:
    assert not service_exists(tmp_path / "group.json")


def test_the_service_exists_once_the_group_has_marked_it_started(
    tmp_path: Path,
) -> None:
    fragment = tmp_path / "group.json"
    service_started_file(fragment).touch()

    assert service_exists(fragment)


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
