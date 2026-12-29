"""The live page's command: it serves one session, speaks files and ends clean."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import socket
import sys
import types
from http import HTTPStatus
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

import httpx2
import pytest
from websockets.exceptions import ConcurrencyError, ConnectionClosedOK

import card_drive
import live_relay
import watch_live
from card_drive import Session
from card_supervision import CAP_SECONDS, KILL_GRACE_SECONDS, relay_port_file
from support.browser_support import PACKAGE_BUILD, opened
from support.kill_harness import top_command
from support.prove_card_support import (
    APPEARS_WITHIN_SECONDS,
    FLOOR_MB,
    GONE_WITHIN_SECONDS,
    MAX_QUEUED_AUDIO_SECONDS,
    SCRIPTS,
    USED_MB,
    Run,
    lines,
    write_audio,
)
from support.wait_support import wait_until
from video_client.session_wire import (
    ErrorEvent,
    IceConfiguration,
    SessionCreated,
    SessionFailure,
)
from video_client.viewers import ViewerBounds
from video_client.wire import (
    MAX_OFFER_BYTES,
    REFUSAL_STATUS,
    CallerTokens,
    RefusalCode,
    refusal,
    viewer_path,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from playwright.async_api import Page

    from card_identity import Identity
    from card_record import Json, JsonObject

pytestmark = pytest.mark.integration

ADDRESS = re.compile(r"watch at (http://\S+)")
# Shorter than the run's own audio, so the log tells which file was spoken.
SECOND_SECONDS = 1
SENTENCE_WITHIN_SECONDS = 30
ENDED_WITHIN_SECONDS = 30
CAP_TEST_SECONDS = 3
# Free memory that leaves less than the floor beside the cap a live test gives.
NO_ROOM_FOR_THE_CAP = f"{USED_MB}, {watch_live.CARD_MEMORY_MB + FLOOR_MB - 1}, 24576"


class Live:
    """The command started on a run's surroundings."""

    def __init__(
        self,
        run: Run,
        audio: list[Path],
        arguments: list[str],
        top: list[str] | None = None,
    ) -> None:
        """Start the command, or `top` that runs it, with the run's audio and more."""
        self.run = run
        self.log = run.directory / "service.log"
        self.command = run.launch(
            [
                *(top or [sys.executable, str(SCRIPTS / "watch_live.py")]),
                "--log",
                str(self.log),
                "--audio",
                str(run.audio),
                *map(str, audio),
                *arguments,
            ]
        )

    @property
    def address(self) -> str:
        """The page's address, once the command has printed it."""
        assert wait_until(
            lambda: ADDRESS.search(self.run.printed()) is not None,
            APPEARS_WITHIN_SECONDS,
        )
        found = ADDRESS.search(self.run.printed())
        assert found is not None
        return found.group(1)

    def post(self, path: str) -> int:
        """The status the page's route answers a POST to `path` with."""
        return httpx2.post(self.address + path.lstrip("/")).status_code

    def records(self, event: str) -> list[JsonObject]:
        """The service's log lines of `event`."""
        records = (
            json.loads(line)
            for line in self.log.read_text(errors="replace").splitlines()
            if line.startswith("{")
        )
        return [record for record in records if record["event"] == event]

    def sentences(self) -> list[Json]:
        """The audio length in ms of each sentence the service has ended."""
        return [line["audio_ms"] for line in self.records("sentence.ended")]

    def ended(self) -> tuple[int, str]:
        """The command's status and standard error, once it has ended."""
        status, error = self.run.finish(self.command)
        assert wait_until(lambda: not self.run.alive(), GONE_WITHIN_SECONDS)
        return status, error


@pytest.fixture
def package(run: Run) -> Path:
    """A stand-in for the browser package's build, which the page needs to exist."""
    directory = run.directory / "package"
    directory.mkdir()
    (directory / "index.js").write_text("")
    return directory


@pytest.fixture
def live(run: Run, package: Path, harness: Path) -> Callable[..., Live]:
    """Start the command on the fake provider, or on the card's stand-in.

    A `mishap` runs it as the top of the kill harness case of that name.
    """

    def start(
        *arguments: str,
        audio: list[Path] | None = None,
        card: bool = False,
        mishap: str | None = None,
    ) -> Live:
        if card:
            run.in_card_mode()
        return Live(
            run,
            audio or [],
            ["--package", str(package), *([] if card else ["--dry-run"]), *arguments],
            None if mishap is None else top_command(harness, "watch_live", mishap, []),
        )

    return start


