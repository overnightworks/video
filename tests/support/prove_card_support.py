"""The card proof's test surroundings: the command's run, its stand-ins and waits."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import struct
import subprocess
import sys
import uuid
import wave
from pathlib import Path
from typing import TYPE_CHECKING, Final

from video_provider_fake import worker as fake_worker

import card_cells
import card_voice
from card_record import FREE_MEMORY_LINE, LagFigure, Verdict
from card_supervision import CHILD_MARKER
from video_service.config import Settings

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from card_record import Reason
    from card_supervision import Fragment
    from support.record_support import Record

REPOSITORY_ROOT: Final = Path(__file__).resolve().parents[2]
SCRIPTS: Final = REPOSITORY_ROOT / "scripts"
# What a script a test writes imports from: the commands and the tests' own support.
STAND_IN_PYTHON_PATH: Final = os.pathsep.join(
    [str(SCRIPTS), str(REPOSITORY_ROOT / "tests")]
)
COMMAND: Final = SCRIPTS / "prove_card.py"
RUN_WITHIN_SECONDS: Final = 300
APPEARS_WITHIN_SECONDS: Final = 120
GONE_WITHIN_SECONDS: Final = 15
AUDIO_RATE: Final = 16000
AUDIO_SECONDS: Final = 2
# Whole seconds and a few samples more: the audio ends just past a frame period's
# boundary, by less than a millisecond.
AUDIO_EXTRA_SAMPLES: Final = 8
MAX_QUEUED_AUDIO_SECONDS: Final = Settings.model_fields[
    "max_queued_audio_seconds"
].default
DEFAULT_LAG_MS: Final = Settings.model_fields["max_lag_ms"].default
# The group a run without `--lag-ms` starts first.
LAG_SERVICE: Final = f"lag-{DEFAULT_LAG_MS}"
# Beyond one render of the fake at the card's cost, so a hold's session does not starve.
HOLD_LAG_MS: Final = 1500
MARKER: Final = "PROVE_CARD_TEST_MARKER"
# In the order the groups run: the sweep's before the wire group.
CELLS_BY_GROUP: Final = {
    kind: list(card_cells.GROUPS[kind]) for kind in ("lag", "wire")
}
SERVICE_COMMAND: Final = "video_service"
VOICE_STAND_IN: Final = Path(__file__).with_name("voice_lines_stand_in.py")
VOICE_SIGNAL: Final = "STAND_IN_IDLE_HALF_MEASURED"
# Above the face's bounds, as the command's own refusal needs.
VOICE_WAIT_SECONDS: Final = card_voice.face_ready_and_rendering_seconds() + 1
# A stand-in for the fleet's `probe-run`, which waits on the machine's load and then
# starts the command inside a pid, network and user namespace of its own, as the real
# one does: `pasta`, then `unshare` with the caller's uid and gid, then `timeout`. Its
# parent-death signal and its relay of a stop (INT, HUP or TERM, as one TERM) to
# `timeout` through the namespace's first process are the real one's, and it keeps
# running beside `pasta` until the command's status has come out of the namespace. The
# namespace's shell reports a kill of the command to nowhere, not to standard error.
# Of its command line `-k GRACE CAP [-p PORT]... command...` it logs the whole, cuts
# the cap where a test asks for it and, as the real one, forwards inbound only each
# `-p` port, from the host's loopback to the namespace's.
PROBE_RUN_STAND_IN: Final = r"""#!/usr/bin/env bash
armed=--armed
[[ ${1-} == "$armed" ]] || exec setpriv --pdeathsig TERM "$0" "$armed" "$@"
shift
echo "$*" >> "$PROBE_RUN_LOG"
# The command's last word names the file with the group's options, one JSON line.
{ cat "${@: -1}"; echo; } >> "$PROBE_RUN_LOG.options"
if [ -n "$PROBE_RUN_CAP" ]; then set -- "$1" "$2" "$PROBE_RUN_CAP" "${@:4}"; fi
timeout_options=("${@:1:3}")
shift 3
forwarded=""
while [ "${1-}" = -p ]; do
    forwarded=${forwarded:+$forwarded,}$2
    shift 2
