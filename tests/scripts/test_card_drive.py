"""The service as a process of its own, against a real service and its logs."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from typing import TYPE_CHECKING, Final

import pytest
from websockets.asyncio.server import serve

import card_drive
import card_identity
import card_inputs
from card_drive import Service
from support.prove_card_support import (
    APPEARS_WITHIN_SECONDS,
    GONE_WITHIN_SECONDS,
    SCRIPTS,
    ended,
    marked_processes,
)
from support.wait_support import ENDS_WITHIN_SECONDS, wait_until

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from contextlib import AbstractContextManager
    from pathlib import Path

    from websockets.asyncio.server import ServerConnection

pytestmark = pytest.mark.integration

MARKER: Final = "CARD_DRIVE_TEST_MARKER"
# Holds the service the way the proof does and reports the pids it should take with it.
SERVICE_HOLDER: Final = """
import json
import sys
import time
from pathlib import Path

import card_drive
import card_identity
import card_processes

directory = Path(sys.argv[1])
with (
    card_identity.throwaway_identity(directory, card_drive.HOST) as identity,
    card_drive.running_service(
        card_drive.ServiceStart(
            identity=identity,
            log=directory / "service.log",
            max_lag_ms=500,
            compiler_home=directory,
            service_started_file=directory / "service.record",
        )
    ) as service,
):
    pids = [service.process.pid, *card_processes.worker_pids(service.process.pid)]
    (directory / "pids.json").write_text(json.dumps(pids))
    time.sleep(3600)
"""


def test_the_service_and_its_worker_end_with_the_process_that_started_them(
    tmp_path: Path,
) -> None:
    script = tmp_path / "service_holder.py"
    script.write_text(SERVICE_HOLDER)
    holder = subprocess.Popen(  # noqa: S603 - this interpreter and a script the test wrote
        [sys.executable, str(script), str(tmp_path)],
        env=os.environ | {"PYTHONPATH": str(SCRIPTS)},
    )
    pids_file = tmp_path / "pids.json"
    try:
        assert wait_until(pids_file.exists, APPEARS_WITHIN_SECONDS)
        pids = json.loads(pids_file.read_text())
    finally:
        holder.kill()
        holder.wait(timeout=ENDS_WITHIN_SECONDS)

    gone = wait_until(lambda: all(ended(pid) for pid in pids), GONE_WITHIN_SECONDS)

    assert len(pids) > 1
    assert gone


def test_a_line_the_service_has_not_ended_is_read_on_a_later_poll(
    tmp_path: Path,
) -> None:
    log = tmp_path / "own.log"
    log.write_text(
        '{"event": "session.started", "id": 1}\n{"event": "session.started", "id',
        encoding="utf-8",
    )
    with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
        reader = card_drive.Service(child, 0, log)

        assert reader.lines("session.started") == [
            {"event": "session.started", "id": 1}
        ]

        log.write_text(log.read_text(encoding="utf-8") + '": 2}\n', encoding="utf-8")

        assert [record["id"] for record in reader.lines("session.started")] == [1, 2]


def service_on(
    tmp_path: Path,
    identity: card_identity.Identity,
    provider: Mapping[str, str] = card_inputs.FAKE_PROVIDER,
) -> AbstractContextManager[Service]:
    return card_drive.running_service(
        card_drive.ServiceStart(
            identity=identity,
            log=tmp_path / "service.log",
            max_lag_ms=500,
            compiler_home=tmp_path,
            service_started_file=tmp_path / "service.record",
            provider=provider,
        )
    )


@pytest.fixture
def service(tmp_path: Path) -> Iterator[tuple[Service, card_identity.Identity]]:
    """A running service on the fake provider, with the identity its callers use."""
    with (
        card_identity.throwaway_identity(tmp_path, card_drive.HOST) as identity,
        service_on(tmp_path, identity) as running,
    ):
        yield running, identity


@pytest.mark.parametrize(
    ("message", "provider", "ready_within"),
    [
        pytest.param(
            "exited before it was ready",
            {card_inputs.PROVIDER_VARIABLE: "no-such-provider"},
            None,
            id="exits-before-ready",
        ),
        pytest.param(
            "not ready in time",
            card_inputs.FAKE_PROVIDER,
            0.0,
            id="not-ready-within-bound",
        ),
    ],
)
def test_a_service_that_does_not_become_ready_is_a_drive_error_and_leaves_no_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    provider: Mapping[str, str],
    ready_within: float | None,
) -> None:
    if ready_within is not None:

        def within(_look_count: int, bound: float = ready_within) -> float:
            return bound

        monkeypatch.setattr(card_drive, "ready_within_seconds", within)
    marker = uuid.uuid4().hex
    monkeypatch.setenv(MARKER, marker)

    with (
        card_identity.throwaway_identity(tmp_path, card_drive.HOST) as identity,
        pytest.raises(card_drive.DriveError, match=message),
        service_on(tmp_path, identity, provider),
    ):
        pytest.fail("the service started")

    assert (tmp_path / "service.record").exists()
    assert marked_processes(MARKER, marker) == {}


def test_a_log_line_the_service_never_writes_is_a_drive_error(
    service: tuple[Service, card_identity.Identity], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(card_drive, "LINE_WITHIN_SECONDS", 0.5)

    waiting = service[0].line("missing_event")

    with pytest.raises(card_drive.DriveError, match="no missing_event line"):
        asyncio.run(waiting)


def test_a_viewer_offer_for_a_session_the_service_does_not_know_names_the_404(
    service: tuple[Service, card_identity.Identity],
) -> None:
    running, identity = service

    offer = card_drive.post_viewer_offer(running, identity, "unknown", "v=0")

    with pytest.raises(card_drive.DriveError, match="404"):
        asyncio.run(offer)


class _ServiceAt(Service):
    """A service of which a session opens at whatever listens on `port`."""

    def __init__(self, port: int) -> None:
        self.port = port


def test_a_session_that_does_not_start_with_session_created_is_a_drive_error(
    tmp_path: Path,
) -> None:
    async def scenario(identity: card_identity.Identity) -> None:
        async def another_event_first(connection: ServerConnection) -> None:
            await connection.send(json.dumps({"type": "session.updated"}))

        async with serve(another_event_first, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            stand_in = _ServiceAt(port)
            async with card_drive.opened_session(stand_in, identity, "alpha"):
                pytest.fail("the session opened")

    with card_identity.throwaway_identity(tmp_path, card_drive.HOST) as identity:
        opening = scenario(identity)

        with pytest.raises(card_drive.DriveError, match=r"session\.created"):
            asyncio.run(opening)
