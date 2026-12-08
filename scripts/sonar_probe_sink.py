"""Sonar probe sink."""

import json
import os
import tempfile
from argparse import Namespace
from pathlib import Path


def _write(path: Path, content: dict[str, object]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(content))
    temporary.replace(path)


def checked(value: str) -> Path:
    root = os.path.realpath(tempfile.gettempdir())
    real = os.path.realpath(value)
    if os.path.commonpath([root, real]) != root:
        raise SystemExit("outside")
    return Path(real)


def sink_c0(path: Path, content: dict[str, object]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(content))
    temporary.replace(path)


def sink_c1(path: Path, content: dict[str, object]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(content))
    temporary.replace(path)


def sink_c2(value: str, content: dict[str, object]) -> None:
    root = os.path.realpath(tempfile.gettempdir())
    real = os.path.realpath(value)
    if os.path.commonpath([root, real]) != root:
        raise SystemExit("outside")
    temporary = Path(real).with_suffix(".tmp")
    temporary.write_text(json.dumps(content))
    temporary.replace(Path(real))


def sink_c3(value: str, content: dict[str, object]) -> None:
    root = os.path.realpath(tempfile.gettempdir())
    real = os.path.realpath(value)
    if not real.startswith(root + os.sep):
        raise SystemExit("outside")
    temporary = Path(real).with_suffix(".tmp")
    temporary.write_text(json.dumps(content))
    temporary.replace(Path(real))


def sink_c4(value: str, content: dict[str, object]) -> None:
    root = Path(tempfile.gettempdir()).resolve()
    resolved = Path(value).resolve()
    if not resolved.is_relative_to(root):
        raise SystemExit("outside")
    temporary = resolved.with_suffix(".tmp")
    temporary.write_text(json.dumps(content))
    temporary.replace(resolved)


def sink_c6(value: str, content: dict[str, object]) -> None:
    root = os.path.realpath(os.getcwd())
    real = os.path.realpath(value)
    if os.path.commonpath([root, real]) != root:
        raise SystemExit("outside")
    temporary = Path(real).with_suffix(".tmp")
    temporary.write_text(json.dumps(content))
    temporary.replace(Path(real))


def sink_c7(arguments: Namespace, content: dict[str, object]) -> None:
    sink_c2(arguments.c7, content)