done
set -- "${timeout_options[@]}" "$@"
inbound=(-t none -u none)
[ -z "$forwarded" ] || inbound=(--host-lo-to-ns-lo -t "127.0.0.1/$forwarded" -u none)
while [ -n "$PROBE_RUN_HOLD" ] && [ ! -e "$PROBE_RUN_HOLD" ]; do
    sleep 0.05
done
# Beside the log, not in the command's scratch: a kill of the stand-in leaves it.
status_directory=$(mktemp -d "$(dirname "$PROBE_RUN_LOG")/status.XXXXXX")
trap 'rm -rf "$status_directory"' EXIT
stopped=""
relay_stop() { stopped=1; }
trap relay_stop INT HUP TERM
# As the real one does, pasta's INT and HUP and the namespace's signals are reset to
# defaults for the command, and the command has the stand-in's standard input.
env --default-signal=QUIT --ignore-signal=INT,HUP \
    pasta --ipv4-only --config-net "${inbound[@]}" -- /bin/bash -c '
    status=$1 uid=$2 gid=$3; shift 3
    {
        env --default-signal=INT,HUP,QUIT unshare --user --map-user="$uid" \
            --map-group="$gid" timeout "$@" 2>&3
    } 3>&2 2>/dev/null
    echo "$?" >"$status"' probe-run \
    "$status_directory/status" "$(id -u)" "$(id -g)" "$@" <&0 &
pasta=$!
sent="" grace=0
while kill -0 "$pasta" 2>/dev/null; do
    if [ -n "$stopped" ] && [ -z "$sent" ]; then
        # pasta ends at once on TERM and leaves its child running, so the stop goes to
        # `timeout`, the namespace's first process's child.
        namespace_init=$(pgrep -P "$pasta") &&
            timeout_pid=$(pgrep -P "$namespace_init") &&
            sent=1 && kill -TERM "$timeout_pid"
    fi
    # pasta may outlive the command that has ended: it gets two seconds, then a TERM.
    if [ -e "$status_directory/status" ] && [ $((grace += 1)) -gt 40 ]; then
        kill -TERM "$pasta" 2>/dev/null
    fi
    sleep 0.05
done
wait "$pasta" 2>/dev/null
exit "$(cat "$status_directory/status" 2>/dev/null || echo 1)"
"""
# A stand-in for `setpriv` that holds the group's process between the kernel's arming
# of the signal and the shell the voice's start runs: it runs the real one as its child
# instead of replacing itself, so the shell's parent is the stand-in, not the group's
# process. Every other call replaces itself with the real `setpriv`.
SETPRIV_STAND_IN: Final = """#!/usr/bin/env bash
real=%s
if [[ "$*" == "--pdeathsig TERM sh -c "* ]]; then
    "$real" "$@"
    exit $?
fi
exec "$real" "$@"
"""
# A stand-in for `nvidia-smi` that answers with what the test wrote to the reading file:
# a line `used, free, total`, `fail` or `hang`, after the delay the test sets; every
# answer it gives is logged, so a test can tell which starts came after a reading.
NVIDIA_SMI_STAND_IN: Final = """#!/usr/bin/env bash
echo "$*" >> "$NVIDIA_SMI_LOG"
sleep "${NVIDIA_SMI_DELAY:-0}"
reading=$(cat "$NVIDIA_SMI_READING") || exit 1
echo "$reading" >> "$NVIDIA_SMI_ANSWERS"
case "$reading" in
    fail) exit 1 ;;
    hang) exec sleep 600 ;;
    *) echo "$reading" ;;
esac
"""
# The `flashhead-lite` worker of a provider root: the fake provider with the steps a
# case scripts through the environment, each writing a reading for the stand-in. It
# fails its load for the group the case names, and fails the preparation of
# the looks the case lists. It renders as the fake worker's settings say, and
# holds the end of every sentence until the file the case names exists. At its
# start it writes the `HOME` and `TMPDIR` it sees to
# the file the case names and puts one entry into its `HOME`, as a compiler would.
WORKER_STAND_IN: Final = f"""#!{sys.executable}
import json
import os
import threading
import time
from dataclasses import replace
from pathlib import Path

from video_provider_contract import ProviderFailedError
from video_provider_contract.worker import run_worker
from video_provider_fake import FakeProvider
from video_provider_fake.worker import settings_from
from support.wait_support import wait_until


