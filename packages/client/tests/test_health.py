"""The health fetch against a raw listener: each outcome the wire allows."""

from __future__ import annotations

import json
import threading
import time
from typing import TYPE_CHECKING

import pytest

from video_client.health import UnexpectedStatus, fetch_health
from video_client.outcomes import Cut, Malformed, OverCap, PastDeadline, Unreachable
from video_client.wire import HEALTH_PATH, Health

from .support.caller_defect_support import (
    LEAK_MARK,
    REFUSED_BASE_URLS,
    REFUSED_BOUNDS,
)
from .support.kernel_support import (
    address_of,
    connect_stays_pending,
    connect_times_out,
    reads_time_out,
    resolves_to,
)
from .support.listener_support import response, stalls

if TYPE_CHECKING:
    import socket

    from video_client.health import HealthOutcome

    from .support.caller_defect_support import Bounds
    from .support.listener_support import Answer, RawListener

pytestmark = pytest.mark.integration

DEADLINE_SECONDS = 0.5
MARGIN_SECONDS = 3.0
DRIP_SECONDS = 0.05
# Passed by the time the connect arms its timeout: the resolver alone takes longer.
SPENT_DEADLINE_SECONDS = 1e-9
# An address reserved for documentation, which the fakes never connect to.
DOCUMENTATION_HOST = "192.0.2.1"
GENEROUS_DEADLINE_SECONDS = 30.0
CAP_BYTES = 64 * 1024

_PROVIDER = {
    "name": "a-provider-this-client-does-not-know",
    "ready": True,
    "plays": ["speak", "clear"],
    "video": {"width": 512, "height": 512, "frame_rate": 25},
}
_HEALTH = {
    "ready": True,
    "provider": _PROVIDER,
    "looks": {"mozart": {"ready": True}, "bach": {"ready": False}},
    "sessions": {"open": 0, "limit": 1},
    "card_memory_mb": 4096,
}


def _fetch(
    base_url: str,
    *,
    deadline_seconds: float = GENEROUS_DEADLINE_SECONDS,
    cap_bytes: int = CAP_BYTES,
) -> HealthOutcome:
    return fetch_health(
        base_url, deadline_seconds=deadline_seconds, cap_bytes=cap_bytes
    )


def _ok(document: object) -> bytes:
    return response("200 OK", json.dumps(document).encode())


def _drips_a_body(connection: socket.socket, stopped: threading.Event) -> None:
    """Declare a long body and send it a few bytes at a time past the deadline."""
    connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n")
    ends = time.monotonic() + DEADLINE_SECONDS + MARGIN_SECONDS
    while time.monotonic() < ends and not stopped.wait(DRIP_SECONDS):
        connection.sendall(b" " * 8)


def _assert_ended_at_the_deadline(began: float) -> None:
    elapsed = time.monotonic() - began
    assert DEADLINE_SECONDS <= elapsed < DEADLINE_SECONDS + MARGIN_SECONDS


@pytest.mark.parametrize(
    "deadline_seconds",
    [GENEROUS_DEADLINE_SECONDS, threading.TIMEOUT_MAX],
    ids=["a-generous-deadline", "the-interpreters-longest-deadline"],
)
def test_a_200_health_is_the_health(
    deadline_seconds: float, raw_listener: RawListener
) -> None:
    """WIRE-12."""
    with raw_listener(_ok(_HEALTH)) as (base_url, _):
        outcome = _fetch(base_url, deadline_seconds=deadline_seconds)

    assert outcome == Health.model_validate(_HEALTH)


def test_unknown_keys_of_a_200_are_ignored(raw_listener: RawListener) -> None:
    """WIRE-12."""
    extended = {
        **_HEALTH,
        "uptime": 7,
        "provider": {**_PROVIDER, "gpu": "none"},
    }

    with raw_listener(_ok(extended)) as (base_url, _):
        outcome = _fetch(base_url)

    assert outcome == Health.model_validate(_HEALTH)


def test_a_provider_that_is_not_ready_has_no_plays_and_no_video(
    raw_listener: RawListener,
) -> None:
    """WIRE-12."""
    provider = {"name": "p", "ready": False, "plays": (), "video": None}

    with raw_listener(_ok({**_HEALTH, "provider": provider})) as (base_url, _):
        outcome = _fetch(base_url)

    assert isinstance(outcome, Health)
    assert outcome.provider.video is None


@pytest.mark.parametrize(
    "body",
    [b"not json", b"[]", b'{"ready": true}', b""],
    ids=["text", "array", "missing-fields", "empty"],
)
def test_a_200_that_is_not_a_health_is_malformed(
    body: bytes, raw_listener: RawListener
) -> None:
    """WIRE-12."""
    with raw_listener(response("200 OK", body)) as (base_url, _):
        outcome = _fetch(base_url)

    assert outcome == Malformed()


@pytest.mark.parametrize("status", [503, 404])
def test_any_other_status_is_unexpected(status: int, raw_listener: RawListener) -> None:
    """WIRE-12."""
    with raw_listener(response(f"{status} Anything", b"{}")) as (base_url, _):
        outcome = _fetch(base_url)

    assert outcome == UnexpectedStatus(status)


def test_a_port_nothing_listens_on_is_unreachable(refused_url: str) -> None:
    """WIRE-12."""
    assert _fetch(refused_url) == Unreachable()


