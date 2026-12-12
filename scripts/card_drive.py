"""The service as a process of its own, and a session driven through the wire.

The service starts from this checkout in a process group of its own, under a
parent-death signal; every exit stops it first and kills only a service that
outlives its stop, its workers first. Its log lines are the figures' source; the
session's events are the rest.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import httpx2
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from card_identity import LOOK_NAMES
from card_inputs import ENVIRONMENT_PREFIX, FAKE_PROVIDER, Audio
from card_processes import cpu_seconds, parent_death_command, worker_pids
from card_stop import STOP
from video_client.session_wire import (
    ClientEvent,
    ErrorEvent,
    IceConfiguration,
    IceServer,
    OutputAudioBufferClear,
    PcmFormat,
    SentenceEnd,
    SentenceStart,
    ServerEvent,
    SessionCreated,
    SessionUpdate,
    SessionUpdated,
    parse_server_event,
)
from video_client.wire import (
    LOOK_PARAM,
    SDP_CONTENT_TYPE,
    SESSIONS_PATH,
    RefusalCode,
    viewers_path,
)
from video_service.provider_process import ProcessBounds

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Iterator, Mapping, Sequence
    from pathlib import Path
    from typing import IO

    from websockets.asyncio.client import ClientConnection

    from card_identity import Identity

# On top of the service's own bounds for the provider's start and each preparation.
READY_SLACK_SECONDS: Final = 30.0
STOP_WITHIN_SECONDS: Final = 20.0
# What the unwinding of the drive may take after the kill of a service that stayed.
KILL_MARGIN_SECONDS: Final = 10.0
EVENT_WITHIN_SECONDS: Final = 10.0
LINE_WITHIN_SECONDS: Final = 10.0
DRAIN_SECONDS: Final = 5
POLL_SECONDS: Final = 0.02
CHUNK_BYTES: Final = 8192
_HOST: Final = "127.0.0.1"
_READY_EVENT: Final = "process.ready"
_NO_ICE: Final = IceConfiguration(ice_servers=[], ice_transport_policy="all")
RELAY_PROGRAM: Final = "turnserver"
RELAY_READY_SECONDS: Final = 10.0
# The realm and the flags that keep the relay on the loopback: TURN over TCP, no UDP, no
# TLS, no console, and peers only on 127.0.0.1, where the service's own end lies.
_RELAY_REALM: Final = "video-relay"
_RELAY_FLAGS: Final = (
    *("--listening-ip", _HOST, "--relay-ip", _HOST),
    *("--no-udp", "--no-tls", "--no-dtls", "--no-cli", "--no-tcp-relay"),
    *("--allow-loopback-peers", "--allowed-peer-ip", _HOST),
    *("--denied-peer-ip", "0.0.0.0-255.255.255.255"),
    *("--lt-cred-mech", "--realm", _RELAY_REALM, "--pidfile", ""),
    *("--log-file", "stdout", "--verbose"),
)


class DriveError(Exception):
    """The drive saw something the wire does not promise."""


class SessionEndedError(DriveError):
    """The service ended the session with an `error` event."""

    def __init__(self, code: RefusalCode) -> None:
        """Carry the refusal code the event named."""
        super().__init__(f"the session ended with {code}")
        self.code = code


def free_loopback_ports(count: int) -> list[int]:
    """`count` distinct loopback ports nothing holds now; another may take one later."""
    with ExitStack() as held:
        bound = [held.enter_context(socket.socket()) for _ in range(count)]
        for each in bound:
            each.bind((_HOST, 0))
        return [each.getsockname()[1] for each in bound]


def started_below_this_process(
    command: Sequence[str], environment: Mapping[str, str], output: IO[bytes]
) -> subprocess.Popen[bytes]:
    """`command` in a session of its own, ended by the kernel when this process ends.

    Its standard output and error go to `output`. The parent-death signal follows the
    thread that starts it, so the caller is the main thread, which lives until the
    process ends.
    """
    return subprocess.Popen(  # noqa: S603 - fixed tools and this interpreter
        [*parent_death_command("KILL"), *command],
        env=environment,
        stdout=output,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )


class Service:
    """A running service: its port, its log and the time its start and stop took."""

    def __init__(self, process: subprocess.Popen[bytes], port: int, log: Path) -> None:
        """Hold the process whose standard output is `log`."""
        self.process = process
        self.port = port
        self.log = log
        self.start_to_ready_ms = 0
        # None while the stop has not timed an exit: a service gone before its stop.
        self.stop_to_exit_ms: int | None = None

    def lines(self, event: str) -> list[dict[str, object]]:
        """The JSON lines of `event` the service has ended; one still written waits."""
        text = self.log.read_text(encoding="utf-8")
        ended = text[: text.rfind("\n") + 1]
        records = (
            json.loads(line) for line in ended.splitlines() if line.startswith("{")
        )
        return [record for record in records if record["event"] == event]

    async def line(self, event: str, **fields: object) -> dict[str, object]:
        """The line of `event` holding `fields`, once it is written."""
        deadline = time.monotonic() + LINE_WITHIN_SECONDS
        while time.monotonic() < deadline:
            for record in self.lines(event):
                if all(record.get(key) == value for key, value in fields.items()):
                    return record
            await asyncio.sleep(POLL_SECONDS)
        message = f"the service wrote no {event} line"
        raise DriveError(message)

    def cpu_seconds(self) -> float:
        """The CPU time the service's own process has used, by the kernel's count."""
        return cpu_seconds(self.process.pid)

    def stop(self) -> bool:
        """Stop the service and time its exit; whether it exited within the bound.

        The stop comes first and reaps the worker. A service that stays is killed
        together with the worker groups that are its children at that moment. One that
        had exited before the stop has no exit to time.
        """
        process = self.process
        if process.poll() is not None:
            return True
        stopping = time.monotonic()
        process.send_signal(signal.SIGTERM)
        in_time = True
        try:
            process.wait(STOP_WITHIN_SECONDS)
        except subprocess.TimeoutExpired:
            in_time = False
        elapsed_seconds = time.monotonic() - stopping
        self.stop_to_exit_ms = round(elapsed_seconds * 1000)
        if not in_time:
            _kill(process.pid)
            process.wait()
        return in_time

    @property
    def base_url(self) -> str:
        """The service's HTTP origin."""
        # The service speaks plain HTTP on the loopback address and has no TLS.
        return f"http://{_HOST}:{self.port}"  # NOSONAR(S5332)

    def url(self, look: str) -> str:
        """The session upgrade of `look`."""
        # The service speaks plain HTTP on the loopback address and has no TLS.
        origin = f"ws://{_HOST}:{self.port}"  # NOSONAR(S5332)
        return f"{origin}{SESSIONS_PATH}?{LOOK_PARAM}={look}"