def write_reading(name):
    if name in os.environ:
        reading = Path(os.environ["NVIDIA_SMI_READING"])
        temporary = reading.with_suffix(".worker")
        temporary.write_text(os.environ[name])
        temporary.replace(reading)


def compile_into_home():
    seen = dict(HOME=os.environ["HOME"], TMPDIR=os.environ["TMPDIR"])
    with Path(os.environ["WORKER_SAW_FILE"]).open("a") as file:
        file.write(json.dumps(seen) + "\\n")
    Path(os.environ["HOME"], "compiled").write_text("")


class Scripted(FakeProvider):
    def start(self):
        compile_into_home()
        write_reading("WORKER_READING_AT_LOAD")
        time.sleep(float(os.environ.get("WORKER_LOAD_SECONDS", 0)))
        failing_group = os.environ.get("WORKER_FAILS_TO_START_IN_GROUP")
        if failing_group == os.environ["PROVE_CARD_GROUP"]:
            raise ProviderFailedError("the load was scripted to fail")
        return super().start()

    def open_session(self, look):
        write_reading("WORKER_READING_AT_SESSION")
        return super().open_session(look)


def gate_opened_by(name):
    if name not in os.environ:
        return None
    opened = threading.Event()

    def watch():
        if wait_until(
            Path(os.environ[name]).exists,
            {APPEARS_WITHIN_SECONDS},
            poll_seconds=0.01,
        ):
            opened.set()

    threading.Thread(target=watch, daemon=True).start()
    return opened


run_worker(
    Scripted(
        replace(
            settings_from(os.environ),
            finish_gate=gate_opened_by("WORKER_GATE_FILE"),
            refuses=os.environ.get("WORKER_REFUSES", "").split(),
        )
    )
)
"""
CAP_MB: Final = 4000
# Long enough that the cells never finish before the watchdog has sampled.
LOAD_SECONDS: Final = 30
USED_MB: Final = 2000
FLOOR_MB: Final = int(FREE_MEMORY_LINE.limit)
# Used, free and total in MiB.
ROOMY: Final = f"{USED_MB}, 20000, 24576"
# Free memory the floor and the cap cannot both be kept beside.
NO_ROOM_FOR_THE_CAP: Final = f"{USED_MB}, {CAP_MB - 1}, 24576"
BELOW_THE_FLOOR: Final = f"{USED_MB}, {FLOOR_MB - 1}, 24576"


def write_samples(
    path: Path, *, samples: int, channels: int, amplitude: int, rate: int
) -> None:
    """A WAV of a square wave of `samples` samples (a multiple of 8) a channel."""
    square = struct.pack("<8h", *([amplitude] * 4 + [-amplitude] * 4)) * channels
    with wave.open(str(path), "wb") as sound:
        sound.setnchannels(channels)
        sound.setsampwidth(2)
        sound.setframerate(rate)
        sound.writeframes(square * (samples // 8))


def write_audio(
    path: Path,
    *,
    seconds: float,
    channels: int = 1,
    amplitude: int = 9000,
    rate: int = AUDIO_RATE,
) -> None:
    """A WAV of a square wave, which a viewer hears as loud; amplitude 0 is quiet."""
    write_samples(
        path,
        samples=int(rate * seconds),
        channels=channels,
        amplitude=amplitude,
        rate=rate,
    )


def lines(error: str) -> list[str]:
    """The lines the command wrote to standard error."""
    return error.strip().splitlines()


def process_state(pid: int) -> str | None:
    """The process's state letter, or none once nothing has the id."""
    try:
        return (
            Path(f"/proc/{pid}/stat")
            .read_bytes()
            .rsplit(b")", 1)[1]
            .split()[0]
            .decode()
        )
    except OSError:
        return None


def environment_entries(pid: int) -> list[bytes]:
    """The `name=value` entries of the process's environment, none once unreadable."""
    try:
        return Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return []


def marked_processes(name: str, value: str) -> dict[int, str]:
    """The live processes whose environment holds `name=value`, by pid, with state."""
    found: dict[int, str] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        if f"{name}={value}".encode() in environment_entries(int(entry.name)):
            state = process_state(int(entry.name))
            if state is not None and state != "Z":
                found[int(entry.name)] = state
    return found