def test_the_end_button_ends_the_service_and_the_command(
    live: Callable[..., Live],
) -> None:
    command = live()
    assert command.address.startswith("http://127.0.0.1:")

    assert command.post("/end") == httpx2.codes.NO_CONTENT

    status, _ = command.ended()
    assert status == 0
    assert "ended: the end button" in command.run.printed()


def test_a_viewer_request_that_never_finishes_does_not_keep_the_command_running(
    live: Callable[..., Live],
) -> None:
    command = live()
    page = urlsplit(command.address)
    with socket.create_connection((page.hostname, page.port)) as unfinished:
        unfinished.sendall(
            f"POST /viewers HTTP/1.1\r\nHost: {page.netloc}\r\n"
            "Content-Length: 1000\r\n\r\nv=0".encode()
        )

        assert command.post("/end") == httpx2.codes.NO_CONTENT

        assert wait_until(
            lambda: command.command.poll() is not None, ENDED_WITHIN_SECONDS
        )
    assert command.command.returncode == 0


def test_the_service_is_given_the_portrait_as_its_one_look(
    live: Callable[..., Live],
) -> None:
    command = live()
    assert command.address

    assert [line["look"] for line in command.records("look_preparation.ended")] == [
        watch_live.LOOK_NAMES[0]
    ]

    command.post("/end")
    command.ended()


@pytest.mark.parametrize("stop", [signal.SIGINT, signal.SIGTERM])
def test_a_stop_signal_ends_the_service_and_the_command_quietly(
    live: Callable[..., Live], stop: signal.Signals
) -> None:
    command = live()
    assert command.address

    command.command.send_signal(stop)

    # Sooner than the page's idle time would end it.
    assert wait_until(lambda: command.command.poll() is not None, ENDED_WITHIN_SECONDS)
    status, error = command.ended()
    assert status == 0
    assert f"stopped by {stop.name}" in command.run.printed()
    assert error.strip() == ""


@pytest.mark.parametrize("stop", [signal.SIGINT, signal.SIGTERM])
def test_a_viewer_request_relayed_after_a_stop_signal_ends_the_command_quietly(
    live: Callable[..., Live], stop: signal.Signals
) -> None:
    command = live()
    page = urlsplit(command.address)
    with socket.create_connection((page.hostname, page.port)) as unfinished:
        # An offer whose last bytes have not come keeps the page open past the service.
        unfinished.sendall(
            f"POST /viewers HTTP/1.1\r\nHost: {page.netloc}\r\n"
            "Content-Length: 10\r\n\r\nv=0".encode()
        )
        command.command.send_signal(stop)
        assert wait_until(
            lambda: bool(command.records("process.stopped")), ENDED_WITHIN_SECONDS
        )

        relayed = httpx2.delete(command.address + "viewers/unknown")
        unfinished.sendall(b"1234567")

        assert relayed.status_code == httpx2.codes.SERVICE_UNAVAILABLE
        assert wait_until(
            lambda: command.command.poll() is not None, ENDED_WITHIN_SECONDS
        )
    status, error = command.ended()
    assert status == 0
    assert "Traceback" not in error


def test_a_session_the_service_ends_ends_the_command_with_a_failure(
    live: Callable[..., Live], run: Run
) -> None:
    longer = run.directory / "longer.wav"
    write_audio(longer, seconds=MAX_QUEUED_AUDIO_SECONDS + 1)
    command = live(audio=[longer])
    command.post(f"/speak/{longer.name}")

    status, _ = command.ended()

    assert status == 1
    assert "ended: the session ended with too_large" in command.run.printed()


def test_a_process_below_the_command_that_is_not_ended_fails_the_command(
    live: Callable[..., Live],
) -> None:
    command = live(mishap="raise")
    assert command.address

    command.post("/end")

    # The process the harness leaves below the top stays: the run's cleanup ends it.
    status, error = command.run.finish(command.command)
    assert status == 1
    assert "a process below the command was not ended" in error


