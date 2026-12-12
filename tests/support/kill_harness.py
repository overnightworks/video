"""The top of a card command's group, run with one kernel call going wrong.

Both commands share `main(argv, control)`, so one script runs either of them as the
top with the `ProcessControl` a case replaces; `with_group_hook` changes what the
group's own interpreter runs at its start.
"""

from __future__ import annotations

import os
import sys
import textwrap
from typing import TYPE_CHECKING, Final

from card_supervision import CHILD_MARKER
from support.prove_card_support import APPEARS_WITHIN_SECONDS

if TYPE_CHECKING:
    from pathlib import Path

# A command's own entry point, run in a process that is the top, with the kernel calls
# of the kill replaced by what makes one thing go wrong: a stop that arrives while the
# end-of-group kill runs, a signal that is refused, a subreaper that cannot be set, a
# stop right after the group's start. The grace a stopped group has is cut to a second
# in one case.
HARNESS: Final = """
import dataclasses
import importlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import card_processes
from card_record import Reason, not_measured

command = importlib.import_module(sys.argv[1])
mode = sys.argv[2]
kernel = card_processes.KERNEL
opened = []


def subreaper_that_leaves_a_process_below():
    kernel.become_subreaper()
    # It must not hold the command's standard error open once the command has ended.
    subprocess.Popen(["sleep", "60"], stderr=subprocess.DEVNULL)


def subreaper_that_cannot_be_set():
    raise OSError(1, "Operation not permitted")


def refuse_to_signal(_pidfd, _signum):
    raise PermissionError


def open_during_a_stop_that_is_to_be_held(pid):
    # The first pidfd the top opens is the kill's, once the group is ending.
    if not opened:
        opened.append(pid)
        signal.raise_signal(signal.SIGTERM)
    return kernel.open(pid)


fragment_written = []


def write_the_fragment_of_a_group_that_saw_its_service_die_first(pidfd, signum):
    # The group's process, ahead of the kill, failed the cell in progress and ended.
    if not fragment_written:
        fragment_written.append(pidfd)
        for fragment in Path(os.environ["TMPDIR"]).glob("prove-card-record-*/*.json"):
            written = json.loads(fragment.read_text())
            written["cells"] |= {
                "viewer": not_measured(Reason.CELL_FAILED),
                "viewers": not_measured(Reason.GROUP_ENDED),
            }
            fragment.write_text(json.dumps(written))
    kernel.send_signal(pidfd, signum)


def record_signal(pidfd, signum):
    with Path(os.environ["SIGNALS_LOG"]).open("a") as log:
        log.write(f"{signum}\\n")
    kernel.send_signal(pidfd, signum)


class PopenStoppedAtStart(subprocess.Popen):
    def __init__(self, *arguments, **keywords):
        super().__init__(*arguments, **keywords)
        # The stop lands before the top forwards stops; `probe-run` has logged its
        # line by then, so the stop lands in its run.
        deadline = time.monotonic() + APPEARS_WITHIN_SECONDS
        while not Path(os.environ["PROBE_RUN_LOG"]).exists():
            assert time.monotonic() < deadline, "probe-run logged no line"
            time.sleep(0.01)
        signal.raise_signal(signal.SIGTERM)


controls = {
    "stop": dataclasses.replace(
        kernel,
        become_subreaper=subreaper_that_leaves_a_process_below,
        open=open_during_a_stop_that_is_to_be_held,
    ),
    "raise": dataclasses.replace(
        kernel,
        become_subreaper=subreaper_that_leaves_a_process_below,
        send_signal=refuse_to_signal,
    ),
    "stopped-at-start": kernel,
    "refused": dataclasses.replace(kernel, send_signal=refuse_to_signal),
    "breach-stop": dataclasses.replace(
        kernel,
        open=open_during_a_stop_that_is_to_be_held,
        send_signal=record_signal,
    ),
    "cell-failed-first": dataclasses.replace(
        kernel, send_signal=write_the_fragment_of_a_group_that_saw_its_service_die_first
    ),
    "subreaper": dataclasses.replace(
        kernel, become_subreaper=subreaper_that_cannot_be_set
    ),
    "short-grace": dataclasses.replace(kernel, kill_grace_seconds=1),
}
if mode == "stopped-at-start":
    subprocess.Popen = PopenStoppedAtStart
raise SystemExit(command.main(sys.argv[3:], controls[mode]))
"""


def written_harness(directory: Path) -> Path:
    """The `HARNESS` script, written into `directory`."""
    script = directory / "harness.py"
    script.write_text(f"APPEARS_WITHIN_SECONDS = {APPEARS_WITHIN_SECONDS}\n{HARNESS}")
    return script


def top_command(
    script: Path, module: str, mishap: str, arguments: list[str]
) -> list[str]:
    """The line that runs `module`'s `main(arguments)` as the case `mishap`."""
    return [sys.executable, str(script), module, mishap, *arguments]


def with_group_hook(directory: Path, body: str, python_path: str) -> str:
    """`python_path` led by a `sitecustomize` that runs `body` in the command's group.

    The group's interpreter runs it at start, before the command's code; the command's
    top and any other interpreter skip it.
    """
    directory.mkdir()
    (directory / "sitecustomize.py").write_text(
        "import os\nimport sys\n\n"
        f"if os.environ.get({CHILD_MARKER!r}) and "
        "sys.argv[0].endswith('prove_card.py'):\n"
        + textwrap.indent(textwrap.dedent(body), "    ")
    )
    return os.pathsep.join([str(directory), python_path])
