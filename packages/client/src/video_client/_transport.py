"""The bounded transport of the client's calls: one origin, deadline and body cap.

Every connect, send and read is bounded by one deadline. At connect the caller's own
deadline is `PastDeadline` and any `OSError`, a timeout the network reports included,
is `Unreachable`; once connected the caller's own deadline is `PastDeadline`, then
`OSError`, a timeout the network reports included, and `IncompleteRead` are `Cut`,
then `HTTPException` is `Malformed`.
"""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException, IncompleteRead
from typing import TYPE_CHECKING, Final

from video_client.origin import Origin, origin_of
from video_client.outcomes import Cut, Malformed, OverCap, PastDeadline, Unreachable
from video_client.wire import LOCATION_HEADER

if TYPE_CHECKING:
    from collections.abc import Mapping

    from _typeshed import ReadableBuffer, WriteableBuffer

_READ_BYTES: Final = 64 * 1024


@dataclass(frozen=True, slots=True)
class Request:
    """What is asked of the origin; the headers and the body are not shown."""

    method: str
    path: str
    headers: Mapping[str, str] = field(repr=False)
    body: bytes | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class Answer:
    """A whole response: status, what its headers say of it and body within the cap."""

    status: int
    media_type: str
    location: str | None
    body: bytes = field(repr=False)


type Result = Answer | Cut | PastDeadline | OverCap | Malformed | Unreachable


def checked_origin(base_url: str, deadline_seconds: float, cap_bytes: int) -> Origin:
    """The origin of `base_url`; a defect of the caller raises `ValueError`."""
    origin = origin_of(base_url)
    # NaN fails each comparison, and no socket timeout holds more than TIMEOUT_MAX.
    if not (0 < deadline_seconds <= threading.TIMEOUT_MAX and cap_bytes > 0):
        message = (
            "deadline_seconds must be above 0 and at most threading.TIMEOUT_MAX,"
            " and cap_bytes above 0"
        )
        raise ValueError(message)
    return origin


class _DeadlineSocket(socket.socket):
    """A socket whose connect, sends and reads are each bounded by one deadline."""

    def __init__(
        self,
        family: int,
        kind: int,
        protocol: int,
        deadline: float,
    ) -> None:
        super().__init__(family, kind, protocol)
        self._deadline = deadline

    def arm(self) -> None:
        remaining = self._deadline - time.monotonic()
        # settimeout(0) would make the socket non-blocking and a negative value raises.
        if remaining <= 0:
            message = "the deadline passed"
            raise TimeoutError(message)
        self.settimeout(remaining)

    def sendall(self, data: ReadableBuffer, flags: int = 0, /) -> None:
        self.arm()
        super().sendall(data, flags)

    def recv_into(
        self, buffer: WriteableBuffer, nbytes: int = 0, flags: int = 0
    ) -> int:
        self.arm()
        return super().recv_into(buffer, nbytes, flags)


def _is_own_deadline(error: OSError) -> bool:
    """Whether `error` is our deadline's timeout; the kernel's carries ETIMEDOUT."""
    return isinstance(error, TimeoutError) and error.errno is None


def _connect(origin: Origin, deadline: float) -> socket.socket:
    failure = OSError("the name resolved to no address")
    for family, kind, protocol, _, address in socket.getaddrinfo(
        origin.host, origin.port, type=socket.SOCK_STREAM
    ):
        candidate = _DeadlineSocket(family, kind, protocol, deadline)
        try:
            candidate.arm()
            candidate.connect(address)
        except OSError as error:
            candidate.close()
            if _is_own_deadline(error):
                raise
            failure = error
        else:
            return candidate
    raise failure


def _read_within(
    connection: HTTPConnection, request: Request, cap_bytes: int
) -> Result:
    connection.request(
        request.method, request.path, body=request.body, headers=request.headers
    )
    response = connection.getresponse()
    body = bytearray()
    while piece := response.read1(_READ_BYTES):
        body += piece
        if len(body) > cap_bytes:
            return OverCap()
    if response.length:
        raise IncompleteRead(bytes(body), response.length)
    return Answer(
        response.status,
        response.headers.get_content_type(),
        response.getheader(LOCATION_HEADER),
        bytes(body),
    )


def exchange(
    origin: Origin,
    request: Request,
    *,
    deadline_seconds: float,
    cap_bytes: int,
) -> Result:
    """`request` on one connection to `origin`, or the outcome that stopped it."""
    try:
        connected = _connect(origin, time.monotonic() + deadline_seconds)
    except OSError as error:
        return PastDeadline() if _is_own_deadline(error) else Unreachable()
    connection = HTTPConnection(origin.host, origin.port)
    connection.sock = connected
    try:
        return _read_within(connection, request, cap_bytes)
    except OSError as error:
        return PastDeadline() if _is_own_deadline(error) else Cut()
    except IncompleteRead:
        return Cut()
    except HTTPException:
        return Malformed()
    finally:
        connection.close()
