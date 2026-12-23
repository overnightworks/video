"""The outcomes the client's bounded calls can end in besides what each asks for.

A caller matches one closed union:

- `Refused`: the service refused the request with a `wire.Refusal` whose code has
  the answer's status.
- `UnexpectedStatus`: any other status the call does not ask for.
- `Cut`: the connection was up and the answer ended, closed or was reset
  before it was whole.
- `PastDeadline`: the caller's own total deadline passed, at connect, send or any read.
- `OverCap`: the body would pass the byte cap; reading stops there.
- `Malformed`: the answer breaks the wire.
- `Unreachable`: the name did not resolve or no address accepted the connection,
  a connect timeout the network reports included.

The caller's own deadline is `PastDeadline` before anything else; a timeout the
network reports is `Unreachable` before the connection is up and `Cut` once it is
up; then a closed or reset connection is `Cut`; only then a parse failure is
`Malformed`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from video_client.wire import RefusalCode


@dataclass(frozen=True, slots=True)
class Refused:
    """The service refused the request with `code`."""

    code: RefusalCode


@dataclass(frozen=True, slots=True)
class UnexpectedStatus:
    """The service answered a status the call does not ask for."""

    status: int


@dataclass(frozen=True, slots=True)
class Cut:
    """The answer ended, closed or was reset before it was whole."""


@dataclass(frozen=True, slots=True)
class PastDeadline:
    """The caller's own total deadline passed."""


@dataclass(frozen=True, slots=True)
class OverCap:
    """The body would pass the byte cap."""


@dataclass(frozen=True, slots=True)
class Malformed:
    """The answer breaks the wire."""


@dataclass(frozen=True, slots=True)
class Unreachable:
    """The connection never came up: the name did not resolve or no address took it."""