def ready_within_seconds(look_count: int) -> float:
    """How long the service may take to be ready, by its own bounds and `look_count`."""
    bounds = ProcessBounds()
    return (
        bounds.start_seconds + look_count * bounds.prepare_seconds + READY_SLACK_SECONDS
    )


def _wait_until_ready(service: Service, started: float) -> None:
    ready_within = ready_within_seconds(len(LOOK_NAMES))
    while time.monotonic() - started < ready_within:
        if service.process.poll() is not None:
            message = "the service exited before it was ready"
            raise DriveError(message)
        if service.lines(_READY_EVENT):
            service.start_to_ready_ms = round((time.monotonic() - started) * 1000)
            return
        if STOP.wait(POLL_SECONDS):
            raise STOP.ending()
    message = "the service was not ready in time"
    raise DriveError(message)


def _kill(service_pid: int) -> None:
    """Kill the groups of the service's worker children now, then the service's."""
    for worker in worker_pids(service_pid):
        with suppress(ProcessLookupError):
            os.killpg(worker, signal.SIGKILL)
    with suppress(ProcessLookupError):
        os.killpg(service_pid, signal.SIGKILL)


def _service_environment(
    identity: Identity,
    port: int,
    max_lag_ms: int,
    compiler_home: Path,
    provider: Mapping[str, str],
) -> dict[str, str]:
    """The service's environment: the caller's without `VIDEO_` ones, then its own."""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(ENVIRONMENT_PREFIX)
    } | {
        "HOME": str(compiler_home),
        "TMPDIR": str(compiler_home),
        "PYTHONUNBUFFERED": "1",
        "SSL_CERT_FILE": str(identity.ca_file),
        f"{ENVIRONMENT_PREFIX}PORT": str(port),
        f"{ENVIRONMENT_PREFIX}CONFIG_FILE": str(identity.config_file),
        f"{ENVIRONMENT_PREFIX}LOOKS_FILE": str(identity.looks_file),
        f"{ENVIRONMENT_PREFIX}LOOK_SOURCES": identity.look_sources,
        f"{ENVIRONMENT_PREFIX}MAX_LAG_MS": str(max_lag_ms),
        f"{ENVIRONMENT_PREFIX}DRAIN_SECONDS": str(DRAIN_SECONDS),
        **provider,
    }


