"""A stand-in for speech's voice-lines command, run as the voice cell's child.

It honours the handshake: it measures an idle half, writes the signal on standard
error, waits for one line on standard input, measures a loaded half and prints one
JSON document in the command's shape. Its own options script what a case needs.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import TextIO

FINAL_ROUTES = {"final_seconds": "file", "live_final_seconds": "live"}


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    for name in ("voice", "device", "hearing-model", "runs", "clip-seconds", "warmups"):
        parser.add_argument(f"--{name}")
    parser.add_argument("--route", default="file")
    parser.add_argument("--two-halves", action="store_true")
    for name in ("first-audio-max", "rtf-max", "final-max"):
        parser.add_argument(f"--{name}")
    parser.add_argument("--signal", required=True)
    parser.add_argument("--pid-file", type=Path)
    parser.add_argument("--signal-file", type=Path)
    parser.add_argument("--argv-file", type=Path)
    parser.add_argument("--line-file", type=Path)
    parser.add_argument("--term-file", type=Path)
    parser.add_argument("--reading-file", type=Path)
    parser.add_argument("--reading")
    parser.add_argument("--stderr-bytes", type=int, default=0)
    parser.add_argument("--idle-seconds", type=float, default=0)
    parser.add_argument("--loaded-seconds", type=float, default=0)
    parser.add_argument("--exit-before-signal", action="store_true")
    parser.add_argument("--exit-after-signal", action="store_true")
    parser.add_argument("--no-document", action="store_true")
    parser.add_argument("--exit-status", type=int, default=0)
    return parser.parse_args()


def _written_whole(path: Path, text: str) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(text)
    temporary.replace(path)


def _say(stream: TextIO, text: str) -> None:
    stream.write(f"{text}\n")
    stream.flush()


def _siblings() -> list[int]:
    """The processes the group started beside this one.

    The parse repeats card_processes' `_stat_fields` because this file runs as its own
    interpreter, without `scripts/` on its path.
    """
    siblings: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            # Bytes: the kernel can cut the command name inside a character.
            fields = (entry / "stat").read_bytes().rsplit(b")", 1)[1].decode().split()
        except OSError:
            continue
        if int(fields[1]) == os.getppid():
            siblings.append(int(entry.name))
    return [pid for pid in siblings if pid != os.getpid()]


def _document(arguments: argparse.Namespace) -> dict[str, object]:
    """A fixed document in the command's shape, naming the route it was given."""
    figure = {"median": 0.1, "max": 0.1, "runs": [0.1]}
    host = dict.fromkeys(("load_start", "load_end", "cpu_busy_share"), figure)
    routes = FINAL_ROUTES if arguments.route == "both" else {}
    half = {"first_audio_seconds": figure, "real_time_factor": figure, "host": host}
    return {
        "route": arguments.route,
        "final_routes": routes,
        "warmups": [{"host": {"load_start": 0.1}}],
        "halves": {"idle": half, "loaded": half},
        "lines": {name: {"limit": 1.0, "met": True} for name in routes},
        "met": arguments.exit_status == 0,
    }


def _ends_on_term(path: Path | None) -> None:
    """Write `path`, if given, when TERM comes, as a teardown does, and end."""
    if path is None:
        return

    def teardown(signum: int, _frame: object) -> None:
        _written_whole(path, "")
        sys.exit(128 + signum)

    signal.signal(signal.SIGTERM, teardown)


def main() -> int:
    """Run the handshake as the case's options script it."""
    arguments = _arguments()
    _ends_on_term(arguments.term_file)
    if arguments.pid_file:
        _written_whole(arguments.pid_file, str(os.getpid()))
    if arguments.argv_file:
        _written_whole(arguments.argv_file, json.dumps(sys.argv[1:]))
    if arguments.reading_file:
        _written_whole(arguments.reading_file, arguments.reading)
    _say(sys.stderr, "x" * arguments.stderr_bytes)
    time.sleep(arguments.idle_seconds)
    if arguments.exit_before_signal:
        _say(sys.stderr, "the stand-in ended before its signal")
        return 1
    if arguments.signal_file:
        _written_whole(arguments.signal_file, json.dumps(_siblings()))
    _say(sys.stderr, arguments.signal)
    if arguments.exit_after_signal:
        _say(sys.stderr, "the stand-in gave up waiting")
        return 1
    if not sys.stdin.readline():
        return 1
    if arguments.line_file:
        _written_whole(arguments.line_file, "")
    time.sleep(arguments.loaded_seconds)
    if not arguments.no_document:
        _say(sys.stdout, json.dumps(_document(arguments)))
    return arguments.exit_status


if __name__ == "__main__":
    raise SystemExit(main())
