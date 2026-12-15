"""The TURN relay of the live page: a `coturn` process with a credential of its own.

The relay speaks TCP on the loopback only and refuses a client without the user and
password it makes at random for the run. They are the one server of the ICE
configuration it yields, on the policy `relay`, and no log or command line of the
relay holds them.

The relay's port is chosen by the command that starts the group, which forwards it, and
reaches the group's process in a file beside the fragment, not as a command option.
"""

from __future__ import annotations

import os
import secrets
import socket
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Final

from card_drive import HOST, POLL_SECONDS, DriveError, started_below_this_process
from video_client.session_wire import IceConfiguration, IceServer

if TYPE_CHECKING:
    from collections.abc import Iterator

RELAY_PROGRAM: Final = "turnserver"
RELAY_READY_SECONDS: Final = 10.0
# The realm and the flags that keep the relay on the loopback: TURN over TCP, no UDP, no
# TLS, no console, and peers only on 127.0.0.1, where the service's own end lies.
_RELAY_REALM: Final = "video-relay"
_RELAY_FLAGS: Final = (
    *("--listening-ip", HOST, "--relay-ip", HOST),
    *("--no-udp", "--no-tls", "--no-dtls", "--no-cli", "--no-tcp-relay"),
    *("--allow-loopback-peers", "--allowed-peer-ip", HOST),
    *("--denied-peer-ip", "0.0.0.0-255.255.255.255"),
    *("--lt-cred-mech", "--realm", _RELAY_REALM, "--pidfile", ""),
    *("--log-file", "stdout"),
)


def relay_port_file(fragment: Path) -> Path:
    """Where the group's starter leaves the relay's port for its process."""
    return fragment.with_suffix(".relay")


def _wait_until_relay_listens(port: int) -> None:
    started = time.monotonic()
    while time.monotonic() - started < RELAY_READY_SECONDS:
        with suppress(OSError), socket.create_connection((HOST, port)):
            return
        time.sleep(POLL_SECONDS)
    message = f"the relay did not listen on port {port} in time"
    raise DriveError(message)


@contextmanager
def running_relay(port: int, scratch: Path) -> Iterator[IceConfiguration]:
    """Start a TURN relay on the loopback `port`; the block's end ends it.

    The user and password reach the relay through a file in a directory of its own that
    is gone once the relay listens, or when it does not; the relay's own log, in
    `scratch`, is `turn.log`. The relay holds no state a kill would lose.
    """
    user, password = secrets.token_hex(8), secrets.token_urlsafe(24)
    with (
        tempfile.TemporaryDirectory(prefix="relay-accounts-") as accounts_directory,
        (scratch / "turn.log").open("wb") as output,
    ):
        accounts = Path(accounts_directory) / "turn.conf"
        accounts.touch(mode=0o600, exist_ok=False)
        accounts.write_text(f"user={user}:{password}\n")
        process = started_below_this_process(
            [
                RELAY_PROGRAM,
                "-c",
                str(accounts),
                "--listening-port",
                str(port),
                *_RELAY_FLAGS,
            ],
            os.environ,
            output,
        )
        try:
            _wait_until_relay_listens(port)
            accounts.unlink()
            yield IceConfiguration(
                ice_servers=[
                    IceServer(
                        urls=[f"turn:{HOST}:{port}?transport=tcp"],
                        username=user,
                        credential=password,
                    )
                ],
                ice_transport_policy="relay",
            )
        finally:
            process.kill()
            process.wait()
