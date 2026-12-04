"""The fixtures the built-image modules share."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from support.image_support import caller_file_in, image_under_test

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(scope="module")
def image() -> str:
    """The image under test, which `VIDEO_IMAGE` names."""
    return image_under_test()


@pytest.fixture(scope="module")
def caller_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A valid caller file in a directory the image's user reads."""
    return caller_file_in(tmp_path_factory.mktemp("callers"))
