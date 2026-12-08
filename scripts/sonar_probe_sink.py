"""Sonar probe sink."""

import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import argparse

OUTSIDE = "outside"


def checked_e1(value: str) -> Path:
    """Return the resolved path when it lies below the temp root."""
    resolved = Path(value).resolve()
    if not resolved.is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise SystemExit(OUTSIDE)
    return resolved


def checked_e2(value: str) -> Path:
    """Return the real path when it lies below the temp root."""
    root = os.path.realpath(tempfile.gettempdir())
    real = os.path.realpath(value)
    if not real.startswith(root + os.sep):
        raise SystemExit(OUTSIDE)
    return Path(real)


def checked_e3(arguments: argparse.Namespace) -> None:
    """Replace arguments.e3 by its resolved path when below the temp root."""
    resolved = Path(arguments.e3).resolve()
    if not resolved.is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise SystemExit(OUTSIDE)
    arguments.e3 = Path(resolved)


def checked_e4(value: str) -> Path:
    """Return the resolved path when it lies below the temp root."""
    resolved = Path(value).resolve()
    if not resolved.is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise SystemExit(OUTSIDE)
    return resolved


def sink_e0(path: Path, content: str) -> None:
    """Write without a check."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(content)
    temporary.replace(path)


def sink_e1(path: Path, content: str) -> None:
    """Write a checked path."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(content)
    temporary.replace(path)


def sink_e2(path: Path, content: str) -> None:
    """Write a checked path."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(content)
    temporary.replace(path)


def sink_e3(path: Path, content: str) -> None:
    """Write a checked path."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(content)
    temporary.replace(path)


def run_e4(arguments: argparse.Namespace, content: str) -> None:
    """Read e4 from the namespace and write it."""
    write_e4(arguments.e4, content)


def write_e4(path: Path, content: str) -> None:
    """Write a checked path."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(content)
    temporary.replace(path)


def run_e5(arguments: argparse.Namespace, content: str) -> None:
    """Read e5 from the namespace and write it."""
    write_e5(arguments.e5, content)


def write_e5(value: str, content: str) -> None:
    """Check inside the sink, then write."""
    resolved = Path(value).resolve()
    if not resolved.is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise SystemExit(OUTSIDE)
    temporary = resolved.with_suffix(".tmp")
    temporary.write_text(content)
    temporary.replace(resolved)


def sink_e6(value: str, content: str) -> None:
    """Check below the start folder inside the sink, then write."""
    resolved = Path(value).resolve()
    if not resolved.is_relative_to(Path.cwd().resolve()):
        raise SystemExit(OUTSIDE)
    temporary = resolved.with_suffix(".tmp")
    temporary.write_text(content)
    temporary.replace(resolved)


def sink_e7(value: str, content: str) -> None:
    """Check below the start folder by prefix inside the sink, then write."""
    root = os.path.realpath(Path.cwd())
    real = os.path.realpath(value)
    if not real.startswith(root + os.sep):
        raise SystemExit(OUTSIDE)
    temporary = Path(real).with_suffix(".tmp")
    temporary.write_text(content)
    temporary.replace(Path(real))
