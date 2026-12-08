"""Sonar probe sink."""

import json
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import argparse


def _write(path: Path, content: dict[str, object]) -> None:
    """Probe."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(content))
    temporary.replace(path)


def checked(value: str) -> Path:
    """Probe."""
    root = os.path.realpath(tempfile.gettempdir())
    real = os.path.realpath(value)
    if os.path.commonpath([root, real]) != root:
        message = "outside"
        raise SystemExit(message)
    return Path(real)


def sink_c0(path: Path, content: dict[str, object]) -> None:
    """Probe."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(content))
    temporary.replace(path)


def sink_c1(path: Path, content: dict[str, object]) -> None:
    """Probe."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(content))
    temporary.replace(path)


def sink_c2(value: str, content: dict[str, object]) -> None:
    """Probe."""
    root = os.path.realpath(tempfile.gettempdir())
    real = os.path.realpath(value)
    if os.path.commonpath([root, real]) != root:
        message = "outside"
        raise SystemExit(message)
    temporary = Path(real).with_suffix(".tmp")
    temporary.write_text(json.dumps(content))
    temporary.replace(Path(real))


def sink_c3(value: str, content: dict[str, object]) -> None:
    """Probe."""
    root = os.path.realpath(tempfile.gettempdir())
    real = os.path.realpath(value)
    if not real.startswith(root + os.sep):
        message = "outside"
        raise SystemExit(message)
    temporary = Path(real).with_suffix(".tmp")
    temporary.write_text(json.dumps(content))
    temporary.replace(Path(real))


def sink_c4(value: str, content: dict[str, object]) -> None:
    """Probe."""
    root = Path(tempfile.gettempdir()).resolve()
    resolved = Path(value).resolve()
    if not resolved.is_relative_to(root):
        message = "outside"
        raise SystemExit(message)
    temporary = resolved.with_suffix(".tmp")
    temporary.write_text(json.dumps(content))
    temporary.replace(resolved)


def sink_c6(value: str, content: dict[str, object]) -> None:
    """Probe."""
    root = os.path.realpath(str(Path.cwd()))
    real = os.path.realpath(value)
    if os.path.commonpath([root, real]) != root:
        message = "outside"
        raise SystemExit(message)
    temporary = Path(real).with_suffix(".tmp")
    temporary.write_text(json.dumps(content))
    temporary.replace(Path(real))


def sink_c7(arguments: argparse.Namespace, content: dict[str, object]) -> None:
    """Probe."""
    sink_c2(arguments.c7, content)
