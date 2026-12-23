"""The wire between an app and the video service.

This module is the one owner of the paths (a session's viewers included), the caller
tokens and headers, the `GET /health` answer and the closed list of refusals with
their statuses, messages and OpenAI-form body. `video_client.session_wire` owns the
session's events.
The service, its providers and its callers import these types and copy none of them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from http import HTTPStatus
from typing import Annotated, Final

from pydantic import BaseModel, Field, StrictBool, StrictInt, StringConstraints

HEALTH_PATH: Final = "/health"
API_VERSION: Final = 1
VERSION_PREFIX: Final = f"/v{API_VERSION}"
SESSIONS_PATH: Final = f"{VERSION_PREFIX}/sessions"
SESSION_ID_PARAM: Final = "session_id"
VIEWER_ID_PARAM: Final = "viewer_id"
VIEWERS_ROUTE: Final = f"{SESSIONS_PATH}/{{{SESSION_ID_PARAM}}}/viewers"
VIEWER_ROUTE: Final = f"{VIEWERS_ROUTE}/{{{VIEWER_ID_PARAM}}}"
SDP_CONTENT_TYPE: Final = "application/sdp"
MAX_OFFER_BYTES: Final = 16 * 1024
LOCATION_HEADER: Final = "Location"
LOOK_PARAM: Final = "look"
RETRY_AFTER_HEADER: Final = "Retry-After"
BUSY_RETRY_AFTER_SECONDS: Final = 5
DRAIN_CLOSE_CODE: Final = 1012  # the stopping service's close, with no `error` sent
AUTHENTICATE_HEADER: Final = "WWW-Authenticate"
AUTHORIZATION_HEADER: Final = "Authorization"
BEARER_SCHEME: Final = "Bearer"
WORKLOAD_TOKEN_HEADER: Final = "Video-Workload-Token"  # noqa: S105 - a header name

LOOK_NAME_PATTERN: Final = r"^[A-Za-z0-9._-]{1,64}$"
LookName = Annotated[str, StringConstraints(pattern=LOOK_NAME_PATTERN)]


_PATH_ID: Final = re.compile(r"[A-Za-z0-9._~-]+")


def is_path_id(value: str) -> bool:
    """Whether `value` can be the id of a session or a viewer in a path.

    One or more of `A-Z a-z 0-9 . _ ~ -`, and neither `.` nor `..`, which name no
    resource.
    """
    return value not in {".", ".."} and _PATH_ID.fullmatch(value) is not None


def viewers_path(session_id: str) -> str:
    """The path a viewer's offer is posted to."""
    return VIEWERS_ROUTE.format(**{SESSION_ID_PARAM: session_id})


def viewer_path(session_id: str, viewer_id: str) -> str:
    """The path of a viewer, which `DELETE` ends."""
    return VIEWER_ROUTE.format(
        **{SESSION_ID_PARAM: session_id, VIEWER_ID_PARAM: viewer_id}
    )


@dataclass(frozen=True, slots=True)
class CallerTokens:
    """The app's workload token and the person's; neither is shown in a repr."""

    workload_token: str = field(repr=False)
    person_token: str = field(repr=False)


def caller_headers(*, workload_token: str, person_token: str) -> dict[str, str]:
    """The headers of a caller's request: the app's workload token and the person's."""
    return {
        WORKLOAD_TOKEN_HEADER: workload_token,
        AUTHORIZATION_HEADER: f"{BEARER_SCHEME} {person_token}",
    }


def token_headers(tokens: CallerTokens) -> dict[str, str]:
    """The `caller_headers` of `tokens`."""
    return caller_headers(
        workload_token=tokens.workload_token, person_token=tokens.person_token
    )


class Verb(StrEnum):
    """What a provider can play on a session."""

    SPEAK = "speak"
    CLEAR = "clear"


class VideoFormat(BaseModel):
    """The picture a provider draws."""

    width: StrictInt = Field(gt=0)
    height: StrictInt = Field(gt=0)
    frame_rate: StrictInt = Field(gt=0)


class ProviderHealth(BaseModel):
    """The provider this instance runs: what it plays and draws, once it is ready."""

    name: str
    ready: StrictBool
    plays: list[Verb]
    video: VideoFormat | None


class LookHealth(BaseModel):
    """One look; `ready` is true exactly when a session for it would open now."""

    ready: StrictBool


class SessionsHealth(BaseModel):
    """The open sessions and the most the service admits."""

    open: StrictInt = Field(ge=0)
    limit: StrictInt = Field(ge=1)


class Health(BaseModel):
    """The `GET /health` answer; a reader ignores the keys it does not know."""

    ready: StrictBool
    provider: ProviderHealth
    looks: dict[LookName, LookHealth]
    sessions: SessionsHealth
    card_memory_mb: StrictInt = Field(ge=0)


class RefusalCode(StrEnum):
    """Every refusal an HTTP request can get; an app reads `code`."""

    UNSUPPORTED_VERSION = "unsupported_version"
    NOT_FOUND = "not_found"
    UNAUTHORIZED = "unauthorized"
    FORBIDDEN = "forbidden"
    INVALID_REQUEST = "invalid_request"
    TOO_LARGE = "too_large"
    BUSY = "busy"
    UNAVAILABLE = "unavailable"


REFUSAL_STATUS: Final = {
    RefusalCode.UNSUPPORTED_VERSION: HTTPStatus.BAD_REQUEST,
    RefusalCode.NOT_FOUND: HTTPStatus.NOT_FOUND,
    RefusalCode.UNAUTHORIZED: HTTPStatus.UNAUTHORIZED,
    RefusalCode.FORBIDDEN: HTTPStatus.FORBIDDEN,
    RefusalCode.INVALID_REQUEST: HTTPStatus.UNPROCESSABLE_ENTITY,
    RefusalCode.TOO_LARGE: HTTPStatus.CONTENT_TOO_LARGE,
    RefusalCode.BUSY: HTTPStatus.TOO_MANY_REQUESTS,
    RefusalCode.UNAVAILABLE: HTTPStatus.SERVICE_UNAVAILABLE,
}

_REFUSAL_MESSAGE: Final = {
    RefusalCode.UNSUPPORTED_VERSION: "This API version is not supported.",
    RefusalCode.NOT_FOUND: "No such path.",
    RefusalCode.UNAUTHORIZED: "The tokens are missing or not valid.",
    RefusalCode.FORBIDDEN: "The tokens do not permit this request.",
    RefusalCode.INVALID_REQUEST: "The request is not valid.",
    RefusalCode.TOO_LARGE: "The request is too large.",
    RefusalCode.BUSY: "The service is busy.",
    RefusalCode.UNAVAILABLE: "The service cannot serve this now.",
}


class RefusalDetail(BaseModel):
    """The `error` object of OpenAI's error form."""

    message: str
    type: str
    param: str | None
    code: RefusalCode


class Refusal(BaseModel):
    """The body of every refusal: OpenAI's error form."""

    error: RefusalDetail


def refusal(code: RefusalCode, param: str | None = None) -> Refusal:
    """The refusal for `code`, naming the request field at fault, if any."""
    kind = (
        "server_error"
        if REFUSAL_STATUS[code] >= HTTPStatus.INTERNAL_SERVER_ERROR
        else "invalid_request_error"
    )
    return Refusal(
        error=RefusalDetail(
            message=_REFUSAL_MESSAGE[code], type=kind, param=param, code=code
        )
    )