def test_a_body_that_ends_before_its_length_is_cut(raw_listener: RawListener) -> None:
    """WIRE-12."""
    raw = b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n{"

    with raw_listener(raw) as (base_url, _):
        outcome = _fetch(base_url)

    assert outcome == Cut()


def test_an_answer_that_is_not_http_is_malformed(raw_listener: RawListener) -> None:
    """WIRE-12."""
    with raw_listener(b"not an http answer\r\n\r\n") as (base_url, _):
        outcome = _fetch(base_url)

    assert outcome == Malformed()


@pytest.mark.parametrize(
    "answer",
    [stalls, _drips_a_body],
    ids=["a-server-that-stalls", "an-answer-that-never-stops-arriving"],
)
def test_an_answer_unfinished_at_the_deadline_is_past_the_deadline(
    answer: Answer, raw_listener: RawListener
) -> None:
    """WIRE-12 and WIRE-15."""
    with raw_listener(answer) as (base_url, _):
        began = time.monotonic()
        outcome = _fetch(base_url, deadline_seconds=DEADLINE_SECONDS)

    assert outcome == PastDeadline()
    _assert_ended_at_the_deadline(began)


def test_a_connect_pending_until_the_deadline_is_past_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WIRE-15."""
    silent = (DOCUMENTATION_HOST, 80)
    resolves_to(monkeypatch, silent)
    connect_stays_pending(monkeypatch, silent)
    began = time.monotonic()
    outcome = _fetch(f"http://{DOCUMENTATION_HOST}", deadline_seconds=DEADLINE_SECONDS)

    assert outcome == PastDeadline()
    _assert_ended_at_the_deadline(began)


def test_a_deadline_spent_before_the_connect_is_past_the_deadline(
    raw_listener: RawListener,
) -> None:
    """WIRE-15."""
    with raw_listener(_ok(_HEALTH)) as (base_url, _):
        outcome = _fetch(base_url, deadline_seconds=SPENT_DEADLINE_SECONDS)

    assert outcome == PastDeadline()


@pytest.mark.parametrize(
    ("timed_out_count", "expected"),
    [(2, Unreachable()), (1, Health.model_validate(_HEALTH))],
    ids=[
        "every-address-times-out-is-unreachable",
        "one-address-times-out-the-next-answers",
    ],
)
def test_a_connect_the_kernel_times_out_is_unreachable_after_every_address(
    timed_out_count: int,
    expected: HealthOutcome,
    raw_listener: RawListener,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WIRE-16."""
    with raw_listener(_ok(_HEALTH)) as (base_url, _):
        listener = address_of(base_url)
        silent = (DOCUMENTATION_HOST, listener[1])
        resolves_to(monkeypatch, silent, listener)
        connect_times_out(monkeypatch, *(silent, listener)[:timed_out_count])
        outcome = _fetch(base_url)

    assert outcome == expected


def test_a_read_the_kernel_times_out_once_connected_is_cut(
    raw_listener: RawListener, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WIRE-15 and WIRE-16."""
    with raw_listener(_ok(_HEALTH)) as (base_url, _):
        reads_time_out(monkeypatch, address_of(base_url))
        outcome = _fetch(base_url)

    assert outcome == Cut()


def test_a_body_above_the_cap_is_over_the_cap(raw_listener: RawListener) -> None:
    """WIRE-12."""
    with raw_listener(_ok(_HEALTH)) as (base_url, _):
        outcome = _fetch(base_url, cap_bytes=len(json.dumps(_HEALTH)) - 1)

    assert outcome == OverCap()


@pytest.mark.parametrize(
    "base_url",
    [
        "https://127.0.0.1:1",
        "http://:1",
        "http://127.0.0.1:1/health",
        "127.0.0.1:1",
        "http://127.0.0.1:no-number",
        "http://127.0.0.1:65536",
        "http://[no-address]:1",
        "http://a\u2100b",
        "http://a..b:1",
        "http://\u00e9" + "x" * 70 + ":1",
        "http://\udc80:1",
        *(pytest.param(url, id=name) for name, url in REFUSED_BASE_URLS.items()),
    ],
)
def test_an_origin_that_is_not_plain_http_without_a_path_raises_before_connecting(
    base_url: str,
) -> None:
    """WIRE-12."""
    with pytest.raises(ValueError, match=r"^base_url") as raised:
        _fetch(base_url)

    assert base_url not in str(raised.value)
    assert LEAK_MARK not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None


@pytest.mark.parametrize(
    "options",
    [
        {"deadline_seconds": 0},
        {"deadline_seconds": -1},
        {"cap_bytes": 0},
        {"cap_bytes": -1},
        *(pytest.param(options, id=name) for name, options in REFUSED_BOUNDS.items()),
    ],
)
def test_a_deadline_or_cap_out_of_bounds_raises(options: Bounds) -> None:
    """WIRE-12."""
    with pytest.raises(ValueError, match=r"^deadline_seconds\b.*\bcap_bytes\b"):
        _fetch("http://127.0.0.1:1", **options)


def test_the_request_is_a_get_of_the_health_path_without_a_token(
    raw_listener: RawListener,
) -> None:
    """WIRE-12."""
    with raw_listener(_ok(_HEALTH)) as (base_url, requests):
        _fetch(base_url)

    (request,) = requests
    lines = request.partition(b"\r\n\r\n")[0].decode().split("\r\n")
    assert lines[0] == f"GET {HEALTH_PATH} HTTP/1.1"
    assert not any(line.lower().startswith("authorization") for line in lines)
