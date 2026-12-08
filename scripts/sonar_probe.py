"""Sonar probe entry."""

import argparse
from pathlib import Path

import sonar_probe_sink as sink


def parse() -> argparse.Namespace:
    """Parse the arguments and check e4 where it is parsed."""
    parser = argparse.ArgumentParser()
    for name in ("e0", "e1", "e2", "e3", "e4", "e5", "e6", "e7"):
        parser.add_argument(f"--{name}")
    arguments = parser.parse_args()
    arguments.e4 = sink.checked_e4(arguments.e4)
    return arguments


def main() -> None:
    """Drive every case."""
    arguments = parse()
    content = "{}"
    sink.sink_e0(Path(arguments.e0), content)
    arguments.e1 = sink.checked_e1(arguments.e1)
    sink.sink_e1(arguments.e1, content)
    arguments.e2 = sink.checked_e2(arguments.e2)
    sink.sink_e2(arguments.e2, content)
    sink.checked_e3(arguments)
    sink.sink_e3(arguments.e3, content)
    sink.run_e4(arguments, content)
    sink.run_e5(arguments, content)
    sink.sink_e6(arguments.e6, content)
    sink.sink_e7(arguments.e7, content)
