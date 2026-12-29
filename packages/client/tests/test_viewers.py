"""Adding and ending a viewer against a raw listener: each outcome and each defect."""

from __future__ import annotations

import threading
from dataclasses import replace
from typing import TYPE_CHECKING, cast

import pytest

from video_client.outcomes import (
    Cut,
    Malformed,
    OverCap,
    PastDeadline,
    Refused,
    UnexpectedStatus,
    Unreachable,
)
from video_client.viewers import (
    Ended,
    Viewer,
    ViewerBounds,
    ViewerOffer,
    add_viewer,
    end_viewer,
)
from video_client.wire import (
    REFUSAL_STATUS,
    CallerTokens,
    RefusalCode,
    refusal,
    viewer_path,
    viewers_path,
)

from .support.caller_defect_support import (
    LEAK_MARK,
    REFUSED_BASE_URLS,
    REFUSED_BOUNDS,
)
from .support.listener_support import response, stalls

if TYPE_CHECKING:
    from collections.abc import Callable

    from video_client.viewers import AddViewerOutcome, EndViewerOutcome

    from .support.caller_defect_support import Bounds
    from .support.listener_support import Answer, RawListener

pytestmark = pytest.mark.integration

DEADLINE_SECONDS = 0.5
GENEROUS_DEADLINE_SECONDS = 30.0
CAP_BYTES = 64 * 1024
# Every token, offer and answer holds LEAK_MARK, so that any part that leaks is found.
TOKENS = CallerTokens(
    workload_token=f"workload.{LEAK_MARK}", person_token=f"person.{LEAK_MARK}"
)
OFFER = f"v=0\r\no={LEAK_MARK}\r\n".encode()
ANSWER = f"v=0\r\na={LEAK_MARK}\r\n".encode()
SESSION_ID = "session-1"
VIEWER_ID = "A-z0.9_~"
SDP = "Content-Type: application/sdp"


def _bounds(
    base_url: str,
    *,
    deadline_seconds: float = GENEROUS_DEADLINE_SECONDS,
    cap_bytes: int = CAP_BYTES,
) -> ViewerBounds:
    return ViewerBounds(base_url, deadline_seconds, cap_bytes)


def _add(
    bounds: ViewerBounds,
    *,
    tokens: CallerTokens = TOKENS,
    session_id: str = SESSION_ID,
    sdp: bytes = OFFER,
) -> AddViewerOutcome:
    return add_viewer(bounds, tokens, ViewerOffer(session_id, sdp))


def _end(
    bounds: ViewerBounds,
    *,
    tokens: CallerTokens = TOKENS,
    session_id: str = SESSION_ID,
    viewer_id: str = VIEWER_ID,
) -> EndViewerOutcome:
    return end_viewer(bounds, tokens, session_id, viewer_id)


both_calls = pytest.mark.parametrize("call", [_add, _end], ids=["add", "end"])


def _created(*headers: str) -> bytes:
    return response("201 Created", ANSWER, *headers)


def _location(path: str) -> str:
    return f"Location: {path}"


def _status_line(status: int) -> str:
    return f"{status} Anything"


def _headers_of(request: bytes) -> tuple[str, dict[str, str]]:
    start, *lines = request.partition(b"\r\n\r\n")[0].decode().split("\r\n")
    return start, {
        name.lower(): value
        for name, _, value in (line.partition(": ") for line in lines)
    }


def test_adding_posts_the_offer_unchanged_with_its_type_and_both_tokens(
    raw_listener: RawListener,
) -> None:
    """WIRE-9."""
    with raw_listener(_created()) as (base_url, requests):
        _add(_bounds(base_url))

    (request,) = requests
    start, headers = _headers_of(request)
    assert start == f"POST {viewers_path(SESSION_ID)} HTTP/1.1"
    assert request.partition(b"\r\n\r\n")[2] == OFFER
    assert headers["content-type"] == "application/sdp"
    assert headers["video-workload-token"] == TOKENS.workload_token
    assert headers["authorization"] == f"Bearer {TOKENS.person_token}"


