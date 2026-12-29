"""The process adapter against a real child: the fake provider, and scripted ones."""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import pytest
from video_provider_contract import DecodedImage, ProviderFailedError
from video_provider_contract.protocol import MAX_PCM_BYTES
from video_provider_contract.worker import CARD_MEMORY_MB_ENV, MAX_IMAGE_PIXELS_ENV

from support.scripted_session import SessionScenario, played
from support.service_support import logged_field
from support.session_support import pcm, sentence_events
from support.worker_support import (
    CALL_SECONDS,
    SHORT_BOUNDS,
    MakeProvider,
    install_worker,
    wait_until_gone,
)
from video_client.session_wire import ErrorEvent, OutputAudioBufferStopped
from video_client.wire import RefusalCode
from video_service.provider_process import (
    ProcessBounds,
    ProcessFailure,
    ProcessProvider,
    ProviderLaunch,
)
from video_service.runtime import REAL_TIME

if TYPE_CHECKING:
    from pathlib import Path

    from _pytest.mark.structures import ParameterSet

pytestmark = pytest.mark.integration

_RATE = 16_000
_WAIT_SECONDS = 20.0
# A bound no test run reaches: a path that waited for it would hang.
_NEVER_SECONDS = 1e6
_IMAGE = DecodedImage(2, 2, bytes(12))
_LOUD = b"\xff\x7f" * (_RATE // 25)
_QUIET = bytes(2 * (_RATE // 25))
_MOZART = "mozart"
# One binary message longer than a frame of the protocol holds.
_LONG_MESSAGE_MS = 2_500

# A service that starts the worker it is given, says so and waits to be killed.
_SERVICE = """
import sys, threading
from pathlib import Path
from video_service.provider_process import (
    ProcessBounds, ProcessProvider, ProviderLaunch,
)

provider = ProcessProvider(
    ProviderLaunch(Path(sys.argv[1]), 1, None), ProcessBounds(), 5.0
)
provider.start()
print("started", flush=True)
threading.Event().wait()
"""


def _wait_for_worker(tmp_path: Path) -> None:
    """Block until the scripted worker calls `tell()`."""
    with (tmp_path / "worker.fifo").open("rb") as fifo:
        fifo.read(1)


_RECORD_ENVIRONMENT = """
import json
with open(os.environ["STUB_PIDFILE"] + ".env", "w") as record:
    json.dump(dict(os.environ), record)
ready()
serve()
"""


def _child_environment(
    make_provider: MakeProvider, stub_environment: Path, **launch: object
) -> dict[str, str]:
    provider = make_provider(_RECORD_ENVIRONMENT, **launch)
    provider.start()
    record = stub_environment.with_name(stub_environment.name + ".env")
    return json.loads(record.read_text(encoding="utf-8"))


@pytest.mark.parametrize("ambient", [None, "77"])
def test_a_child_without_a_cap_gets_none(
    ambient: str | None,
    make_provider: MakeProvider,
    stub_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CONFIG-3: the child's cap is the launch's value, never an inherited one."""
    if ambient is None:
        monkeypatch.delenv(CARD_MEMORY_MB_ENV, raising=False)
    else:
        monkeypatch.setenv(CARD_MEMORY_MB_ENV, ambient)

    received = _child_environment(make_provider, stub_environment)

    assert CARD_MEMORY_MB_ENV not in received


def test_the_cap_and_the_image_bound_of_the_launch_replace_inherited_values(
    make_provider: MakeProvider,
    stub_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CONFIG-3: the child's cap is the launch's value, never an inherited one."""
    monkeypatch.setenv(CARD_MEMORY_MB_ENV, "77")
    monkeypatch.setenv(MAX_IMAGE_PIXELS_ENV, "88")

    received = _child_environment(
        make_provider, stub_environment, card_memory_mb=1024, max_image_pixels=4096
    )

    assert received[CARD_MEMORY_MB_ENV] == "1024"
    assert received[MAX_IMAGE_PIXELS_ENV] == "4096"


def test_a_child_inherits_the_rest_of_the_service_environment(
    make_provider: MakeProvider,
    stub_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "1")

    received = _child_environment(make_provider, stub_environment)

    assert received["CUDA_VISIBLE_DEVICES"] == "1"


def test_the_fake_child_serves_a_session_from_start_to_close(
    make_provider: MakeProvider,
) -> None:
    provider = make_provider()

    info = provider.start()
    provider.prepare(_MOZART, _IMAGE)
    session = provider.open_session(_MOZART)
    at_rest = session.idle_frame()
    played = [*session.feed(_LOUD, _RATE), *session.finish_sentence()]
    session.clear()
    session.close()

    assert info.video.frame_rate > 0
    assert len(at_rest.rgb) == info.video.width * info.video.height * 3
    assert played
    assert all(frame.rgb != at_rest.rgb for frame in played)
    assert not provider.failed


def test_two_sessions_share_one_child_without_mixing_their_frames(
    make_provider: MakeProvider,
) -> None:
    provider = make_provider()
    provider.start()
    provider.prepare(_MOZART, _IMAGE)
    loud = provider.open_session(_MOZART)
    quiet = provider.open_session(_MOZART)
    at_rest = loud.idle_frame()

    with ThreadPoolExecutor(max_workers=2) as pool:
        loud_frames = pool.submit(lambda: list(loud.feed(_LOUD, _RATE)))
        quiet_frames = pool.submit(lambda: list(quiet.feed(_QUIET, _RATE)))

    assert [frame.rgb != at_rest.rgb for frame in loud_frames.result()] == [True]
    assert [frame.rgb == at_rest.rgb for frame in quiet_frames.result()] == [True]


def test_a_failed_request_fails_that_call_and_the_provider_serves_on(
    make_provider: MakeProvider,
) -> None:
    provider = make_provider(
        """
        ready()
        request()
        send(encode_failed(FailureCode.REQUEST))
        serve()
        """
    )
    provider.start()

    with pytest.raises(ProviderFailedError):
        provider.prepare(_MOZART, _IMAGE)
    provider.prepare(_MOZART, _IMAGE)

    assert not provider.failed


def test_a_clear_fences_out_the_frames_of_a_request_sent_before_it(
    make_provider: MakeProvider, tmp_path: Path
) -> None:
    provider = make_provider(
        """
        ready()
        serve(2)
        stale = request()
        tell()
        cleared = request()
        send(ProtocolFrame(FrameKind.FRAMES, stale.payload[:4] + PICTURE))
        answer(cleared)
        serve()
        """
    )
    provider.start()
    provider.prepare(_MOZART, _IMAGE)
    session = provider.open_session(_MOZART)

    with ThreadPoolExecutor(max_workers=1) as pool:
        in_flight = pool.submit(lambda: list(session.feed(_LOUD, _RATE)))
        _wait_for_worker(tmp_path)
        session.clear()

    assert in_flight.result() == []
    assert session.idle_frame()
    assert not provider.failed


def _exercise(provider: ProcessProvider) -> None:
    provider.start()
    provider.prepare(_MOZART, _IMAGE)
    session = provider.open_session(_MOZART)
    session.feed(_LOUD, _RATE)
    session.idle_frame()


def _failure(
    body: str,
    reason: ProcessFailure,
    bounds: ProcessBounds | None = None,
    error_type: str | None = None,
) -> ParameterSet:
    if bounds is None:
        bounds = SHORT_BOUNDS if reason is ProcessFailure.TIMEOUT else ProcessBounds()
    return pytest.param(body, (reason.value, error_type), bounds, id=body)


@pytest.mark.parametrize(
    ("body", "logged", "bounds"),
    [
        _failure("raise SystemExit(3)", ProcessFailure.EXITED),
        _failure("hang()", ProcessFailure.TIMEOUT),
        _failure(
            "send(encode_failed(FailureCode.PROVIDER, error_type='NoCardError'))",
            ProcessFailure.REPORTED,
            error_type="NoCardError",
        ),
        _failure(
            "sys.stderr.write('x' * (2 << 20)); sys.stderr.flush(); hang()",
            ProcessFailure.STDERR_OVERSIZED,
            ProcessBounds(start_seconds=_WAIT_SECONDS),
        ),
        _failure("ready(); serve(1); request(); os._exit(1)", ProcessFailure.EXITED),
        _failure("ready(); request(); hang()", ProcessFailure.TIMEOUT),
        _failure("ready(); serve(1); request(); hang()", ProcessFailure.TIMEOUT),
        _failure("ready(); serve(2); request(); hang()", ProcessFailure.TIMEOUT),
        _failure(
            "ready(); serve(2); asked = request(); "
            "send(encode_failed(FailureCode.PROVIDER, session_of(asked.payload), "
            "'Boom'))",
            ProcessFailure.REPORTED,
            error_type="Boom",
        ),
        _failure(
            "send(ProtocolFrame(FrameKind.FAILED, "
            "struct.pack('!BI', FailureCode.PROVIDER, 0) + b'a b'))",
            ProcessFailure.PROTOCOL,
        ),
        _failure(
            "ready(); raw(b'\\x63\\x00\\x00\\x00\\x00'); hang()",
            ProcessFailure.PROTOCOL,
        ),
        _failure(
            "ready(); raw(struct.pack('!BI', FrameKind.FRAMES, 1 << 30)); hang()",
            ProcessFailure.PROTOCOL,
        ),
        _failure(
            "ready(); request(); "
            "raw(struct.pack('!BI', FrameKind.FRAMES, 16) + b'abc'); os._exit(0)",
            ProcessFailure.PROTOCOL,
        ),
        _failure(
            "ready(); request(); send(encode_session(FrameKind.OPENED, 1)); hang()",
            ProcessFailure.PROTOCOL,
        ),
        _failure(
            "ready(); serve(3); send(encode_session(FrameKind.CLEARED, 1)); hang()",
            ProcessFailure.PROTOCOL,
        ),
        _failure(
            "ready(); serve(2); asked = request(); "
            "send(encode_session(FrameKind.CLEARED, session_of(asked.payload)))",
            ProcessFailure.PROTOCOL,
        ),
        _failure("os.close(0); ready(); hang()", ProcessFailure.EXITED),
        _failure(
            "ready(); request(); send(ProtocolFrame(FrameKind.PREPARED, b'x')); hang()",
            ProcessFailure.PROTOCOL,
        ),
        _failure(
            "ready(); serve(2); asked = request(); "
            "send(ProtocolFrame(FrameKind.FRAMES, asked.payload[:4] + b'xx'))",
            ProcessFailure.PROTOCOL,
        ),
        _failure(
            "ready(); serve(3); asked = request(); "
            "send(ProtocolFrame(FrameKind.FRAMES, asked.payload[:4] + PICTURE * 2))",
            ProcessFailure.PROTOCOL,
        ),
    ],
)
def test_a_child_that_fails_ends_in_the_failed_path_without_a_hang(
    body: str,
    logged: tuple[str, str | None],
    bounds: ProcessBounds,
    make_provider: MakeProvider,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = make_provider(body, bounds)

    with caplog.at_level(logging.WARNING), pytest.raises(ProviderFailedError):
        _exercise(provider)

    assert provider.failed
    assert [
        (logged_field(r, "reason"), logged_field(r, "error_type"))
        for r in _failed_lines(caplog)
    ] == [logged]
    with pytest.raises(ProviderFailedError):
        provider.open_session(_MOZART)


@pytest.mark.parametrize("executable", ["missing", "not-executable"])
def test_a_worker_that_cannot_run_fails_the_start(
    executable: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / executable
    if executable == "not-executable":
        path.write_text("#!/bin/sh\n", encoding="utf-8")
    provider = ProcessProvider(
        ProviderLaunch(executable=path, max_image_pixels=1, card_memory_mb=None),
        ProcessBounds(),
        CALL_SECONDS,
    )

    with caplog.at_level(logging.WARNING), pytest.raises(ProviderFailedError):
        provider.start()

    assert provider.failed
    assert [logged_field(r, "reason") for r in caplog.records] == [
        ProcessFailure.UNAVAILABLE.value
    ]


def test_a_stop_during_the_load_ends_the_child_without_waiting_for_it(
    make_provider: MakeProvider, tmp_path: Path
) -> None:
    provider = make_provider("tell(); hang()", ProcessBounds())
    outcome: list[BaseException | None] = []

    def start() -> None:
        try:
            provider.start()
        except ProviderFailedError as error:
            outcome.append(error)

    loading = threading.Thread(target=start)
    loading.start()
    _wait_for_worker(tmp_path)

    provider.close()
    loading.join(timeout=_WAIT_SECONDS)

    assert not loading.is_alive()
    assert len(outcome) == 1


def test_a_killed_service_leaves_no_child(
    tmp_path: Path, stub_environment: Path
) -> None:
    worker = install_worker(
        tmp_path / "root",
        """
        from video_provider_contract.worker import run_worker
        from video_provider_fake import FakeProvider

        run_worker(FakeProvider())
        """,
    )
    service = subprocess.Popen(  # noqa: S603 - this interpreter, a fixed program
        [sys.executable, "-c", _SERVICE, str(worker)],
        stdout=subprocess.PIPE,
    )
    with service:
        try:
            assert service.stdout is not None
            service.stdout.readline()
            service.kill()
            service.wait()
        finally:
            service.kill()

    assert _worker_is_gone(stub_environment)


def test_a_service_killed_during_the_load_takes_its_worker_with_it(
    tmp_path: Path, stub_environment: Path
) -> None:
    worker = install_worker(
        tmp_path / "root",
        """
        from video_provider_contract.worker import run_worker

        class Loading:
            def start(self):
                held = hold()
                tell()
                time.sleep(3600)

        run_worker(Loading())
        """,
    )
    service = subprocess.Popen(  # noqa: S603 - this interpreter, a fixed program
        [sys.executable, "-c", _SERVICE, str(worker)],
        stdout=subprocess.PIPE,
    )
    with service:
        try:
            _wait_for_worker(tmp_path)
            service.kill()
            service.wait()
        finally:
            service.kill()

    assert _worker_is_gone(stub_environment)


def test_a_session_ends_unavailable_when_its_child_dies(
    make_provider: MakeProvider,
) -> None:
    provider = make_provider("ready(); serve(2); request(); os._exit(1)")
    provider.start()
    provider.prepare(_MOZART, _IMAGE)

    events = played(
        [], 0, SessionScenario(provider=provider, pacing=REAL_TIME, max_lag_ms=5_000)
    )

    failure = events[-1]
    assert isinstance(failure, ErrorEvent)
    assert failure.error.code is RefusalCode.UNAVAILABLE


@pytest.mark.parametrize(
    ("payload", "rate"),
    [(_LOUD, 0), (bytes(MAX_PCM_BYTES + 2), _RATE)],
    ids=["no-rate", "more-than-one-request-holds"],
)
def test_a_request_the_protocol_cannot_hold_fails_that_call_not_the_provider(
    make_provider: MakeProvider, payload: bytes, rate: int
) -> None:
    provider = make_provider()
    provider.start()
    session = provider.open_session(_MOZART)

    with pytest.raises(ProviderFailedError):
        session.feed(payload, rate)

    assert session.idle_frame()
    assert not provider.failed


def test_a_sentence_in_one_binary_message_of_any_length_plays_to_its_end(
    make_provider: MakeProvider,
) -> None:
    provider = make_provider()
    provider.start()
    provider.prepare(_MOZART, _IMAGE)
    start, end = sentence_events("s1")

    events = played(
        [start, pcm(_LONG_MESSAGE_MS), end],
        1,
        SessionScenario(provider=provider, pacing=REAL_TIME, max_lag_ms=5_000),
    )

    stopped = events[-1]
    assert isinstance(stopped, OutputAudioBufferStopped)
    assert stopped.audio_end_ms == _LONG_MESSAGE_MS


def test_a_closed_session_serves_no_frame(make_provider: MakeProvider) -> None:
    provider = make_provider()
    provider.start()
    session = provider.open_session(_MOZART)

    session.close()

    with pytest.raises(ProviderFailedError):
        session.idle_frame()


@pytest.mark.parametrize("phase", ["never_started", "started"])
def test_a_closed_provider_does_not_start(
    phase: str, make_provider: MakeProvider
) -> None:
    provider = make_provider()
    if phase == "started":
        provider.start()

    provider.close()

    with pytest.raises(ProviderFailedError):
        provider.start()


def test_a_second_close_kills_no_process_group(
    make_provider: MakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = make_provider()
    provider.start()
    provider.close()
    killed: list[int] = []

    def note_kill(pid: int, _signal: int) -> None:
        killed.append(pid)

    monkeypatch.setattr(os, "killpg", note_kill)

    provider.close()

    assert killed == []


_START_DESCENDANT = (
    "import subprocess; "
    "helper = subprocess.Popen(['sleep', '60'], stdin=subprocess.DEVNULL, "
    "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
    "open(os.environ['STUB_PIDFILE'] + '.descendant', 'w').write(str(helper.pid)); "
)


def _descendant_is_gone(stub_environment: Path) -> bool:
    record = stub_environment.with_name(stub_environment.name + ".descendant")
    descendant = int(record.read_text(encoding="utf-8"))
    return wait_until_gone(descendant, _WAIT_SECONDS)


def _worker_is_gone(stub_environment: Path) -> bool:
    return wait_until_gone(
        int(stub_environment.read_text(encoding="utf-8")), _WAIT_SECONDS
    )


def _failed_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.msg == "provider.failed"]


def test_a_worker_that_exits_takes_its_descendants_with_it(
    make_provider: MakeProvider, stub_environment: Path
) -> None:
    provider = make_provider(_START_DESCENDANT + "os._exit(1)")

    with pytest.raises(ProviderFailedError):
        provider.start()

    assert _descendant_is_gone(stub_environment)


def test_a_worker_that_reports_its_failure_and_exits_logs_its_own_status(
    make_provider: MakeProvider,
    stub_environment: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = make_provider(
        _START_DESCENDANT
        + "send(encode_failed(FailureCode.PROVIDER, error_type='Boom')); os._exit(7)"
    )

    with caplog.at_level(logging.WARNING), pytest.raises(ProviderFailedError):
        provider.start()

    (line,) = _failed_lines(caplog)
    assert (logged_field(line, "reason"), logged_field(line, "exit_status")) == (
        ProcessFailure.REPORTED.value,
        7,
    )
    assert _descendant_is_gone(stub_environment)


def test_a_worker_that_reports_its_failure_and_hangs_is_killed_after_the_bound(
    make_provider: MakeProvider, caplog: pytest.LogCaptureFixture
) -> None:
    provider = make_provider(
        "send(encode_failed(FailureCode.PROVIDER, error_type='Boom')); hang()",
        ProcessBounds(reported_exit_seconds=SHORT_BOUNDS.reported_exit_seconds),
    )

    with caplog.at_level(logging.WARNING), pytest.raises(ProviderFailedError):
        provider.start()

    (line,) = _failed_lines(caplog)
    assert logged_field(line, "exit_status") == -signal.SIGKILL


def test_a_start_that_the_worker_rejects_kills_it_without_waiting_for_it(
    make_provider: MakeProvider, caplog: pytest.LogCaptureFixture
) -> None:
    provider = make_provider(
        "send(encode_failed(FailureCode.REQUEST)); hang()",
        ProcessBounds(reported_exit_seconds=_NEVER_SECONDS),
    )

    with caplog.at_level(logging.WARNING), pytest.raises(ProviderFailedError):
        provider.start()

    (line,) = _failed_lines(caplog)
    assert logged_field(line, "exit_status") == -signal.SIGKILL


def test_closing_while_failing_kills_the_process_group_once(
    make_provider: MakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = make_provider("ready()\nhang()")
    provider.start()
    killed: list[int] = []
    real_killpg = os.killpg
    start_together = threading.Barrier(2)

    def recorded_killpg(pgid: int, sig: int) -> None:
        killed.append(pgid)
        real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", recorded_killpg)

    def close_together() -> None:
        start_together.wait(timeout=_WAIT_SECONDS)
        provider.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(close_together)
        second = pool.submit(close_together)
        first.result()
        second.result()

    assert len(killed) == 1