@contextmanager
def running_service(  # noqa: PLR0913 - each argument is a distinct input of the one start
    identity: Identity,
    log: Path,
    *,
    max_lag_ms: int,
    compiler_home: Path,
    service_started_file: Path,
    provider: Mapping[str, str] = FAKE_PROVIDER,
) -> Iterator[Service]:
    """Start the service, logging to `log`; the block's end stops it.

    `service_started_file` is created right after the start, before the wait for
    readiness: the group's supervisor learns from it that the service is started.

    `provider` holds the `VIDEO_` variables that choose the provider and its settings:
    the `fake` provider unless the caller gives the operator's. `compiler_home` is both
    `HOME` and `TMPDIR` of the service and so of its worker, where the compilers keep
    their caches.

    The parent-death signal follows the thread that starts the service, so the
    caller is the main thread, which lives until the process ends.
    """
    (port,) = free_loopback_ports(1)
    environment = _service_environment(
        identity, port, max_lag_ms, compiler_home, provider
    )
    with log.open("wb") as output, STOP.stacks_into(output):
        started = time.monotonic()
        process = started_below_this_process(
            [sys.executable, "-m", "video_service"], environment, output
        )
        service_started_file.touch()
        service = Service(process, port, log)
        try:
            _wait_until_ready(service, started)
            yield service
        finally:
            stopped_in_time = service.stop()
    if not stopped_in_time:
        message = "the service did not exit after its stop and was killed"
        raise DriveError(message)


def _wait_until_relay_listens(port: int) -> None:
    started = time.monotonic()
    while time.monotonic() - started < RELAY_READY_SECONDS:
        with suppress(OSError), socket.create_connection((_HOST, port)):
            return
        time.sleep(POLL_SECONDS)
    message = f"the relay did not listen on port {port} in time"
    raise DriveError(message)


@contextmanager
def running_relay(port: int, scratch: Path) -> Iterator[IceConfiguration]:
    """Start a TURN relay on the loopback `port`; the block's end ends it.

    The relay speaks TCP only and refuses a client without the user and password this
    makes at random: they are the one server of the configuration it yields, on the
    policy `relay`, and no log or command line of its holds them. They reach the relay
    through a file in `scratch` that is gone once the relay listens; its own log, in
    `scratch`, is `turn.log`. The relay holds no state a kill would lose.
    """
    user, password = secrets.token_hex(8), secrets.token_urlsafe(24)
    accounts = scratch / "turn.conf"
    accounts.touch(mode=0o600, exist_ok=False)
    accounts.write_text(f"user={user}:{password}\n")
    with (scratch / "turn.log").open("wb") as output:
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
                        urls=[f"turn:{_HOST}:{port}?transport=tcp"],
                        username=user,
                        credential=password,
                    )
                ],
                ice_transport_policy="relay",
            )
        finally:
            process.kill()
            process.wait()


@dataclass(frozen=True)
class Window:
    """A stretch of the run and the service's CPU use over it."""

    start: float
    end: float
    cores: float

    @property
    def seconds(self) -> float:
        """The window's length."""
        return self.end - self.start


async def timed[Result](
    service: Service, work: Awaitable[Result]
) -> tuple[Window, Result]:
    """Await `work`, with the window it took and the service's CPU over it."""
    cpu_before = service.cpu_seconds()
    start = time.monotonic()
    result = await work
    end = time.monotonic()
    cores = (service.cpu_seconds() - cpu_before) / (end - start)
    return Window(start, end, cores), result