def test_ending_deletes_the_viewers_path_with_both_tokens(
    raw_listener: RawListener,
) -> None:
    """WIRE-9 and WIRE-18."""
    with raw_listener(response("200 OK", b"")) as (base_url, requests):
        outcome = _end(_bounds(base_url))

    (request,) = requests
    start, headers = _headers_of(request)
    assert outcome == Ended()
    assert start == f"DELETE {viewer_path(SESSION_ID, VIEWER_ID)} HTTP/1.1"
    assert headers["video-workload-token"] == TOKENS.workload_token
    assert headers["authorization"] == f"Bearer {TOKENS.person_token}"


@pytest.mark.parametrize(
    "media_type",
    [SDP, "Content-Type: Application/SDP; charset=utf-8"],
    ids=["plain", "in-capitals-with-a-parameter"],
)
def test_a_201_with_the_answer_and_the_viewers_path_is_the_viewer(
    media_type: str, raw_listener: RawListener
) -> None:
    """WIRE-17."""
    location = _location(viewer_path(SESSION_ID, VIEWER_ID))

    with raw_listener(_created(media_type, location)) as (base_url, _):
        outcome = _add(_bounds(base_url))

    assert outcome == Viewer(VIEWER_ID, ANSWER)


@pytest.mark.parametrize(
    "headers",
    [
        (SDP,),
        (SDP, _location(viewer_path("another-session", VIEWER_ID))),
        (SDP, _location(viewer_path(SESSION_ID, ".."))),
        (SDP, _location(viewer_path(SESSION_ID, "a?b"))),
        (SDP, _location(viewer_path(SESSION_ID, ""))),
        (SDP, _location(VIEWER_ID)),
        (SDP, _location(f"http://elsewhere{viewer_path(SESSION_ID, VIEWER_ID)}")),
        (SDP, *[_location(viewer_path(SESSION_ID, VIEWER_ID))] * 2),
        ("Content-Type: text/plain", _location(viewer_path(SESSION_ID, VIEWER_ID))),
        (_location(viewer_path(SESSION_ID, VIEWER_ID)),),
    ],
    ids=[
        "without-location",
        "another-sessions-path",
        "the-id-is-two-dots",
        "an-unsafe-id",
        "an-empty-id",
        "the-bare-id",
        "an-absolute-url",
        "two-locations",
        "another-media-type",
        "no-media-type",
    ],
)
def test_any_other_201_is_malformed(
    headers: tuple[str, ...], raw_listener: RawListener
) -> None:
    """WIRE-17."""
    with raw_listener(_created(*headers)) as (base_url, _):
        outcome = _add(_bounds(base_url))

    assert outcome == Malformed()


@both_calls
@pytest.mark.parametrize("code", list(RefusalCode))
def test_a_refusal_with_its_codes_own_status_is_refused(
    code: RefusalCode,
    call: Callable[[ViewerBounds], object],
    raw_listener: RawListener,
) -> None:
    """WIRE-18."""
    body = refusal(code).model_dump_json().encode()
    raw = response(_status_line(REFUSAL_STATUS[code]), body)

    with raw_listener(raw) as (base_url, _):
        outcome = call(_bounds(base_url))

    assert outcome == Refused(code)


_NOT_FOUND = refusal(RefusalCode.NOT_FOUND).model_dump_json().encode()


@both_calls
@pytest.mark.parametrize(
    ("status", "body"),
    [
        (500, b""),
        (404, b"<html>not here</html>"),
        (404, b'{"error": "not found"}'),
        (404, _NOT_FOUND.replace(b"not_found", b"gone")),
        (400, _NOT_FOUND),
        (302, b""),
    ],
    ids=[
        "no-body",
        "a-foreign-body",
        "a-foreign-document",
        "an-unknown-code",
        "a-code-of-another-status",
        "a-redirect",
    ],
)
def test_any_other_status_is_unexpected(
    status: int,
    body: bytes,
    call: Callable[[ViewerBounds], object],
    raw_listener: RawListener,
) -> None:
    """WIRE-18."""
    with raw_listener(response(_status_line(status), body)) as (base_url, _):
        outcome = call(_bounds(base_url))

    assert outcome == UnexpectedStatus(status)


