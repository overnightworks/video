"""The raw listener the client tests share: it answers what the service never sends."""

from __future__ import annotations

import re
import socket
import threading
from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator

    from .support.listener_support import Answer, RawListener


def _request_is_whole(received: bytes) -> bool:
    head, separator, body = received.partition(b"\r\n\r\n")
    length = re.search(rb"(?i)\r\ncontent-length: *([0-9]+)", head)
    return bool(separator) and len(body) >= (0 if length is None else int(length[1]))


def _read_request(connection: socket.socket) -> bytes:
    """The request's head and its whole body."""
    received = b""
    while not _request_is_whole(received) and (piece := connection.recv(4096)):
        received += piece
    return received


def _sends(raw: bytes) -> Answer:
    def answer(connection: socket.socket, stopped: threading.Event) -> None:
        del stopped
        connection.sendall(raw)

    return answer


@contextmanager
def _raw_listener(answer: Answer | bytes) -> Generator[tuple[str, list[bytes]]]:
    """Answer one connection with `answer`, or send the bytes as given.

    Yield the base URL and the requests.
    """
    answers = _sends(answer) if isinstance(answer, bytes) else answer
    requests: list[bytes] = []
    stopped = threading.Event()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()

    def serve() -> None:
        try:
            connection, _ = listener.accept()
            with connection:
                requests.append(_read_request(connection))
                answers(connection, stopped)
        except OSError:
            return

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}", requests
    finally:
        stopped.set()
        listener.shutdown(socket.SHUT_RDWR)
        listener.close()
        thread.join()


@pytest.fixture
def raw_listener() -> RawListener:
    return _raw_listener


@pytest.fixture
def refused_url() -> Iterator[str]:
    """A base URL whose port is bound and not listening, so a connect is refused."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as bound:
        bound.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{bound.getsockname()[1]}"