async def post_viewer_offer(
    service: Service, identity: Identity, session_id: str, offer: str
) -> str:
    """The service's SDP answer to a viewer's `offer` on the session's tokens."""
    async with httpx2.AsyncClient(
        base_url=service.base_url, timeout=EVENT_WITHIN_SECONDS
    ) as client:
        response = await client.post(
            viewers_path(session_id),
            content=offer,
            headers=identity.headers() | {"Content-Type": SDP_CONTENT_TYPE},
        )
    if response.status_code != httpx2.codes.CREATED:
        message = f"the viewer's offer was answered with {response.status_code}"
        raise DriveError(message)
    return response.text


class Session:
    """One open session: the events read from it and the audio sent to it."""

    def __init__(
        self,
        connection: ClientConnection,
        created: SessionCreated,
        ice: IceConfiguration = _NO_ICE,
    ) -> None:
        """Wrap the connection that has read `session.created`; `ice` is its update."""
        self.socket = connection
        self.created = created
        self.ice = ice
        self.opening_ms = 0
        self._watched = False

    async def next_event(self) -> ServerEvent:
        """The next server event, within a bound."""
        text = await asyncio.wait_for(self.socket.recv(), EVENT_WITHIN_SECONDS)
        return parse_server_event(text)

    async def until[Event: ServerEvent](self, kind: type[Event]) -> Event:
        """The next event of `kind`; an `error` event before it is a fault."""
        while True:
            event = await self.next_event()
            if isinstance(event, kind):
                return event
            if isinstance(event, ErrorEvent):
                raise SessionEndedError(event.error.code)

    async def watch(self) -> AsyncIterator[ServerEvent]:
        """Every event until the connection closes, which makes this the only reader.

        A send that finds the connection closed then raises `ConnectionClosed` instead
        of reading the `error` event itself, which would collide with this reader.
        """
        self._watched = True
        async for message in self.socket:
            yield parse_server_event(message)

    async def speak(self, sentence: str, audio: Audio) -> str:
        """Send `audio` as one sentence; the trace id its line is written in."""
        trace_id = uuid.uuid4().hex
        start = SentenceStart(
            type="sentence.start",
            sentence=sentence,
            format=PcmFormat(type="audio/pcm", rate=audio.rate),
            traceparent=f"00-{trace_id}-{uuid.uuid4().hex[:16]}-01",
        )
        await self.send(start)
        for offset in range(0, len(audio.pcm), CHUNK_BYTES):
            await self._deliver(audio.pcm[offset : offset + CHUNK_BYTES])
        await self.send(SentenceEnd(type="sentence.end", sentence=sentence))
        return trace_id

    async def clear(self) -> None:
        """Send `output_audio_buffer.clear`."""
        await self.send(OutputAudioBufferClear(type="output_audio_buffer.clear"))

    async def send(self, event: ClientEvent) -> None:
        """Send one client event."""
        await self._deliver(event.model_dump_json(exclude_none=True))

    async def _deliver(self, message: str | bytes) -> None:
        """Send `message`; a closed connection raises the `error` event received first.

        When the page's reader is watching, it raises `ConnectionClosed` instead.

        The service sends its `error` event and then closes, so the close can be seen
        before the event is read; `recv` hands out what arrived before the close.
        """
        try:
            await self.socket.send(message)
        except ConnectionClosed:
            if self._watched:
                raise
            with suppress(ConnectionClosed):
                error = await self.until(ErrorEvent)
                raise SessionEndedError(error.error.code) from None
            raise


@asynccontextmanager
async def opened_session(
    service: Service,
    identity: Identity,
    look: str,
    ice: IceConfiguration = _NO_ICE,
) -> AsyncIterator[Session]:
    """A session past `session.updated`, with the time that took.

    `ice` is the configuration `session.update` sends: no servers on the policy `all`
    unless the caller's viewers need a relay.
    """
    opening = time.monotonic()
    async with connect(
        service.url(look),
        additional_headers=identity.headers(),
        open_timeout=EVENT_WITHIN_SECONDS,
    ) as socket_:
        first = parse_server_event(
            await asyncio.wait_for(socket_.recv(), EVENT_WITHIN_SECONDS)
        )
        if not isinstance(first, SessionCreated):
            message = "the session did not start with session.created"
            raise DriveError(message)
        session = Session(socket_, first, ice)
        update = SessionUpdate(type="session.update", session=ice)
        with suppress(ConnectionClosed):
            await session.send(update)
        await session.until(SessionUpdated)
        session.opening_ms = round((time.monotonic() - opening) * 1000)
        yield session