def ended(pid: int) -> bool:
    """Whether the process is gone or a zombie that only waits to be reaped."""
    return process_state(pid) in {None, "Z"}


def is_not_measured(figure: object, reason: Reason) -> bool:
    """Whether `figure` is nothing measured, for `reason`."""
    return figure == {"verdict": Verdict.NOT_MEASURED, "reason": reason}


def is_cell_not_measured(record: Record, name: str, reason: Reason) -> bool:
    """Whether the record's cell `name` is nothing measured, for `reason`.

    The lag cell is never whole not measured: its summary figures are.
    """
    if name == "lag":
        return _are_not_measured(record["cells"]["lag"], tuple(LagFigure), reason)
    return _are_not_measured(record["cells"], (name,), reason)


def _are_not_measured(
    figures: Mapping[str, object], names: Iterable[str], reason: Reason
) -> bool:
    return all(is_not_measured(figures[name], reason) for name in names)


class Run:
    """The command's surroundings: a `probe-run` on its path and a process marker."""

    def __init__(self, directory: Path) -> None:
        """Prepare `directory` with the stand-in, the audio and a private scratch."""
        self.directory = directory
        self.record = directory / "record.json"
        self.audio = directory / "speech.wav"
        self.scratch = directory / "scratch"
        self.probe_run_log = directory / "probe-run.log"
        self.output = directory / "stdout.txt"
        self.marker = uuid.uuid4().hex
        binaries = directory / "bin"
        for path in (binaries, self.scratch):
            path.mkdir()
        for name, text in (
            ("probe-run", PROBE_RUN_STAND_IN),
            ("nvidia-smi", NVIDIA_SMI_STAND_IN),
        ):
            stand_in = binaries / name
            stand_in.write_text(text)
            stand_in.chmod(0o755)
        self.reading = directory / "nvidia-smi.reading"
        self.write_reading(ROOMY)
        self.workers_saw_file = directory / "workers-saw.jsonl"
        self.voice_pid_file = directory / "voice.pid"
        self.voice_signal_file = directory / "voice.signal"
        self.voice_argv_file = directory / "voice.argv"
        self.voice_line_file = directory / "voice.line"
        self.voice_term_file = directory / "voice.term"
        self.nvidia_smi_log = directory / "nvidia-smi.log"
        self.nvidia_smi_answers = directory / "nvidia-smi.answers"
        self.provider_root = directory / "providers"
        bin_directory = self.provider_root / "flashhead-lite" / ".venv" / "bin"
        bin_directory.mkdir(parents=True)
        self.worker = bin_directory / "video-flashhead-lite-worker"
        self.worker.write_text(WORKER_STAND_IN)
        self.worker.chmod(0o755)
        write_samples(
            self.audio,
            samples=AUDIO_SECONDS * AUDIO_RATE + AUDIO_EXTRA_SAMPLES,
            channels=1,
            amplitude=9000,
            rate=AUDIO_RATE,
        )
        self.environment = os.environ | {
            "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}",
            "PYTHONPATH": STAND_IN_PYTHON_PATH,
            "TMPDIR": str(self.scratch),
            MARKER: self.marker,
            "PROBE_RUN_LOG": str(self.probe_run_log),
            "NVIDIA_SMI_READING": str(self.reading),
            "NVIDIA_SMI_LOG": str(self.nvidia_smi_log),
            "NVIDIA_SMI_ANSWERS": str(self.nvidia_smi_answers),
            "WORKER_SAW_FILE": str(self.workers_saw_file),
        }

    def breach_while_loading(self) -> None:
        """Have the provider's load write a reading below the floor and then go on."""
        self.environment = self.environment | {
            "WORKER_READING_AT_LOAD": BELOW_THE_FLOOR,
            "WORKER_LOAD_SECONDS": str(LOAD_SECONDS),
        }

    def render_in_chunks(
        self, *, chunk_frames: int, render_seconds: float, idle_render_seconds: float
    ) -> None:
        """Have the provider draw `chunk_frames` frames a render at a time."""
        self.environment = self.environment | {
            fake_worker.CHUNK_FRAMES: str(chunk_frames),
            fake_worker.RENDER_SECONDS: str(render_seconds),
            fake_worker.IDLE_RENDER_SECONDS: str(idle_render_seconds),
        }

    def hold_sentences_until(self, gate: Path) -> None:
        """Have the provider hold the end of each sentence until `gate` exists.

        The service ends a session whose provider call outlasts its lag bound, which
        the drive fixes at `MAX_LAG_MS`: a test releases the gate within that bound of
        the held call starting, so it holds only what it sends in between.
        """
        self.environment = self.environment | {"WORKER_GATE_FILE": str(gate)}

    def fail_the_load_of(self, group: str) -> None:
        """Have the provider's load fail in `group`, which the group's process names."""
        self.environment = self.environment | {"WORKER_FAILS_TO_START_IN_GROUP": group}

    def fail_the_preparation_of(self, look: str) -> None:
        """Have the provider fail to prepare `look`."""
        self.environment = self.environment | {"WORKER_REFUSES": look}

    def without_worker(self) -> None:
        """Take the worker out of the provider root, so the provider cannot start."""
        self.worker.unlink()

    def write_reading(self, reading: str) -> None:
        """Replace the stand-in's reading whole, so it never reads half of one."""
        temporary = self.reading.with_suffix(".tmp")
        temporary.write_text(reading)
        temporary.replace(self.reading)

    def workers_saw(self) -> list[dict[str, str]]:
        """The `HOME` and `TMPDIR` each worker stand-in saw at its start, in order."""
        return [
            json.loads(line) for line in self.workers_saw_file.read_text().splitlines()
        ]

    def group_options(self) -> list[list[str]]:
        """The options each group's process was started with, in order."""
        options = Path(f"{self.probe_run_log}.options")
        return [json.loads(line) for line in options.read_text().splitlines()]

    def answers_given(self, reading: str) -> int:
        """How many times the `nvidia-smi` stand-in answered with `reading`."""
        if not self.nvidia_smi_answers.exists():
            return 0
        return self.nvidia_smi_answers.read_text().splitlines().count(reading)

    def cut_the_cap(self, seconds: int) -> None:
        """Have the `probe-run` stand-in end the command after `seconds`."""
        self.environment = self.environment | {"PROBE_RUN_CAP": str(seconds)}

    def with_voice_started_below_another_parent(self) -> None:
        """Have the shell that starts the voice find its parent is not the group's."""
        real = shutil.which("setpriv")
        if real is None:
            message = "setpriv is not installed, so no stand-in can run it"
            raise RuntimeError(message)
        stand_in = self.directory / "bin" / "setpriv"
        stand_in.write_text(SETPRIV_STAND_IN % shlex.quote(real))
        stand_in.chmod(0o755)

    def with_probe_run_ending_at_once(self, status: int) -> None:
        """Replace `probe-run` with one that gives its reason and ends with `status`."""
        stand_in = self.directory / "bin" / "probe-run"
        stand_in.write_text(
            f'#!/usr/bin/env bash\necho "$*" >> "$PROBE_RUN_LOG"\n'
            f'echo "probe-run: its own reason" >&2\nexit {status}\n'
        )

    def in_card_mode(self, *, cap_mb: int = CAP_MB) -> None:
        """Set the operator's two provider settings, for a run without `--dry-run`."""
        self.environment = self.environment | {
            "VIDEO_PROVIDER_ROOT": str(self.provider_root),
            "VIDEO_CARD_MEMORY_MB": str(cap_mb),
        }

    def arguments(self, *extra: str) -> list[str]:
        """The command line with the record and the audio, then `extra`."""
        return [
            sys.executable,
            str(COMMAND),
            "--record",
            str(self.record),
            "--audio",
            str(self.audio),
            *extra,
        ]

    def voice_arguments(self, *stand_in_options: str) -> list[str]:
        """The options of a voice run: the cell, a stand-in command and its handshake.

        The stand-in writes its process id and the arguments it received beside the
        record, and `stand_in_options` script what else it does.
        """
        command = shlex.join(
            [
                sys.executable,
                str(VOICE_STAND_IN),
                *("--signal", VOICE_SIGNAL),
                *("--pid-file", str(self.voice_pid_file)),
                *("--signal-file", str(self.voice_signal_file)),
                *("--argv-file", str(self.voice_argv_file)),
                *("--line-file", str(self.voice_line_file)),
                *("--term-file", str(self.voice_term_file)),
                *stand_in_options,
            ]
        )
        return [
            *("--cells", "voice"),
            *("--voice-command", command),
            *("--voice-signal", VOICE_SIGNAL),
            *("--voice-wait-seconds", str(VOICE_WAIT_SECONDS)),
        ]

    def voice_alive(self) -> bool:
        """Whether the stand-in voice is alive, found by its command line.

        `probe-run` starts the group in a pid namespace, so the id the stand-in wrote
        is the namespace's; its command line names this run's files.
        """
        name = str(self.voice_pid_file).encode()
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit() or process_state(int(entry.name)) in {
                None,
                "Z",
            }:
                continue
            with contextlib.suppress(OSError):
                if name in (entry / "cmdline").read_bytes():
                    return True
        return False

    def voice_has_its_line(self) -> bool:
        """Whether the stand-in voice has the line that starts its loaded half."""
        return self.voice_line_file.exists()

    def voice_was_told_to_end(self) -> bool:
        """Whether the stand-in voice's teardown ran on TERM."""
        return self.voice_term_file.exists()

    def voice_arguments_received(self) -> list[str]:
        """The arguments the stand-in voice was started with."""
        return json.loads(self.voice_argv_file.read_text())

    def start(self, *extra: str) -> subprocess.Popen[bytes]:
        """Start the command in a process group of its own."""
        return self.launch(self.arguments(*extra))

    def launch(self, arguments: list[str]) -> subprocess.Popen[bytes]:
        """Start `arguments` as the command in the run folder, in its own group."""
        with self.output.open("wb") as output:
            return subprocess.Popen(  # noqa: S603 - this checkout's interpreter and script
                arguments,
                env=self.environment,
                cwd=self.directory,
                stdout=output,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )

    def finish(self, command: subprocess.Popen[bytes]) -> tuple[int, str]:
        """Wait for the command: its exit status and what it wrote to standard error.

        What it wrote is also the test's own output, so a failing test shows it.
        """
        _, error = command.communicate(timeout=RUN_WITHIN_SECONDS)
        sys.stderr.write(error.decode())
        return command.returncode, error.decode()

    def alive(self) -> dict[int, str]:
        """The processes of this run, still alive, with their command lines."""
        found: dict[int, str] = {}
        for pid in marked_processes(MARKER, self.marker):
            with contextlib.suppress(OSError):
                line = (
                    Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace")
                )
                if line:
                    found[pid] = line
        return found

    def processes(self) -> list[str]:
        """The command lines of the processes of this run, still alive."""
        return list(self.alive().values())

    def service_pid(self) -> int:
        """The process id of the service of this run."""
        (pid,) = (pid for pid, line in self.alive().items() if SERVICE_COMMAND in line)
        return pid

    def group_pid(self) -> int:
        """The process id of the group's process: the command that carries the group.

        Its id is the host's, which the command's own `getpid` does not give inside
        `probe-run`'s namespace.
        """
        (pid,) = (
            pid
            for pid, line in self.alive().items()
            if line.split("\0")[1:2] == [str(COMMAND)]
            and any(
                entry.startswith(f"{CHILD_MARKER}=".encode())
                for entry in environment_entries(pid)
            )
        )
        return pid

    def logs(self) -> list[Path]:
        """The service logs beside the record."""
        return sorted(self.directory.glob(f"{self.record.stem}.*.log"))

    def recorded(self) -> Record:
        """The record the command wrote."""
        return json.loads(self.record.read_text())

    def printed(self) -> str:
        """What the command wrote to standard output."""
        return self.output.read_text()

    def fragment_cells(self) -> list[str] | None:
        """The cells the wire group's fragment holds, once it is written."""
        for fragment in self.scratch.glob("prove-card-record-*/wire.json"):
            written: Fragment = json.loads(fragment.read_text())
            assert "cells" in written
            return list(written["cells"])
        return None

    def has_spoken(self) -> bool:
        """Whether a service of this run has ended a sentence, viewers attached."""
        return any(
            '"sentence.ended"' in log.read_text(errors="replace") for log in self.logs()
        )