def test_a_run_that_reaches_the_cap_ends_at_the_cap(
    live: Callable[..., Live], run: Run
) -> None:
    run.cut_the_cap(CAP_TEST_SECONDS)
    command = live()

    status, _ = command.ended()

    assert status == 0
    assert "ended at the cap" in command.run.printed()
    assert run.processes() == []


def test_a_service_that_dies_ends_the_command_with_a_failure(
    live: Callable[..., Live],
) -> None:
    command = live()
    assert command.address

    os.kill(command.run.service_pid(), signal.SIGKILL)

    status, _ = command.ended()
    assert status != 0
    assert "ended: the session's connection closed" in command.run.printed()


@pytest.mark.parametrize(
    ("header", "value", "refused"),
    [
        ("Origin", "http://other.example", httpx2.codes.FORBIDDEN),
        ("Origin", "http://127.0.0.1:1", httpx2.codes.FORBIDDEN),
        ("Host", "other.example", httpx2.codes.BAD_REQUEST),
    ],
)
def test_a_request_for_another_host_or_from_another_origin_is_refused(
    live: Callable[..., Live], header: str, value: str, refused: int
) -> None:
    command = live()

    foreign = httpx2.post(command.address + "end", headers={header: value})

    assert foreign.status_code == refused
    assert command.post("/end") == httpx2.codes.NO_CONTENT
    status, _ = command.ended()
    assert status == 0
    assert "ended: the end button" in command.run.printed()


@pytest.mark.parametrize(
    ("asked", "content", "status", "code"),
    [
        pytest.param(
            "POST viewers",
            bytes(MAX_OFFER_BYTES + 1),
            httpx2.codes.CONTENT_TOO_LARGE,
            None,
            id="an offer over the wire's bound is refused with 413",
        ),
        pytest.param(
            "POST viewers",
            b"not an offer",
            REFUSAL_STATUS[RefusalCode.INVALID_REQUEST],
            RefusalCode.INVALID_REQUEST,
            id="an offer the service refuses is relayed with its status and code",
        ),
        pytest.param(
            "DELETE viewers/unknown",
            None,
            REFUSAL_STATUS[RefusalCode.NOT_FOUND],
            None,
            id="a viewer the service does not know is refused on delete",
        ),
    ],
)
def test_a_request_the_page_refuses_or_relays_answers_with_its_status(
    live: Callable[..., Live],
    asked: str,
    content: bytes | None,
    status: int,
    code: RefusalCode | None,
) -> None:
    command = live()

    method, path = asked.split()
    refused = httpx2.request(method, command.address + path, content=content)

    assert refused.status_code == status
    if code is not None:
        assert refused.json()["error"]["code"] == code
    command.post("/end")
    command.ended()


def test_a_request_from_the_pages_own_origin_is_answered(
    live: Callable[..., Live],
) -> None:
    command = live()
    origin = command.address.rstrip("/")

    own = httpx2.post(command.address + "end", headers={"Origin": origin})

    assert own.status_code == httpx2.codes.NO_CONTENT
    command.ended()


def test_the_page_is_given_the_relays_servers(live: Callable[..., Live]) -> None:
    command = live()

    given = httpx2.get(command.address + "ice")

    assert given.status_code == httpx2.codes.OK
    (server,) = given.json()
    (url,) = server["urls"]
    assert url.startswith("turn:127.0.0.1:")
    assert server["username"]
    assert server["credential"]
    assert command.post("/ice") == httpx2.codes.METHOD_NOT_ALLOWED

    command.post("/end")
    command.ended()


def test_the_page_lists_the_audio_files_and_speaks_the_one_it_is_told_to(
    live: Callable[..., Live], run: Run
) -> None:
    second = run.directory / "second.wav"
    write_audio(second, seconds=SECOND_SECONDS)
    command = live(audio=[second])
    assert httpx2.get(command.address + "files").json() == [run.audio.name, second.name]

    assert command.post(f"/speak/{second.name}") == httpx2.codes.NO_CONTENT
    assert wait_until(lambda: bool(command.sentences()), SENTENCE_WITHIN_SECONDS)
    assert command.sentences() == [SECOND_SECONDS * 1000]
    assert command.post("/speak/unknown.wav") == httpx2.codes.NOT_FOUND

    command.post("/end")
    command.ended()


