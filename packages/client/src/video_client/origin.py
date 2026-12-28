"""The base URL of the client's calls: plain `http`, a host and a port, nothing else.

`check_base_url` lets an app judge its setting before the first call. The whole
text as given is judged before it is parsed, since the parser drops userinfo,
tabs, line breaks and leading spaces: `http://` in lower case, then no
whitespace, control character, `/`, `?`, `#`, `@` or backslash. The host must
encode as a name and the port, where one is given, must be readable.
"""

from __future__ import annotations

import re
from contextlib import suppress
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

# `\s` is every whitespace character; the two ranges are every control character.
# Some characters are both, so the two stand apart and no class names one twice.
_HOST_AND_PORT: Final = re.compile(r"(?:(?!\s)[^\x00-\x1f\x7f-\x9f/?#@\\])+")


@dataclass(frozen=True, slots=True)
class Origin:
    """Where the service listens."""

    host: str
    port: int


def origin_of(base_url: str) -> Origin:
    """The origin `base_url` names; any other text raises `ValueError`.

    The error quotes no part of the text, which may hold a credential.
    """
    scheme, _, authority = base_url.partition("://")
    if scheme == "http" and _HOST_AND_PORT.fullmatch(authority):
        # The parser's and the codec's errors hold the text, so ours is raised outside.
        with suppress(ValueError):
            address = urlsplit(base_url)
            port = address.port
            if host := address.hostname:
                # The resolver encodes the host so, and would raise from inside a call.
                host.encode("idna")
                return Origin(host, port or 80)
    message = "base_url must be http://host[:port] and nothing else"
    raise ValueError(message)


def check_base_url(base_url: str) -> None:
    """Raise the `ValueError` a call would raise for `base_url`; connect nothing."""
    origin_of(base_url)
