"""The card proof's voice: speech's command as the group's child, run in two halves.

The group's process starts the command before its service. The command measures its
idle half, writes its signal on standard error and waits for one line on standard
input, which the cell writes once the face renders; the command then measures the
loaded half and prints one JSON document. This module owns the options that name the
command, their refusals, the start, the three waits on the command and its document;
what the lines are belongs to `card_record`.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import shlex
import signal
import subprocess
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from websockets.exceptions import ConnectionClosed

from card_drive import (
    EVENT_WITHIN_SECONDS,
    POLL_SECONDS,
    ready_within_seconds,
)
from card_identity import LOOK_NAMES
from card_processes import KERNEL, parent_death_command
from card_record import (
    VOICE_LINES,
    VOICE_ROUTE,
    NotMeasuredError,
    Reason,
    beside,
    completed_cells,
    present,
)
from card_stop import STOP
from card_supervision import voice_file, write_fragment
from card_viewer import FIRST_FRAME_WITHIN_SECONDS

if TYPE_CHECKING:
    import argparse
    from collections.abc import Generator
    from contextlib import AbstractContextManager
    from pathlib import Path
    from typing import IO

    from card_drive import Session
    from card_record import Json

SIGNAL_POLL_SECONDS: Final = 0.1
# The session's handshake and two events and the viewer's offer each wait
# `EVENT_WITHIN_SECONDS`.
EVENTS_BEFORE_THE_LINE: Final = 4
VOICE_CELL: Final = "voice"
VOICE_GROUP: Final = "voice"
_TWO_HALVES: Final = "--two-halves"
_ROUTE: Final = "--route"
_APPENDED_FLAGS: Final = frozenset({_TWO_HALVES, _ROUTE, *VOICE_LINES})
# The command is already inside the group's `probe-run`, so it must not start another.
_UNDER_PROBE_RUN: Final = "SPEECH_PROOF_UNDER_PROBE_RUN"
_ENVIRONMENT_VARIABLES: Final = ("PATH", "HOME", "LANG")
# The kernel arms the signal once `setpriv` runs, so a parent that died before that
# would leave the command alive: the shell `setpriv` starts confirms that its parent is
# still the group's process, then replaces itself with the command.
_PARENT_CHECK: Final = '[ "$PPID" = "$0" ] || exit 1; exec "$@"'


def add_voice_options(parser: argparse.ArgumentParser) -> None:
    """Add the three options that name speech's command to `parser`."""
    parser.add_argument(
        "--voice-command",
        help="the command line of speech's scripts/voice_lines.py, without the flags "
        "the voice cell appends",
    )
    parser.add_argument(
        "--voice-signal",
        help="the line on standard error that says the idle half is measured",
    )
    parser.add_argument(
        "--voice-wait-seconds",
        type=float,
        help="how long the command waits for the line that starts the loaded half",
    )


def voice_options(kind: str, arguments: argparse.Namespace) -> list[str]:
    """The three options that name the command, as the voice group's process takes them.

    A group of any other kind takes none.
    """
    if kind != VOICE_GROUP:
        return []
    return [
        "--voice-command",
        arguments.voice_command,
        "--voice-signal",
        arguments.voice_signal,
        "--voice-wait-seconds",
        str(arguments.voice_wait_seconds),
    ]


def face_ready_and_rendering_seconds() -> float:
    """The most the face takes from its start to its viewer's first frame."""
    return (
        ready_within_seconds(len(LOOK_NAMES))
        + EVENTS_BEFORE_THE_LINE * EVENT_WITHIN_SECONDS
        + FIRST_FRAME_WITHIN_SECONDS
    )


def checked_voice_options(arguments: argparse.Namespace) -> None:
    """End the command with one line unless the options name a command the cell can run.

    The command must stand alone: it carries none of the flags the cell appends, and
    its wait for the line outlasts the face's bounds. The signal is one token with no
    surrounding blanks, the only form a stripped line of the log can equal.
    """
    given = {
        "--voice-command": arguments.voice_command,
        "--voice-signal": arguments.voice_signal,
        "--voice-wait-seconds": arguments.voice_wait_seconds,
    }
    if missing := [name for name, value in given.items() if value is None]:
        message = f"--cells voice needs {', '.join(missing)}"
        raise SystemExit(message)
    token = arguments.voice_signal
    if token != token.strip() or token.splitlines() != [token]:
        message = (
            f"--voice-signal {token!r} is not one token that can stand alone on a line"
        )
        raise SystemExit(message)
    try:
        command = shlex.split(arguments.voice_command)
    except ValueError as error:
        message = f"--voice-command {arguments.voice_command}: {error}"
        raise SystemExit(message) from None
    if not command:
        message = "--voice-command names no command"
        raise SystemExit(message)
    for word in command:
        if (flag := word.split("=", 1)[0]) in _APPENDED_FLAGS:
            message = f"--voice-command carries {flag}, which the voice cell appends"
            raise SystemExit(message)
    needed = face_ready_and_rendering_seconds()
    wait = arguments.voice_wait_seconds
    if math.isnan(wait) or wait <= needed:
        message = (
            f"--voice-wait-seconds {wait:g} is not above the "
            f"{needed:g} s the face may take to render"
        )
        raise SystemExit(message)


def _appended_arguments() -> list[str]:
    """What the cell adds to the command: two halves, the route and the three lines."""
    return [
        _TWO_HALVES,
        _ROUTE,
        VOICE_ROUTE,
        *(word for flag, limit in VOICE_LINES.items() for word in (flag, str(limit))),
    ]


