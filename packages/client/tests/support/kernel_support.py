"""A kernel whose connects and reads do not succeed, faked at the OS boundary.

The kernel's connect timeout and the timeout of an open connection are
`OSError(ETIMEDOUT)`; a connect still pending at the socket's own bound is a
`TimeoutError` without an errno. Each fake acts only for the addresses it is given
and passes every other socket on to the real call, so the fake service's own sockets
keep working.
"""

from __future__ import annotations

import errno
import os
import socket
import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    import pytest

type Address = tuple[str, int]


def address_of(base_url: str) -> Address:
    """The host and port a base URL names."""
    named = urlsplit(base_url)
    assert named.hostname is not None
    assert named.port is not None
    return named.hostname, named.port


def _network_timeout() -> OSError:
    return OSError(errno.ETIMEDOUT, os.strerror(errno.ETIMEDOUT))


def _is_client_of(address: Address, connection: socket.socket) -> bool:
    try:
        return connection.getpeername() == address
    except OSError:
        return False


def resolves_to(monkeypatch: pytest.MonkeyPatch, *addresses: Address) -> None:
    """Make the name resolver answer `addresses`, in that order, for any name."""
    entries = [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)
        for address in addresses
    ]

    def resolve(
        *_: str | int | None, **__: str | int | None
    ) -> list[tuple[socket.AddressFamily, socket.SocketKind, int, str, Address]]:
        return entries

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


def connect_times_out(monkeypatch: pytest.MonkeyPatch, *addresses: Address) -> None:
    """Make a blocking `connect` to any of `addresses` time out in the kernel."""
    connect = socket.socket.connect

    def connect_or_time_out(connection: socket.socket, target: Address) -> None:
        if target in addresses:
            raise _network_timeout()
        connect(connection, target)

    monkeypatch.setattr(socket.socket, "connect", connect_or_time_out)


def connect_stays_pending(monkeypatch: pytest.MonkeyPatch, *addresses: Address) -> None:
    """Make a `connect` to any of `addresses` wait out the socket's own bound."""
    connect = socket.socket.connect

    def connect_or_stay_pending(connection: socket.socket, target: Address) -> None:
        if target not in addresses:
            connect(connection, target)
            return
        bound = connection.gettimeout()
        assert bound is not None, "an unbounded connect would stay pending for ever"
        time.sleep(bound)
        message = "timed out"
        raise TimeoutError(message)

    monkeypatch.setattr(socket.socket, "connect", connect_or_stay_pending)


def reads_time_out(monkeypatch: pytest.MonkeyPatch, address: Address) -> None:
    """Make every `recv_into` of the client of `address` time out in the kernel."""
    recv_into = socket.socket.recv_into

    def read_or_time_out(
        connection: socket.socket, buffer: bytearray, *rest: int
    ) -> int:
        if _is_client_of(address, connection):
            raise _network_timeout()
        return recv_into(connection, buffer, *rest)

    monkeypatch.setattr(socket.socket, "recv_into", read_or_time_out)