@pytest.mark.parametrize(
    ("call", "status"), [(_add, 200), (_end, 201)], ids=["add", "end"]
)
def test_the_other_calls_success_is_unexpected(
    call: Callable[[ViewerBounds], object], status: int, raw_listener: RawListener
) -> None:
    """WIRE-18."""
    with raw_listener(response(_status_line(status), ANSWER, SDP)) as (base_url, _):
        outcome = call(_bounds(base_url))

    assert outcome == UnexpectedStatus(status)


@both_calls
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (b"not an http answer\r\n\r\n", Malformed()),
        (b"HTTP/1.1 201 Created\r\nContent-Length: 500\r\n\r\n{", Cut()),
        (b"", Cut()),
        (response("201 Created", bytes(CAP_BYTES + 1)), OverCap()),
        (stalls, PastDeadline()),
    ],
    ids=["not-http", "short-body", "closed", "over-the-cap", "stalled"],
)
def test_an_answer_that_is_not_whole_ends_in_its_outcome(
    answer: Answer | bytes,
    expected: object,
    call: Callable[..., object],
    raw_listener: RawListener,
) -> None:
    """WIRE-15 and WIRE-16."""
    with raw_listener(answer) as (base_url, _):
        outcome = call(_bounds(base_url, deadline_seconds=DEADLINE_SECONDS))

    assert outcome == expected


@both_calls
def test_a_port_nothing_listens_on_is_unreachable(
    call: Callable[[ViewerBounds], object], refused_url: str
) -> None:
    """WIRE-16."""
    assert call(_bounds(refused_url)) == Unreachable()


@pytest.mark.parametrize(
    ("call", "answer", "expected"),
    [
        (
            _add,
            _created(SDP, _location(viewer_path(SESSION_ID, VIEWER_ID))),
            Viewer(VIEWER_ID, ANSWER),
        ),
        (_end, response("200 OK", b""), Ended()),
    ],
    ids=["add", "end"],
)
def test_the_interpreters_longest_deadline_is_answered(
    call: Callable[[ViewerBounds], object],
    answer: bytes,
    expected: object,
    raw_listener: RawListener,
) -> None:
    with raw_listener(answer) as (base_url, _):
        outcome = call(_bounds(base_url, deadline_seconds=threading.TIMEOUT_MAX))

    assert outcome == expected


def _assert_refused_unconnected(parameter: str, attempt: Callable[[], object]) -> None:
    """`attempt` raises for `parameter` and carries no secret anywhere."""
    with pytest.raises(ValueError, match=rf"^{parameter}\b") as raised:
        attempt()

    error = raised.value
    assert error.__cause__ is None
    assert error.__context__ is None
    assert LEAK_MARK not in f"{error!s} {error!r} {error.args} {vars(error)}"


@both_calls
@pytest.mark.parametrize("name", ["workload_token", "person_token"])
@pytest.mark.parametrize(
    "token",
    [
        "",
        f"{LEAK_MARK}\r\nInjected: yes",
        f"{LEAK_MARK}\r\n injected",
        f"{LEAK_MARK}\0",
        f"{LEAK_MARK}\u0151",
        f"{LEAK_MARK}\u00e9",
        f"{LEAK_MARK} {LEAK_MARK}",
        f"{LEAK_MARK}\x7f",
        f"{LEAK_MARK}\n",
    ],
    ids=[
        "empty",
        "cr-lf",
        "cr-lf-space",
        "nul",
        "non-latin",
        "latin-1",
        "space",
        "delete",
        "trailing-newline",
    ],
)
def test_a_token_outside_visible_ascii_raises_without_its_value(
    token: str,
    name: str,
    call: Callable[..., object],
    refused_url: str,
) -> None:
    tokens = replace(TOKENS, **{name: token})

    _assert_refused_unconnected(name, lambda: call(_bounds(refused_url), tokens=tokens))