def _environment() -> dict[str, str]:
    """The command's environment: the group's search path, home and language alone."""
    return {
        name: os.environ[name] for name in _ENVIRONMENT_VARIABLES if name in os.environ
    } | {_UNDER_PROBE_RUN: "1"}


@dataclass(frozen=True)
class Voice:
    """The running command: its standard input, its log and its document's file."""

    process: subprocess.Popen[bytes]
    log: Path
    output: Path
    grace_seconds: int

    @property
    def _stdin(self) -> IO[bytes]:
        """The command's standard input, which `running_voice` pipes."""
        return present(self.process.stdin)

    @property
    def exited(self) -> bool:
        """Whether the command has ended."""
        return self.process.poll() is not None

    def last_log_line(self) -> str:
        """The last line the command wrote to standard error, for a failure's line."""
        lines = self.log.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-1] if lines else "no output"

    def start_loaded_half(self) -> None:
        """Write the one line the command waits for; one that gave up fails the cell."""
        try:
            self._stdin.write(b"\n")
            self._stdin.flush()
        except BrokenPipeError:
            message = f"the voice command ended before its line: {self.last_log_line()}"
            raise NotMeasuredError(Reason.VOICE_GAVE_UP_WAITING, message) from None

    def document(self) -> Json:
        """The JSON document the command printed, once it has ended."""
        try:
            return json.loads(self.output.read_text(encoding="utf-8"))
        except ValueError:
            status = self.process.returncode
            message = f"the voice command ended with status {status} and no document: "
            message += self.last_log_line()
            raise NotMeasuredError(Reason.VOICE_FAILED, message) from None

    def end(self) -> None:
        """End the command: its TERM runs its teardown; one that stays is killed."""
        if not self.exited:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(self.grace_seconds)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        with suppress(BrokenPipeError):
            self._stdin.close()


def _wait_for_signal(voice: Voice, token: str) -> None:
    """Wait until the token stands alone on a line of the log, or the command ends.

    A recorded stop ends the group's process through the teardown of its caller; it is
    read before the command's end, which the stop itself may have caused.
    """
    while True:
        if STOP.recorded:
            raise STOP.ending()
        text = voice.log.read_text(encoding="utf-8", errors="replace")
        if token in (line.strip() for line in text.splitlines()):
            return
        if voice.exited:
            message = (
                f"the voice command ended with status {voice.process.returncode} "
                f"before its signal: {voice.last_log_line()}"
            )
            raise NotMeasuredError(Reason.VOICE_EXITED_BEFORE_SIGNAL, message)
        STOP.wait(SIGNAL_POLL_SECONDS)


def _signalled(voice: Voice, token: str, fragment: Path) -> None:
    """Wait for the command's signal; one that never comes ends the group's process.

    No service has started then, so the fragment holds the voice cell as not measured
    for what ended the command, and the process ends with one line that says why.
    """
    try:
        _wait_for_signal(voice, token)
    except NotMeasuredError as failure:
        message = f"the voice group: {failure}"
        write_fragment(
            fragment,
            {
                "cells": completed_cells([VOICE_CELL], {}, failure.reason),
                "files": [voice.log.name],
            },
        )
        raise SystemExit(message) from None


@contextmanager
def running_voice(
    arguments: argparse.Namespace, log: Path, fragment: Path
) -> Generator[Voice]:
    """Start the command and wait for its signal; the block's end ends the command.

    The kernel sends the command TERM when the group's process ends, and its TERM
    runs the command's teardown, which ends its own service. The caller is the main
    thread, which lives until the process ends. The command's document goes to a file
    beside `fragment`.
    """
    command = [*shlex.split(arguments.voice_command), *_appended_arguments()]
    output = voice_file(fragment)
    with log.open("wb") as errors, output.open("wb") as documents:
        process = subprocess.Popen(  # noqa: S603 - setpriv with the operator's own command
            [
                *parent_death_command("TERM"),
                "sh",
                "-c",
                _PARENT_CHECK,
                str(os.getpid()),
                *command,
            ],
            env=_environment(),
            stdin=subprocess.PIPE,
            stdout=documents,
            stderr=errors,
        )
        voice = Voice(process, log, output, KERNEL.kill_grace_seconds)
        try:
            with STOP.stacks_into(errors):
                _signalled(voice, arguments.voice_signal, fragment)
            yield voice
        finally:
            voice.end()


def voice_of_group(
    kind: str, arguments: argparse.Namespace
) -> AbstractContextManager[Voice | None]:
    """The running voice of the voice group, nothing for any other kind of group."""
    if kind != VOICE_GROUP:
        return nullcontext()
    log = beside(arguments.record, "voice-command.log")
    return running_voice(arguments, log, arguments.fragment)


async def _until_closed(session: Session) -> None:
    """Return once the session's connection has closed."""
    with suppress(ConnectionClosed):
        async for _event in session.watch():
            continue


async def exited_while_rendering(voice: Voice, session: Session) -> None:
    """Wait for the command to end; a session that ends first fails the cell.

    The command's figures count only if the session rendered through its loaded half.
    """
    closed = asyncio.create_task(_until_closed(session))
    try:
        while not voice.exited:
            if closed.done():
                message = "the session ended before the voice command did"
                raise NotMeasuredError(Reason.SESSION_ENDED_BEFORE_VOICE, message)
            await asyncio.sleep(POLL_SECONDS)
    finally:
        closed.cancel()
        await asyncio.gather(closed, return_exceptions=True)