def test_a_file_pressed_again_while_it_plays_is_spoken_again(
    live: Callable[..., Live], run: Run
) -> None:
    second = run.directory / "second.wav"
    write_audio(second, seconds=SECOND_SECONDS)
    gate = run.directory / "sentences.gate"
    run.hold_sentences_until(gate)
    command = live(audio=[second], card=True)

    assert command.post(f"/speak/{second.name}") == httpx2.codes.NO_CONTENT
    assert command.post(f"/speak/{second.name}") == httpx2.codes.NO_CONTENT
    gate.touch()

    assert wait_until(
        lambda: command.sentences() == [SECOND_SECONDS * 1000] * 2,
        SENTENCE_WITHIN_SECONDS,
    )
    command.post("/end")
    status, _ = command.ended()
    assert status == 0


def test_clear_is_accepted_while_a_sentence_plays(
    live: Callable[..., Live], run: Run
) -> None:
    command = live()
    command.post(f"/speak/{run.audio.name}")

    assert command.post("/clear") == httpx2.codes.NO_CONTENT

    command.post("/end")
    command.ended()


def test_a_card_run_starts_under_probe_run_and_ends_at_the_button(
    live: Callable[..., Live], run: Run
) -> None:
    command = live(card=True)
    assert command.address

    command.post("/end")

    status, _ = command.ended()
    assert status == 0
    assert run.probe_run_log.read_text().startswith(
        f"-k {KILL_GRACE_SECONDS} {CAP_SECONDS} "
    )


def test_a_card_without_room_for_the_cap_starts_nothing(
    live: Callable[..., Live], run: Run
) -> None:
    run.write_reading(NO_ROOM_FOR_THE_CAP)
    command = live(card=True)

    status, error = command.ended()

    assert status != 0
    assert "refused" in error
    assert not run.probe_run_log.exists()


def test_a_card_that_falls_below_the_floor_ends_the_service(
    live: Callable[..., Live], run: Run
) -> None:
    run.breach_while_loading()
    command = live(card=True)

    status, error = command.ended()

    assert status != 0
    assert "watchdog breach" in error


@pytest.mark.parametrize("held", [(0,), (1,), (0, 1)], ids=["page", "relay", "both"])
def test_a_forwarded_port_another_process_holds_ends_the_command_with_a_failure(
    held: tuple[int, ...],
    live: Callable[..., Live],
    run: Run,
    tmp_path: Path,
) -> None:
    release = tmp_path / "release"
    run.environment["PROBE_RUN_HOLD"] = str(release)
    command = live(card=True)
    assert wait_until(run.probe_run_log.exists, APPEARS_WITHIN_SECONDS)
    page_port, relay_port = re.findall(
        r"(?<!\S)-p (\d+)", run.probe_run_log.read_text()
    )

    ports = (page_port, relay_port)
    with contextlib.ExitStack() as holders:
        for index in held:
            holders.enter_context(
                socket.create_server(("127.0.0.1", int(ports[index])))
            )
        release.touch()
        status, error = command.ended()

    assert status != 0
    refusals = [line for line in lines(error) if "probe-run could not forward" in line]
    assert len(refusals) == 1
    assert re.findall(r"\d{4,5}", refusals[0].partition("(status")[0]) == [
        ports[index] for index in held
    ]
    assert run.processes() == []


@pytest.mark.parametrize(
    "status", sorted(watch_live.PROBE_RUN_UNSTARTED_STATUSES), ids=str
)
def test_a_probe_run_that_refuses_to_start_is_not_blamed_on_a_forwarded_port(
    status: int, live: Callable[..., Live], run: Run
) -> None:
    run.with_probe_run_ending_at_once(status)
    command = live(card=True)

    exit_status, error = command.ended()

    assert exit_status != 0
    assert "probe-run: its own reason" in error
    assert "could not forward" not in error


