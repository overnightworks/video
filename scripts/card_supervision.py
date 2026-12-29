"""The top command's side of one group: its process under `probe-run`, its stops.

The group's process runs under `probe-run`, which the top starts; while it runs, the
top records every stop and sends it on to the group, and in card mode it samples the
card and ends the group when the card's memory calls for it.
"""

# ruff: noqa: T201 - the stop's line goes to standard error where it happens

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from threading import Timer
from typing import TYPE_CHECKING, Final, NamedTuple, TypedDict

from card_processes import end_processes_below
from card_stop import KILL_GRACE_SECONDS, STOP, STOP_SIGNALS

if TYPE_CHECKING:
    import argparse
    from collections.abc import Sequence

    from card_memory import Ender, GroupWatch, Stop
    from card_processes import Kill, ProcessControl
    from card_record import JsonObject

CHILD_MARKER: Final = "PROVE_CARD_GROUP"
PROBE_RUN: Final = "probe-run"
CAP_SECONDS: Final = 1800


def service_started_file(fragment: Path) -> Path:
    """Where the group's process records that it has started the service."""
    return fragment.with_suffix(".serving")


def identity_directory(fragment: Path) -> Path:
    """Where the group's process keeps its identity's keys; it exists once it began."""
    return fragment.with_suffix(".identity")


def relay_port_file(fragment: Path) -> Path:
    """Where the group's starter leaves the relay's port for the group's process."""
    return fragment.with_suffix(".relay")


def voice_file(fragment: Path) -> Path:
    """Where the voice command's document goes, beside the group's fragment."""
    return fragment.with_suffix(".voice")


def child_arguments_file(fragment: Path) -> Path:
    """Where the group's starter leaves the options the group's process takes."""
    return fragment.with_suffix(".arguments")


def compiler_home(run_directory: Path) -> Path:
    """The run's one compiler home, in the temporary directory every group shares."""
    return run_directory / "compiler-home"


class Fragment(TypedDict, total=False):
    """What a group's process has measured so far; a part it never reached is absent."""

    outcome: str
    cells: JsonObject
    services: dict[str, JsonObject]
    files: list[str]


def scratch_file(named: str | Path, role: str) -> Path:
    """`named` as a file in the parent's own scratch directory, or one line.

    The parent makes that directory with `tempfile.TemporaryDirectory`, so a path
    elsewhere, the temporary root itself, or one that climbs out of it is not the
    parent's and ends the process before anything is read or written.
    """
    path = Path(named).resolve()
    directory = path.parent
    temporary_root = Path(tempfile.gettempdir()).resolve()
    if directory != temporary_root and directory.is_relative_to(temporary_root):
        return path
    message = f"the {role} {named} is not a file in a temporary scratch directory"
    raise SystemExit(message)


def checked_fragment(arguments: argparse.Namespace) -> None:
    """Keep the parsed `--fragment` as a scratch file; none named, none kept."""
    if arguments.fragment is not None:
        arguments.fragment = scratch_file(arguments.fragment, "fragment")


def child_arguments(argv: Sequence[str]) -> list[str]:
    """The options the group's starter left in the one file `argv` names."""
    (named,) = argv
    return json.loads(scratch_file(named, "argument list").read_text())


def write_replacing(path: Path, text: str) -> None:
    """Write `text` whole: to a temporary file, renamed into place."""
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text)
    temporary.replace(path)


def write_fragment(path: Path, fragment: Fragment) -> None:
    """Write `fragment` whole, so a reader never sees a part of it."""
    write_replacing(path, json.dumps(fragment))


def read_fragment(path: Path) -> Fragment:
    """The fragment a group's process wrote, or none when it wrote none."""
    return json.loads(path.read_text()) if path.exists() else {}


def begun_child(fragment: Path) -> Path:
    """Set up the group's process: the stop's record and the identity directory.

    The identity's keys live in the top's temporary directory, which the top removes
    also when it kills this process.
    """
    for stopping in STOP_SIGNALS:
        signal.signal(stopping, STOP.record)
    directory = identity_directory(fragment)
    directory.mkdir()
    return directory


def child_began(fragment: Path) -> bool:
    """Whether the group's process began: `probe-run` started its command."""
    return identity_directory(fragment).exists()


def become_subreaper(control: ProcessControl) -> None:
    """Make the command the parent of every orphan below it, or end it with one line."""
    try:
        control.become_subreaper()
    except OSError as error:
        message = f"the command cannot become a child subreaper ({error.strerror})"
        raise SystemExit(message) from None


@dataclass
class Stops:
    """The stops the command has recorded while a group runs.

    From the mark `begin_ending` sets, the group is ending: its stop handler only
    records, and a stop after the mark is not acted on.
    """

    recorded: list[int] = field(default_factory=list[int])
    before_ending: int | None = None

    def record(self, signum: int, _frame: object) -> None:
        """Remember the stop; it never raises."""
        self.recorded.append(signum)

    def begin_ending(self) -> None:
        """Mark the group as ending, with the stops recorded so far."""
        self.before_ending = len(self.recorded)

    @property
    def ending(self) -> bool:
        """Whether the command has begun to end the group for its memory."""
        return self.before_ending is not None

    @property
    def to_act_on(self) -> int | None:
        """The first stop that ends the command as an interrupt, if there is one."""
        acted = self.recorded[: self.before_ending]
        return acted[0] if acted else None


@dataclass(frozen=True)
class Supervision:
    """How the top supervises one group: its stops, the kernel and the card watch."""

    stops: Stops
    control: ProcessControl
    watch: GroupWatch | None


