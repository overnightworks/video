"""The raw listener's types and the answers the client tests give with it."""

from __future__ import annotations

import socket
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager

type Answer = Callable[[socket.socket, threading.Event], None]
type RawListener = Callable[
    [Answer | bytes], AbstractContextManager[tuple[str, list[bytes]]]
]


def response(status: str, body: bytes, *headers: str) -> bytes:
    """A whole HTTP answer of `status` with `headers` and `body`."""
    head = [f"HTTP/1.1 {status}", *headers, f"Content-Length: {len(body)}", "", ""]
    return "\r\n".join(head).encode() + body


def stalls(connection: socket.socket, stopped: threading.Event) -> None:
    """Send nothing until the listener is stopped."""
    del connection
    stopped.wait()
