"""Adding and ending a session's viewer: one blocking call each (WIRE-9), bounded.

`add_viewer` posts a browser's offer to the service, which makes a viewer, and
`end_viewer` deletes one. Each takes every input from its call site and returns one
closed union a caller matches:

- `Viewer` (adding): a 201 of media type `application/sdp` whose `Location` is the
  path of one viewer of this session. Any other 201 is `Malformed`.
- `Ended` (ending): a 200.
- `ViewerFailure` (either): `Refused`, `UnexpectedStatus`, `Malformed`, `Cut`,
  `PastDeadline`, `OverCap` or `Unreachable` (`video_client.outcomes`).

A defect of the caller raises `ValueError` before anything is connected, and its
text names the parameter, never its value: a base URL that
`video_client.origin.check_base_url` refuses, a deadline that is not above 0 and at
most `threading.TIMEOUT_MAX`, a cap that is not above 0, NaN included in both, an
id that `wire.is_path_id` refuses, a token that is empty or not visible ASCII
throughout and an offer that is not bytes. No repr shows a token, an offer or an
answer.

The calls block and hold no process-global state, so they run in a worker thread
(`asyncio.to_thread`); the thread ends by the deadline. They log nothing and take
no `traceparent`: logline carries the running trace onto the request. The name
lookup is bounded by the system resolver, not by the deadline.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

from pydantic import ValidationError

from video_client._transport import Answer, Request, checked_origin, exchange
from video_client.outcomes import (
    Cut,
    Malformed,
    OverCap,
    PastDeadline,
    Refused,
    UnexpectedStatus,
    Unreachable,
)
from video_client.wire import (
    REFUSAL_STATUS,
    SDP_CONTENT_TYPE,
    CallerTokens,
    Refusal,
    is_path_id,
    token_headers,
    viewer_path,
    viewers_path,
)

if TYPE_CHECKING:
    from video_client.origin import Origin

_VISIBLE_ASCII: Final = re.compile(r"[!-~]+")


@dataclass(frozen=True, slots=True)
class ViewerBounds:
    """The service and what bounds a call: where it listens, how long, how much."""

    base_url: str
    deadline_seconds: float
    cap_bytes: int


@dataclass(frozen=True, slots=True)
class ViewerOffer:
    """A browser's offer for a session; the offer is not shown in a repr."""

    session_id: str
    sdp: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class Viewer:
    """The viewer the service made and its SDP answer, which no repr shows."""

    viewer_id: str
    answer: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class Ended:
    """The service ended the viewer."""


type ViewerFailure = (
    Refused | UnexpectedStatus | Malformed | OverCap | PastDeadline | Cut | Unreachable
)
type AddViewerOutcome = Viewer | ViewerFailure
type EndViewerOutcome = Ended | ViewerFailure


def add_viewer(
    bounds: ViewerBounds, tokens: CallerTokens, offer: ViewerOffer
) -> AddViewerOutcome:
    """Post `offer` to the viewers of its session, within `bounds`.

    See the module for the outcomes and for what raises.
    """
    origin = _checked(bounds, tokens, session_id=offer.session_id)
    if type(offer.sdp) is not bytes:
        # `http.client` would encode a str, and its error would hold the whole offer.
        message = "sdp must be bytes"
        raise ValueError(message)
    headers = token_headers(tokens) | {"Content-Type": SDP_CONTENT_TYPE}
    request = Request("POST", viewers_path(offer.session_id), headers, offer.sdp)
    result = exchange(
        origin,
        request,
        deadline_seconds=bounds.deadline_seconds,
        cap_bytes=bounds.cap_bytes,
    )
    if not isinstance(result, Answer):
        return result
    if result.status != HTTPStatus.CREATED:
        return _not_done(result)
    location = result.location or ""
    viewer_id = location.rpartition("/")[2]
    if (
        result.media_type != SDP_CONTENT_TYPE
        or not is_path_id(viewer_id)
        or location != viewer_path(offer.session_id, viewer_id)
    ):
        return Malformed()
    return Viewer(viewer_id, result.body)


def end_viewer(
    bounds: ViewerBounds, tokens: CallerTokens, session_id: str, viewer_id: str
) -> EndViewerOutcome:
    """End the viewer `viewer_id` of the session `session_id`, within `bounds`.

    See the module for the outcomes and for what raises.
    """
    origin = _checked(bounds, tokens, session_id=session_id, viewer_id=viewer_id)
    path = viewer_path(session_id, viewer_id)
    result = exchange(
        origin,
        Request("DELETE", path, token_headers(tokens), body=None),
        deadline_seconds=bounds.deadline_seconds,
        cap_bytes=bounds.cap_bytes,
    )
    if not isinstance(result, Answer):
        return result
    if result.status != HTTPStatus.OK:
        return _not_done(result)
    return Ended()


def _checked(bounds: ViewerBounds, tokens: CallerTokens, **ids: str) -> Origin:
    """The origin to call; a defect of the caller raises `ValueError`.

    `http.client` would quote a token it refuses and would send some unsafe ones.
    """
    origin = checked_origin(bounds.base_url, bounds.deadline_seconds, bounds.cap_bytes)
    for parameter, value in ids.items():
        if not is_path_id(value):
            message = f"{parameter} must be of A-Z a-z 0-9 . _ ~ - and not . or .."
            raise ValueError(message)
    for parameter, token in (
        ("workload_token", tokens.workload_token),
        ("person_token", tokens.person_token),
    ):
        if _VISIBLE_ASCII.fullmatch(token) is None:
            message = f"{parameter} must be one or more visible ASCII characters"
            raise ValueError(message)
    return origin


def _not_done(answer: Answer) -> Refused | UnexpectedStatus:
    """What a status the call does not ask for says."""
    try:
        code = Refusal.model_validate_json(answer.body).error.code
    except ValidationError:
        return UnexpectedStatus(answer.status)
    if REFUSAL_STATUS[code] != answer.status:
        return UnexpectedStatus(answer.status)
    return Refused(code)
