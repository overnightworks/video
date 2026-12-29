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
import signal
import socket
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal, Protocol, TypedDict, cast, overload

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from card_identity import LOOK_NAMES
from card_inputs import ENVIRONMENT_PREFIX, FAKE_PROVIDER, Audio
from card_processes import cpu_seconds, parent_death_command, worker_pids
from card_stop import STOP
from video_client.outcomes import Refused
from video_client.session_wire import (
    ClientEvent,
    ErrorEvent,
    IceConfiguration,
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
from video_client.viewers import Viewer, ViewerBounds, ViewerOffer, add_viewer
from video_client.wire import (
    LOOK_PARAM,
    REFUSAL_STATUS,
    SESSIONS_PATH,
    RefusalCode,
)
from video_service.provider_process import ProcessBounds

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Awaitable,
        Generator,
        Mapping,
        Sequence,
    )
    from pathlib import Path
    from typing import IO

    from card_identity import Identity
    from card_record import JsonObject

# On top of the service's own bounds for the provider's start and each preparation.
READY_SLACK_SECONDS: Final = 30.0
STOP_WITHIN_SECONDS: Final = 20.0
EVENT_WITHIN_SECONDS: Final = 10.0
LINE_WITHIN_SECONDS: Final = 10.0
DRAIN_SECONDS: Final = 5
POLL_SECONDS: Final = 0.02
CHUNK_BYTES: Final = 8192
# An SDP answer with every candidate is a few KiB.
VIEWER_ANSWER_CAP_BYTES: Final = 64 * 1024
HOST: Final = "127.0.0.1"
_READY_EVENT: Final = "process.ready"
_NO_ICE: Final = IceConfiguration(ice_servers=[], ice_transport_policy="all")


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
            each.bind((HOST, 0))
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


class SentenceLine(TypedDict):
    """What the service's `sentence.ended` line says of a sentence it drew."""

    audio_ms: float
    frame_count: int
    late_frame_count: int
    outcome: str
    first_output_ms: float


class ServiceConnection(Protocol):
    """A session's connection; the service sends text frames alone."""

    async def recv(self) -> str:
        """The next message."""
        ...

    async def send(self, message: str | bytes) -> None:
        """Send one message."""
        ...

    def __aiter__(self) -> AsyncIterator[str]:
        """Every message until the connection closes."""
        ...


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

    def lines(self, event: str) -> list[JsonObject]:
        """The JSON lines of `event` the service has ended; one still written waits."""
        text = self.log.read_text(encoding="utf-8")
        ended = text[: text.rfind("\n") + 1]
        records = (
            json.loads(line) for line in ended.splitlines() if line.startswith("{")
        )
        return [record for record in records if record["event"] == event]

    @overload
    async def line(
        self, event: Literal["sentence.ended"], **fields: str
    ) -> SentenceLine: ...

    @overload
    async def line(self, event: str, **fields: str) -> JsonObject: ...

    async def line(self, event: str, **fields: str) -> JsonObject | SentenceLine:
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
        return f"http://{HOST}:{self.port}"  # NOSONAR(S5332)

    def url(self, look: str) -> str:
        """The session upgrade of `look`."""
        # The service speaks plain HTTP on the loopback address and has no TLS.
        origin = f"ws://{HOST}:{self.port}"  # NOSONAR(S5332)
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


@dataclass(frozen=True, kw_only=True)
class ServiceStart:
    """The inputs of one start of the service.

    `log` takes the service's standard output. `service_started_file` is created right
    after the start, before the wait for readiness: the group's supervisor learns from
    it that the service is started.

    `provider` holds the `VIDEO_` variables that choose the provider and its settings:
    the `fake` provider unless the caller gives the operator's. `compiler_home` is both
    `HOME` and `TMPDIR` of the service and so of its worker, where the compilers keep
    their caches.
    """

    identity: Identity
    log: Path
    max_lag_ms: int
    compiler_home: Path
    service_started_file: Path
    provider: Mapping[str, str] = FAKE_PROVIDER


@contextmanager
def running_service(start: ServiceStart) -> Generator[Service]:
    """Start the service as `start` says; the block's end stops it.

    The parent-death signal follows the thread that starts the service, so the
    caller is the main thread, which lives until the process ends.
    """
    (port,) = free_loopback_ports(1)
    environment = _service_environment(
        start.identity, port, start.max_lag_ms, start.compiler_home, start.provider
    )
    with start.log.open("wb") as output, STOP.stacks_into(output):
        started = time.monotonic()
        process = started_below_this_process(
            [sys.executable, "-m", "video_service"], environment, output
        )
        start.service_started_file.touch()
        service = Service(process, port, start.log)
        try:
            _wait_until_ready(service, started)
            yield service
        finally:
            stopped_in_time = service.stop()
    if not stopped_in_time:
        message = "the service did not exit after its stop and was killed"
        raise DriveError(message)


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


def viewer_bounds(service: Service) -> ViewerBounds:
    """What bounds a viewer call on `service`."""
    return ViewerBounds(service.base_url, EVENT_WITHIN_SECONDS, VIEWER_ANSWER_CAP_BYTES)


async def post_viewer_offer(
    service: Service, identity: Identity, session_id: str, offer: str
) -> str:
    """The service's SDP answer to a viewer's `offer` on the session's tokens."""
    outcome = await asyncio.to_thread(
        add_viewer,
        viewer_bounds(service),
        identity.tokens(),
        ViewerOffer(session_id, offer.encode()),
    )
    if isinstance(outcome, Viewer):
        return outcome.answer.decode()
    ended_in = (
        REFUSAL_STATUS[outcome.code].value if isinstance(outcome, Refused) else outcome
    )
    message = f"the viewer's offer failed with {ended_in}"
    raise DriveError(message)


class Session:
    """One open session: the events read from it and the audio sent to it."""

    def __init__(
        self,
        connection: ServiceConnection,
        created: SessionCreated,
    ) -> None:
        """Wrap the connection that has read `session.created`."""
        self.socket = connection
        self.created = created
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
            format=PcmFormat.model_validate({"type": "audio/pcm", "rate": audio.rate}),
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
) -> AsyncGenerator[Session]:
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
        # The stubs leave text or binary open; the service sends text frames alone.
        connection = cast("ServiceConnection", socket_)
        first = parse_server_event(
            await asyncio.wait_for(connection.recv(), EVENT_WITHIN_SECONDS)
        )
        if not isinstance(first, SessionCreated):
            message = "the session did not start with session.created"
            raise DriveError(message)
        session = Session(connection, first)
        update = SessionUpdate(type="session.update", session=ice)
        with suppress(ConnectionClosed):
            await session.send(update)
        await session.until(SessionUpdated)
        session.opening_ms = round((time.monotonic() - opening) * 1000)
        yield session
