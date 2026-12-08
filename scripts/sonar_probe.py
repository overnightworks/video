"""Sonar probe entry."""

import argparse
import json
import os
import tempfile
from pathlib import Path

import sonar_probe_sink as sink


def main() -> None:
    """Probe."""
    parser = argparse.ArgumentParser()
    for name in ("c0", "c1", "c2", "c3", "c4", "c5", "c6", "c7"):
        parser.add_argument(f"--{name}")
    arguments = parser.parse_args()
    content: dict[str, object] = {"a": 1}
    sink.sink_c0(Path(arguments.c0), content)
    arguments.c1 = sink.checked(arguments.c1)
    sink.sink_c1(arguments.c1, content)
    sink.sink_c2(arguments.c2, content)
    sink.sink_c3(arguments.c3, content)
    sink.sink_c4(arguments.c4, content)
    sink_c5(arguments.c5, content)
    sink.sink_c6(arguments.c6, content)
    sink.sink_c7(arguments, content)


def sink_c5(value: str, content: dict[str, object]) -> None:
    """Probe."""
    root = os.path.realpath(tempfile.gettempdir())
    real = os.path.realpath(value)
    if os.path.commonpath([root, real]) != root:
        message = "outside"
        raise SystemExit(message)
    temporary = Path(real).with_suffix(".tmp")
    temporary.write_text(json.dumps(content))
    temporary.replace(Path(real))