def test_a_host_without_coturn_is_refused_before_any_service_starts(
    given: Callable[..., list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "")

    assert "coturn" in _refusal(given())


def test_a_relay_that_ends_without_listening_leaves_no_credential_file_in_the_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binaries = tmp_path / "bin"
    binaries.mkdir()
    seen = tmp_path / "seen"
    stand_in = binaries / live_relay.RELAY_PROGRAM
    stand_in.write_text(
        f'#!/bin/sh\nprintf "%s %s" "$2" "$(stat -c %a "$2")" > {seen}\n'
    )
    stand_in.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binaries}:{os.environ['PATH']}")
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        port = holder.getsockname()[1]

        with (
            pytest.raises(card_drive.DriveError, match=rf"relay.*port {port}"),
            live_relay.running_relay(port, tmp_path),
        ):
            pass
    assert seen.read_text() == f"{tmp_path / 'turn.conf'} 600"
    assert not (tmp_path / "turn.conf").exists()


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("", id="empty"),
        pytest.param("not a port", id="text"),
        pytest.param("-5000", id="negative"),
        pytest.param("5000.0", id="fraction"),
        pytest.param("0x1388", id="hexadecimal"),
        pytest.param("\u0665\u0660\u0660\u0660", id="non-ascii-digits"),
        pytest.param(str(watch_live.MIN_RELAY_PORT - 1), id="below-the-range"),
        pytest.param(str(watch_live.MAX_RELAY_PORT + 1), id="above-the-range"),
        pytest.param("5000 --no-auth", id="trailing-argument"),
    ],
)
def test_a_relay_port_file_that_holds_no_port_in_range_is_refused_with_one_line(
    tmp_path: Path, content: str
) -> None:
    fragment = tmp_path / "fragment.html"
    relay_port_file(fragment).write_text(content)

    with pytest.raises(SystemExit, match=r"^the relay port file holds [^\n]*$"):
        watch_live.checked_relay_port(fragment)


@pytest.mark.parametrize(
    "content",
    [str(watch_live.MIN_RELAY_PORT), str(watch_live.MAX_RELAY_PORT)],
    ids=["lowest", "highest"],
)
def test_a_relay_port_file_with_a_port_in_range_gives_that_port(
    tmp_path: Path, content: str
) -> None:
    fragment = tmp_path / "fragment.html"
    relay_port_file(fragment).write_text(content)

    assert watch_live.checked_relay_port(fragment) == int(content)


@pytest.fixture
def given(tmp_path: Path, package: Path) -> Callable[..., list[str]]:
    """The command line with a good audio file, which a case changes one part of."""
    good = tmp_path / "speech.wav"
    write_audio(good, seconds=1)

    def arguments(
        *,
        log: Path | None = None,
        audio: list[Path] | None = None,
        package_at: Path | None = None,
        dry_run: bool = True,
    ) -> list[str]:
        return [
            "--log",
            str(log or tmp_path / "service.log"),
            "--audio",
            *map(str, audio or [good]),
            "--package",
            str(package_at or package),
            *(["--dry-run"] if dry_run else []),
        ]

    return arguments


def _refusal(arguments: list[str]) -> str:
    with pytest.raises(SystemExit) as refused:
        watch_live.main(arguments)
    return str(refused.value)


def test_audio_that_is_not_mono_is_refused_before_any_service_starts(
    given: Callable[..., list[str]], tmp_path: Path
) -> None:
    stereo = tmp_path / "stereo.wav"
    write_audio(stereo, seconds=1, channels=2)

    assert "mono 16-bit" in _refusal(given(audio=[stereo]))