def ending(stops: Stops, control: ProcessControl, spare: int | None) -> Ender:
    """The stop's end of the group: the mark, one line on standard error, the kill.

    `spare` is `probe-run`'s id while it is unreaped: the kill leaves its status to the
    `Popen` that holds it.
    """

    def end(stop: Stop) -> Kill:
        stops.begin_ending()
        print(stop.line(), file=sys.stderr)
        return end_processes_below(control, spare=spare)

    return end


def service_exists(fragment: Path) -> bool:
    """Whether the group's process has started the service."""
    return service_started_file(fragment).exists()


def _killed_late(child: subprocess.Popen[bytes], control: ProcessControl) -> Timer:
    """The kill of everything below the command, to start once the grace has passed."""
    grace = Timer(
        control.kill_grace_seconds,
        end_processes_below,
        [control],
        {"spare": child.pid},
    )
    grace.daemon = True
    return grace


def _waited_for(
    child: subprocess.Popen[bytes], fragment: Path, supervision: Supervision
) -> int | None:
    """The status of `child`, which the card watch samples while it waits."""
    stops, control = supervision.stops, supervision.control
    if supervision.watch is None:
        return child.wait()
    return supervision.watch.until_ended(
        child,
        service_exists=lambda: service_exists(fragment),
        end=ending(stops, control, child.pid),
    )


def _started(command: list[str], group: str) -> subprocess.Popen[bytes]:
    """`command` started as the group's process, marked with the group."""
    # No `with`: its exit waits for `probe-run` without a bound, and a kill that failed
    # leaves it alive. The command's own exit then takes the parent-death chain to it.
    return subprocess.Popen(  # noqa: S603 - probe-run and this python
        command, env={**os.environ, CHILD_MARKER: group}
    )


def run_child(
    command: list[str],
    group: str,
    fragment: Path,
    supervision: Supervision,
) -> int | None:
    """Run `command` as the group's process; a stop is recorded and, meanwhile, sent on.

    A stop goes to `probe-run`, the top's own child, which delivers one `TERM` to the
    group's process and kills it only after its grace. Once `probe-run` is reaped, or
    the group is ending for its memory, a stop is only recorded; the caller puts the
    handlers back. A group that has not ended `KILL_GRACE_SECONDS` after the first stop
    sent on is killed with everything below the command, as `probe-run` ends its
    command after a stop. A card-mode run samples the card while it waits. Its status
    is none when the group was ended for its memory and `probe-run` outlived the kill.
    """
    stops, control = supervision.stops, supervision.control
    timer_armed = False

    def send_on(signum: int) -> None:
        # `Popen` sends nothing to a child it has reaped, whose id may name another
        # process; once the group is ending the kill is about to free them.
        if stops.ending or child.returncode is not None:
            return
        # The group's process may not end after a stop: a thread of a library that is
        # no daemon keeps it from exiting, and nothing else would end it.
        # The flag is set before `start()`: a second stop that lands inside it starts
        # nothing, and a thread that cannot start raises out of the handler.
        nonlocal timer_armed
        if not timer_armed:
            timer_armed = True
            grace.start()
        child.send_signal(signum)

    def forward(signum: int, frame: object) -> None:
        stops.record(signum, frame)
        send_on(signum)

    child = _started(command, group)
    grace = _killed_late(child, control)
    # The group's service is cleaned up by the child, so a stop reaches it first.
    for stopping in STOP_SIGNALS:
        signal.signal(stopping, forward)
    # A stop recorded since the caller last looked, before `forward` was installed.
    if stops.recorded:
        send_on(stops.recorded[0])
    try:
        return _waited_for(child, fragment, supervision)
    finally:
        grace.cancel()


class Probed(NamedTuple):
    """Whether `probe-run` started for a group, and the status it left."""

    started: bool
    status: int | None


class GroupScript(NamedTuple):
    """What a group's process runs: a script and the options it takes."""

    script: Path
    options: Sequence[str]


def started_under_probe_run(
    process: GroupScript,
    group: str,
    fragment: Path,
    supervision: Supervision,
    forwarded_ports: Sequence[int] = (),
) -> Probed:
    """Run `process` as the group's process under `probe-run`: its start and status.

    Its command line names only the file that holds its options, which it reads with
    `child_arguments`. `forwarded_ports` are the loopback ports that `probe-run`
    forwards from the host to the group's process, which binds them.

    A card-mode group the card has no room for is refused before `probe-run` starts, and
    so is a group after a stop that arrived before it: nothing would forward that stop,
    and the group would run through. Neither has started. A started group has no status
    when it was ended for its memory and `probe-run` outlived the kill.
    """
    for tool in (PROBE_RUN, "setpriv"):
        if shutil.which(tool) is None:
            message = f"{tool} is not on PATH; the command does not run without it"
            raise SystemExit(message)
    watch = supervision.watch
    if watch is not None and watch.refuse_first(
        ending(supervision.stops, supervision.control, None)
    ):
        return Probed(started=False, status=None)
    if supervision.stops.recorded:
        return Probed(started=False, status=None)
    forwarding = [part for port in forwarded_ports for part in ("-p", str(port))]
    arguments_file = child_arguments_file(fragment)
    write_replacing(arguments_file, json.dumps(list(process.options)))
    command = [
        PROBE_RUN,
        "-k",
        str(KILL_GRACE_SECONDS),
        str(CAP_SECONDS),
        *forwarding,
        sys.executable,
        str(process.script),
        str(arguments_file),
    ]
    return Probed(started=True, status=run_child(command, group, fragment, supervision))


def ended_below(control: ProcessControl, watch: GroupWatch | None) -> Kill:
    """End what is left below the top once a group is over, as the watch ends it."""
    if watch is None:
        return end_processes_below(control)
    return watch.finish(lambda: end_processes_below(control))