_BAD_IDS = {
    "empty": "",
    "dot": ".",
    "two-dots": "..",
    "slash": f"{LEAK_MARK}/b",
    "query": f"{LEAK_MARK}?b",
    "cr-lf": f"{LEAK_MARK}\r\nb",
    "space": f"{LEAK_MARK} b",
    "percent": f"{LEAK_MARK}%2F",
    "non-ascii": f"{LEAK_MARK}\u00e9",
    "trailing-newline": f"{LEAK_MARK}\n",
}


@pytest.mark.parametrize(
    ("call", "parameter"),
    [(_add, "session_id"), (_end, "session_id"), (_end, "viewer_id")],
    ids=["add-session", "end-session", "end-viewer"],
)
@pytest.mark.parametrize("value", _BAD_IDS.values(), ids=_BAD_IDS.keys())
def test_an_id_that_cannot_be_one_raises_without_its_value(
    value: str,
    call: Callable[..., object],
    parameter: str,
    refused_url: str,
) -> None:
    _assert_refused_unconnected(
        parameter, lambda: call(_bounds(refused_url), **{parameter: value})
    )


@pytest.mark.parametrize(
    "sdp",
    [f"{LEAK_MARK}\u0151", OFFER.decode()],
    ids=["non-latin", "ascii"],
)
def test_an_offer_that_is_no_bytes_raises_without_its_value(
    sdp: str, refused_url: str
) -> None:
    # A caller that checks no types can hand text.
    offered = cast("bytes", sdp)

    _assert_refused_unconnected("sdp", lambda: _add(_bounds(refused_url), sdp=offered))


@both_calls
@pytest.mark.parametrize(
    ("parameter", "base_url", "bounds"),
    [
        ("base_url", f"http://127.0.0.1:{LEAK_MARK}", {}),
        ("base_url", f"http://127.0.0.1:1/{LEAK_MARK}", {}),
        ("base_url", f"http://{LEAK_MARK}..b:1", {}),
        ("base_url", f"http://\u00e9{LEAK_MARK * 8}:1", {}),
        ("deadline_seconds", "http://127.0.0.1:1", {"deadline_seconds": 0}),
        ("deadline_seconds", "http://127.0.0.1:1", {"cap_bytes": 0}),
        ("deadline_seconds", "http://127.0.0.1:1", {"deadline_seconds": -1}),
        ("deadline_seconds", "http://127.0.0.1:1", {"cap_bytes": -1}),
        *(
            ("deadline_seconds", "http://127.0.0.1:1", bounds)
            for bounds in REFUSED_BOUNDS.values()
        ),
        *(("base_url", url, {}) for url in REFUSED_BASE_URLS.values()),
    ],
    ids=[
        "a-port-that-is-no-number",
        "a-path",
        "a-host-with-an-empty-label",
        "a-host-label-over-63-characters",
        "no-deadline",
        "no-cap",
        "a-negative-deadline",
        "a-negative-cap",
        *REFUSED_BOUNDS,
        *(f"refused-{name}" for name in REFUSED_BASE_URLS),
    ],
)
def test_wrong_bounds_raise_without_their_value(
    parameter: str,
    base_url: str,
    bounds: Bounds,
    call: Callable[..., object],
) -> None:
    _assert_refused_unconnected(parameter, lambda: call(_bounds(base_url, **bounds)))


@pytest.mark.parametrize(
    "value",
    [TOKENS, ViewerOffer(SESSION_ID, OFFER), Viewer(VIEWER_ID, ANSWER)],
    ids=["tokens", "offer", "viewer"],
)
def test_no_repr_shows_a_token_the_offer_or_the_answer(value: object) -> None:
    assert LEAK_MARK not in repr(value)