def test_a_file_name_given_twice_is_refused(
    given: Callable[..., list[str]], tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    write_audio(elsewhere / "speech.wav", seconds=1)

    message = _refusal(given(audio=[tmp_path / "speech.wav", elsewhere / "speech.wav"]))

    assert "twice" in message


def test_a_log_in_a_missing_directory_is_refused(
    given: Callable[..., list[str]], tmp_path: Path
) -> None:
    assert "--log" in _refusal(given(log=tmp_path / "missing" / "service.log"))


def test_a_browser_package_that_is_not_built_is_refused(
    given: Callable[..., list[str]], tmp_path: Path
) -> None:
    assert "not built" in _refusal(given(package_at=tmp_path))


def test_a_look_image_the_service_refuses_is_refused(
    given: Callable[..., list[str]], tmp_path: Path
) -> None:
    message = _refusal([*given(), "--look-image", str(tmp_path / "missing.png")])

    assert "--look-image" in message


def test_a_card_run_needs_the_providers_root(
    given: Callable[..., list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VIDEO_PROVIDER_ROOT", raising=False)

    assert "VIDEO_PROVIDER_ROOT" in _refusal(given(dry_run=False))


@pytest.mark.parametrize(
    ("viewers", "elapsed", "expired"),
    [(0, 59, False), (0, 60, True), (1, 600, False)],
)
def test_the_idle_time_runs_only_while_no_viewer_is_attached(
    *, viewers: int, elapsed: float, expired: bool
) -> None:
    idle = watch_live.Idle(seconds=60)
    idle.expired(0, 1, 1)

    assert idle.expired(elapsed, viewers, 1) is expired


def test_the_idle_time_does_not_run_before_the_first_viewer_attaches() -> None:
    idle = watch_live.Idle(seconds=60)

    assert not idle.expired(600, 0, 0)


def test_the_idle_time_starts_over_when_the_last_viewer_leaves() -> None:
    idle = watch_live.Idle(seconds=60)
    idle.expired(100, 1, 1)

    assert not idle.expired(159, 0, 1)
    assert idle.expired(160, 0, 1)


def test_a_viewer_gone_between_two_polls_still_starts_the_idle_time() -> None:
    idle = watch_live.Idle(seconds=60)

    assert not idle.expired(100, 0, 1)
    assert not idle.expired(159, 0, 1)
    assert idle.expired(160, 0, 1)


class _ViewerLines(card_drive.Service):
    """A service whose log holds `lines` for the event asked of it."""

    def __init__(self, *lines: JsonObject) -> None:
        self._lines = list(lines)

    def lines(self, event: str) -> list[JsonObject]:
        del event
        return self._lines


class _Admitted(watch_live.LivePage):
    """A page whose relay has admitted `admitted` offers."""

    def __init__(self, admitted: int) -> None:
        self.admitted = admitted


_ADMITTED_ENDED: JsonObject = {"outcome": "ok", "ended_by": "peer_closed"}
_REFUSED: JsonObject = {"outcome": "refused", "reason": "unavailable"}
_FAILED_LINE: JsonObject = {"outcome": "failed"}


@pytest.mark.parametrize(
    ("admitted", "lines", "attached"),
    [
        (0, [], 0),
        (2, [_ADMITTED_ENDED], 1),
        (2, [_ADMITTED_ENDED, _ADMITTED_ENDED], 0),
        (1, [_REFUSED], 1),
        (1, [_FAILED_LINE], 1),
    ],
)
def test_the_viewers_attached_are_the_admitted_ones_that_have_not_ended(
    admitted: int, lines: list[JsonObject], attached: int
) -> None:
    page = _Admitted(admitted)

    assert watch_live.viewers_attached(_ViewerLines(*lines), page) == attached


def test_the_idle_end_counts_a_viewer_admitted_and_ended_before_the_first_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch_live, "IDLE_POLL_SECONDS", 0)
    ended: list[str] = []
    service = _ViewerLines(_ADMITTED_ENDED)
    page = _Admitted(1)

    def over(reason: str, *, failed: bool = False) -> None:
        del failed
        ended.append(reason)

    asyncio.run(
        asyncio.wait_for(watch_live.end_when_unwatched(service, page, 0, over), 5)
    )

    assert ended == ["no viewer for 0 seconds"]


def _browser_of(page: watch_live.LivePage, package: Path) -> httpx2.AsyncClient:
    """A client of the page's own routes, on the page's loopback host."""
    no_ice = IceConfiguration(ice_servers=[], ice_transport_policy="all")
    application = watch_live.application(page, package, no_ice)
    transport = httpx2.ASGITransport(application, raise_app_exceptions=False)
    return httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1")


_SESSION_ID = "session-1"
_ANSWER = b"v=0 answer"


def _service_answer(status: str, body: bytes = b"", *headers: str) -> bytes:
    head = [f"HTTP/1.1 {status}", *headers, f"Content-Length: {len(body)}", "", ""]
    return "\r\n".join(head).encode() + body


_CREATED = _service_answer(
    "201 Created",
    _ANSWER,
    "Content-Type: application/sdp",
    f"Location: {viewer_path(_SESSION_ID, 'viewer-1')}",
)
_BUSY = _service_answer(
    "429 Too Many Requests",
    b'{"error": {"message": "other words", "type": "t", "param": "p", "code": "busy"}}',
)
_FAILED = _service_answer("500 Internal Server Error", b"a traceback")
_NOT_HTTP = b"no http\r\n\r\n"
_REBUILT_BUSY = refusal(RefusalCode.BUSY).model_dump(mode="json")


@pytest.mark.parametrize(
    ("asked", "service_answer", "status", "body"),
    [
        ("POST viewers", _CREATED, 201, _ANSWER),
        ("POST viewers", _BUSY, 429, _REBUILT_BUSY),
        ("POST viewers", _FAILED, 500, b""),
        ("POST viewers", _NOT_HTTP, 503, b""),
        ("DELETE viewers/viewer-1", _service_answer("200 OK"), 200, b""),
        ("DELETE viewers/viewer-1", _BUSY, 429, b""),
        ("DELETE viewers/viewer-1", _FAILED, 500, b""),
        ("DELETE viewers/viewer-1", _NOT_HTTP, 503, b""),
        ("DELETE viewers/no%20viewer", _FAILED, 404, b""),
    ],
    ids=[
        "an added viewer is answered under the page's own path",
        "a refused offer gets the wire's body of its code",
        "an offer answered unexpectedly gets the status alone",
        "an offer with no answer is 503",
        "an ended viewer is 200",
        "a refused ending gets the status alone",
        "an ending answered unexpectedly gets the status alone",
        "an ending with no answer is 503",
        "an id that cannot be one is 404 and never reaches the service",
    ],
)
def test_the_pages_viewer_route_answers_what_the_services_answer_says(
    tmp_path: Path,
    asked: str,
    service_answer: bytes,
    status: int,
    body: bytes | dict[str, object],
) -> None:
    async def answer(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        if length := re.search(rb"(?i)content-length: *([0-9]+)", head):
            await reader.readexactly(int(length[1]))
        writer.write(service_answer)
        writer.close()

    session = types.SimpleNamespace(
        created=types.SimpleNamespace(session=types.SimpleNamespace(id=_SESSION_ID))
    )
    identity = types.SimpleNamespace(
        tokens=lambda: CallerTokens("a-workload-token", "a-person-token")
    )

    def over(reason: str, *, failed: bool = False) -> None:
        del reason, failed

    async def scenario() -> httpx2.Response:
        async with await asyncio.start_server(answer, "127.0.0.1", 0) as service:
            port = service.sockets[0].getsockname()[1]
            bounds = ViewerBounds(
                f"http://127.0.0.1:{port}", ENDED_WITHIN_SECONDS, 64 * 1024
            )
            page = watch_live.LivePage(
                bounds,
                cast("Identity", identity),
                cast("Session", session),
                {},
                over,
            )
            async with _browser_of(page, tmp_path) as browser:
                return await browser.request(*asked.split(), content=b"v=0")

    response = asyncio.run(asyncio.wait_for(scenario(), ENDED_WITHIN_SECONDS))

    assert response.status_code == status
    if isinstance(body, dict):
        assert response.json() == body
    else:
        assert response.content == body
    if status == HTTPStatus.CREATED:
        assert response.headers["Location"] == "/viewers/viewer-1"
        assert response.headers["Content-Type"] == "application/sdp"


_STATE_IS = "document.getElementById('state').dataset.state === '{}'"
_NOTE_IS = "document.getElementById('note').textContent === '{}'"
_WITHIN_MILLISECONDS = 30_000


@pytest.mark.browser
def test_the_page_shows_the_face_speaks_a_file_and_ends_at_its_button(
    live: Callable[..., Live], tmp_path: Path
) -> None:
    command = live("--package", str(PACKAGE_BUILD))
    address = command.address

    async def scenario() -> None:
        async with opened(address, tmp_path / "profile") as page:
            for step, label in (("watch", "live"), ("speak", None), ("clear", None)):
                await page.click(f"#{step}")
                if label is not None:
                    await page.wait_for_function(
                        _STATE_IS.format(label), timeout=_WITHIN_MILLISECONDS
                    )
            await page.wait_for_function(_NOTE_IS.format("Abgeschnitten"))
            await page.click("#end")
            await page.wait_for_function(_STATE_IS.format("ended"))

    asyncio.run(scenario())

    status, _ = command.ended()
    assert status == 0
    assert command.sentences()


async def _until_live(page: Page) -> None:
    await page.click("#watch")
    await page.wait_for_function(_STATE_IS.format("live"), timeout=_WITHIN_MILLISECONDS)


@pytest.mark.browser
def test_the_relays_credential_reaches_no_log_no_output_and_no_process_listing(
    live: Callable[..., Live], run: Run, tmp_path: Path
) -> None:
    command = live("--package", str(PACKAGE_BUILD))
    address = command.address
    (server,) = httpx2.get(address + "ice").json()
    seen: dict[str, str] = {}

    async def scenario() -> None:
        async with opened(address, tmp_path / "profile") as page:
            await _until_live(page)
            (relay_log,) = run.scratch.glob("watch-live-*/turn.log")
            seen["relay log"] = relay_log.read_text(errors="replace")
            seen["process listing"] = "\n".join(run.processes())
            await page.click("#end")
            await page.wait_for_function(_STATE_IS.format("ended"))

    asyncio.run(scenario())

    status, error = command.ended()
    seen["service log"] = command.log.read_text(errors="replace")
    seen["output"] = run.printed()
    seen["error output"] = error
    assert status == 0
    # The relay carried the media on this user, so its verbose log holds session lines
    # that the password could leak into.
    assert server["username"] in seen["relay log"]
    # Only the names of the sources that hold the credential are asserted on: a failure
    # must not print the credential.
    assert [name for name, text in seen.items() if server["credential"] in text] == []


@pytest.mark.browser
def test_a_page_whose_tab_closed_ends_after_its_idle_time(
    live: Callable[..., Live], tmp_path: Path
) -> None:
    command = live("--package", str(PACKAGE_BUILD), "--idle-seconds", "5")
    address = command.address

    async def scenario() -> None:
        async with opened(address, tmp_path / "profile") as page:
            await _until_live(page)
            await page.close()

    asyncio.run(scenario())

    status, _ = command.ended()
    assert status == 0
    assert "ended: no viewer for 5 seconds" in command.run.printed()


class _EndingConnection:
    """A connection whose session ends while a press is sent and the page reads.

    Like a websockets connection it refuses a second `recv` while one is in progress,
    and a send to an ended session raises `ConnectionClosed`.
    """

    def __init__(self) -> None:
        self.sending = asyncio.Event()
        self.reading = asyncio.Event()
        self._send_ended = asyncio.get_running_loop().create_future()
        self._event = asyncio.get_running_loop().create_future()
        self._reading = False
        self._delivered = False

    async def send(self, message: str | bytes) -> None:
        del message
        self.sending.set()
        await self._send_ended
        raise ConnectionClosedOK(None, None)

    async def recv(self) -> str:
        if self._reading:
            message = "cannot call recv while another coroutine is already running recv"
            raise ConcurrencyError(message)
        if self._delivered:
            raise ConnectionClosedOK(None, None)
        self._reading = True
        self.reading.set()
        try:
            return await self._event
        finally:
            self._reading = False
            self._delivered = True

    def __aiter__(self) -> _EndingConnection:
        return self

    async def __anext__(self) -> str:
        try:
            return await self.recv()
        except ConnectionClosedOK:
            raise StopAsyncIteration from None

    def end(self, event: str) -> None:
        """End the session: the press wakes first, then the reader gets `event`."""
        self._send_ended.set_result(None)
        self._event.set_result(event)


def test_a_press_while_the_session_ends_answers_503(tmp_path: Path) -> None:
    error = ErrorEvent(
        error=SessionFailure(
            message="the session ended", type="error", code=RefusalCode.BUSY, param=None
        )
    ).model_dump_json()

    async def scenario() -> int:
        connection = _EndingConnection()
        session = Session(connection, SessionCreated.model_construct())
        ends: list[watch_live.PageEnd] = []

        def over(reason: str, *, failed: bool = False) -> None:
            ends.append(watch_live.PageEnd(reason, failed))

        page = watch_live.LivePage(
            ViewerBounds("http://127.0.0.1:1", ENDED_WITHIN_SECONDS, 1),
            cast("Identity", None),
            session,
            {},
            over,
        )
        async with _browser_of(page, tmp_path) as browser:
            reader = asyncio.create_task(watch_live.end_with_session(session, over))
            await connection.reading.wait()
            pressing = asyncio.create_task(browser.post("/clear"))
            await connection.sending.wait()
            connection.end(error)
            answered = await pressing
            await reader
        assert [end.failed for end in ends] == [True]
        return answered.status_code

    status = asyncio.run(asyncio.wait_for(scenario(), ENDED_WITHIN_SECONDS))

    assert status == httpx2.codes.SERVICE_UNAVAILABLE
