"""A local page that shows one session live and speaks audio files into it.

The command starts the service from the checkout under `probe-run`, with the provider
and the card settings of a live test, and opens one session on the look `alpha`, which
`--look-image` sets. It serves, on 127.0.0.1 only, a page that shows the session through
the browser package's `watch`, and a route that relays the viewers to the service with
the session's tokens: the browser holds none. `probe-run` runs the page in a network
namespace of its own: the command picks two free loopback ports and has `probe-run`
forward the host's 127.0.0.1 at each to the namespace's at the same port, which reaches
nothing else of the namespace. One is the page's. The other is a `coturn` relay's inside
the namespace, over TCP, which carries the media: the service sends it as its one server
under the policy `relay`, and the page hands the same one to `watch`; its credential is
random per run and appears in no log. The page's buttons speak the chosen
`--audio` file as one sentence, cut the sentence off and end the command. Without
`--dry-run` the card is guarded as the card proof guards it. The command ends the
service when the end button is pressed, when no viewer has been attached for a minute,
at SIGINT or SIGTERM and at the cap; it writes nothing but the service's log.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import os
import shutil
import signal
import socket
import sys
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final, NamedTuple, Protocol

import uvicorn
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from websockets.exceptions import ConnectionClosed

from card_drive import (
    HOST,
    DriveError,
    ServiceStart,
    free_loopback_ports,
    opened_session,
    running_service,
    viewer_bounds,
)
from card_identity import LOOK_NAMES, throwaway_identity
from card_inputs import (
    ENVIRONMENT_PREFIX,
    FAKE_PROVIDER,
    card_provider,
    checked_look_image,
    checked_record,
    read_audio,
)
from card_memory import GroupWatch
from card_processes import KERNEL, ProcessControl
from card_record import FREE_MEMORY_LINE
from card_stop import STOP, STOP_SIGNALS
from card_supervision import (
    CHILD_MARKER,
    GroupScript,
    Stops,
    Supervision,
    become_subreaper,
    begun_child,
    checked_fragment,
    child_arguments,
    child_began,
    compiler_home,
    ended_below,
    relay_port_file,
    service_started_file,
    started_under_probe_run,
)
from live_relay import RELAY_PROGRAM, running_relay
from video_client.outcomes import Refused, UnexpectedStatus
from video_client.session_wire import ErrorEvent
from video_client.viewers import (
    Ended,
    Viewer,
    ViewerOffer,
    add_viewer,
    end_viewer,
)
from video_client.wire import (
    LOCATION_HEADER,
    MAX_OFFER_BYTES,
    REFUSAL_STATUS,
    SDP_CONTENT_TYPE,
    is_path_id,
    refusal,
)
from video_service.app import CallerStoppedServer
from video_service.card import read_card_memory

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from starlette.requests import Request
    from starlette.types import ASGIApp, Receive, Scope, Send

    from card_drive import Service, Session
    from card_identity import Identity
    from card_inputs import Audio
    from video_client.session_wire import IceConfiguration
    from video_client.viewers import ViewerBounds, ViewerFailure

REPOSITORY: Final = Path(__file__).resolve().parents[1]
PAGE_FILES: Final = Path(__file__).resolve().parent / "watch_live_page"
PACKAGE_BUILD: Final = REPOSITORY / "packages/browser/dist"
VIEWERS_PATH: Final = "/viewers"
# What a live test gives the service: the provider's cap on the card and the lag it
# tolerates.
CARD_MEMORY_MB: Final = 7168
MAX_LAG_MS: Final = 2400
IDLE_SECONDS: Final = 60.0
IDLE_POLL_SECONDS: Final = 1.0
# How long the page server waits for a request that is still open when the command ends.
PAGE_CLOSE_SECONDS: Final = 2
# `timeout`'s status for a command it ended at the cap.
CAP_STATUS: Final = 124
GROUP_NAME: Final = "watch"
MIN_RELAY_PORT: Final = 1024
MAX_RELAY_PORT: Final = 65535
# The statuses `probe-run` ends with itself before it starts the command: bad arguments,
# the starter gone, a missing namespace tool, the load wait expired and an interrupt in
# the wait. It prints its reason for each.
PROBE_RUN_UNSTARTED_STATUSES: Final = frozenset({2, 4, 69, 75, 130})


class Over(Protocol):
    """What ends the command: the reason, and whether the session failed by itself."""

    def __call__(self, reason: str, *, failed: bool = False) -> None:
        """End the command, unless something has ended it already; from any thread."""


class PageEnd(NamedTuple):
    """Why the page was served no longer, and whether that is a failure."""

    reason: str
    failed: bool


class LivePage:
    """The page's routes: the viewer relay, which holds the tokens, and the buttons."""

    def __init__(
        self,
        bounds: ViewerBounds,
        identity: Identity,
        session: Session,
        audio: Mapping[str, Audio],
        over: Over,
    ) -> None:
        """Serve `session`, whose viewer calls `bounds` bounds, and speak `audio`."""
        self.admitted = 0
        self._bounds = bounds
        self._identity = identity
        self._session = session
        self._audio = audio
        self._over = over
        self._sending = asyncio.Lock()
        self._sentence_numbers = itertools.count(1)

    def routes(self, package: Path) -> list[Route | Mount]:
        """The relay, the buttons, the built `package` and the page."""
        return [
            Route(VIEWERS_PATH, self._offer, methods=["POST"]),
            Route(f"{VIEWERS_PATH}/{{viewer}}", self._delete, methods=["DELETE"]),
            Route("/files", self._files),
            Route("/speak/{name}", self._speak, methods=["POST"]),
            Route("/clear", self._clear, methods=["POST"]),
            Route("/end", self._end, methods=["POST"]),
            Mount("/dist", StaticFiles(directory=package)),
            Mount("/", StaticFiles(directory=PAGE_FILES, html=True)),
        ]

    async def _offer(self, request: Request) -> Response:
        """Relay the browser's offer with the session's tokens (WIRE-14)."""
        offer = b""
        async for chunk in request.stream():
            offer += chunk
            if len(offer) > MAX_OFFER_BYTES:
                return Response(status_code=HTTPStatus.CONTENT_TOO_LARGE)
        outcome = await asyncio.to_thread(
            add_viewer,
            self._bounds,
            self._identity.tokens(),
            ViewerOffer(self._session.created.session.id, offer),
        )
        match outcome:
            case Viewer(viewer_id=viewer_id, answer=answer):
                self.admitted += 1
                return Response(
                    answer,
                    status_code=HTTPStatus.CREATED,
                    media_type=SDP_CONTENT_TYPE,
                    headers={LOCATION_HEADER: f"{VIEWERS_PATH}/{viewer_id}"},
                )
            case Refused(code=code):
                return JSONResponse(
                    refusal(code).model_dump(mode="json"),
                    status_code=REFUSAL_STATUS[code],
                )
            case _:
                return _status_alone(outcome)

    async def _delete(self, request: Request) -> Response:
        viewer_id = request.path_params["viewer"]
        if not is_path_id(viewer_id):
            return Response(status_code=HTTPStatus.NOT_FOUND)
        outcome = await asyncio.to_thread(
            end_viewer,
            self._bounds,
            self._identity.tokens(),
            self._session.created.session.id,
            viewer_id,
        )
        if isinstance(outcome, Ended):
            return Response(status_code=HTTPStatus.OK)
        return _status_alone(outcome)

    def _files(self, _request: Request) -> Response:
        return JSONResponse(list(self._audio))

    async def _speak(self, request: Request) -> Response:
        name = request.path_params["name"]
        if name not in self._audio:
            return Response(status_code=HTTPStatus.NOT_FOUND)
        # The wire refuses an id that is still queued, so each press has its own.
        sentence = f"sentence-{next(self._sentence_numbers)}"
        return await self._sent(
            lambda: self._session.speak(sentence, self._audio[name])
        )

    async def _clear(self, _request: Request) -> Response:
        return await self._sent(self._session.clear)

    def _end(self, _request: Request) -> Response:
        self._over("the end button")
        return Response(status_code=HTTPStatus.NO_CONTENT)

    async def _sent(self, send: Callable[[], Awaitable[object]]) -> Response:
        """Send to the session, one event or sentence at a time; 503 when it is over."""
        try:
            async with self._sending:
                await send()
        except DriveError, ConnectionClosed:
            return Response(status_code=HTTPStatus.SERVICE_UNAVAILABLE)
        return Response(status_code=HTTPStatus.NO_CONTENT)


def _status_alone(failure: ViewerFailure) -> Response:
    """The route's answer, without a body, to a call that did not do what it asked."""
    match failure:
        case Refused(code=code):
            status = REFUSAL_STATUS[code]
        case UnexpectedStatus():
            status = failure.status
        case _:
            status = HTTPStatus.SERVICE_UNAVAILABLE
    return Response(status_code=status)


@dataclass
class Idle:
    """Whether no viewer has been attached for `seconds`, counted from the last one.

    It does not run before the first viewer attaches: the operator who has not yet
    opened the page is not cut off, and the page's cap still ends it. A viewer
    admitted and ended between two polls still starts it, at the poll that sees the
    admission.
    """

    seconds: float
    since: float | None = None

    def expired(self, now: float, viewers: int, admitted: int) -> bool:
        """Count the viewers seen at `now`; whether the idle time has run out."""
        if viewers > 0 or (admitted > 0 and self.since is None):
            self.since = now
        return self.since is not None and now - self.since >= self.seconds


def viewers_attached(service: Service, page: LivePage) -> int:
    """The viewers attached: the offers the relay admitted less the admitted ones ended.

    Only the line of a viewer that was admitted and has ended names who ended it; the
    line of an offer that was refused or failed does not.
    """
    ended = sum("ended_by" in line for line in service.lines("viewer.ended"))
    return page.admitted - ended


async def end_when_unwatched(
    service: Service, page: LivePage, seconds: float, over: Over
) -> None:
    """End the command once no viewer has been attached for `seconds`."""
    idle = Idle(seconds)
    while True:
        await asyncio.sleep(IDLE_POLL_SECONDS)
        viewers = viewers_attached(service, page)
        if idle.expired(time.monotonic(), viewers, page.admitted):
            break
    over(f"no viewer for {seconds:g} seconds")


async def end_with_session(session: Session, over: Over) -> None:
    """Read the session's events until it ends, which ends the command as a failure."""
    with suppress(ConnectionClosed):
        async for event in session.watch():
            if isinstance(event, ErrorEvent):
                over(f"the session ended with {event.error.code}", failed=True)
                return
    over("the session's connection closed", failed=True)


class _SameOrigin:
    """Refuses a request from another origin than the page's own.

    No other site's page may press the buttons or attach a viewer: the relay holds the
    session's tokens and would let it through.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            origin = headers.get("origin")
            own_origin = f"{scope['scheme']}://{headers.get('host')}"
            if origin is not None and origin != own_origin:
                await Response(status_code=HTTPStatus.FORBIDDEN)(scope, receive, send)
                return
        await self._app(scope, receive, send)


def _ice_route(ice: IceConfiguration) -> Route:
    """The route that hands the page the servers of `ice` for its `watch`."""
    servers = [server.model_dump(exclude_none=True) for server in ice.ice_servers]
    # A response is itself an app: it answers every request with the same servers.
    return Route("/ice", JSONResponse(servers), methods=["GET"])


def application(page: LivePage, package: Path, ice: IceConfiguration) -> Starlette:
    """The page's routes, answered only for the loopback host and the page's origin.

    `ice` is the configuration the session was updated with: its servers go to the page
    over the page's own loopback route.
    """
    return Starlette(
        routes=[_ice_route(ice), *page.routes(package)],
        middleware=[
            Middleware(TrustedHostMiddleware, allowed_hosts=[HOST]),
            Middleware(_SameOrigin),
        ],
    )


async def _show(
    service: Service,
    identity: Identity,
    audio: Mapping[str, Audio],
    arguments: argparse.Namespace,
    ice: IceConfiguration,
) -> PageEnd:
    """Serve the page until something ends it; what ended it."""
    loop = asyncio.get_running_loop()
    # The first entry ends the page; a later one is never read.
    ended: asyncio.Queue[PageEnd] = asyncio.Queue()

    def over(reason: str, *, failed: bool = False) -> None:
        # Starlette runs a plain route handler in a worker thread.
        loop.call_soon_threadsafe(ended.put_nowait, PageEnd(reason, failed))

    async with opened_session(service, identity, LOOK_NAMES[0], ice) as session:
        page = LivePage(viewer_bounds(service), identity, session, audio, over)
        server = CallerStoppedServer(
            uvicorn.Config(
                application(page, arguments.package, ice),
                log_config=None,
                timeout_graceful_shutdown=PAGE_CLOSE_SECONDS,
            )
        )
        # Bound and listening first: a connection never waits for the server to start.
        with socket.create_server((HOST, arguments.port)) as bound:
            serving = asyncio.create_task(server.serve([bound]))
            watchers = [
                asyncio.create_task(end_with_session(session, over)),
                asyncio.create_task(
                    end_when_unwatched(service, page, arguments.idle_seconds, over)
                ),
            ]
            try:
                print(f"watch at http://{HOST}:{bound.getsockname()[1]}/", flush=True)
                result = await ended.get()
            finally:
                # A stop cancels this task here too: the server still ends through
                # its own shutdown, never by the runner's cancel at the loop's close.
                for watcher in watchers:
                    watcher.cancel()
                server.should_exit = True
                await serving
    return result


def _card_environment() -> Mapping[str, str]:
    """The `VIDEO_` variables of the card provider, with the cap of a live test."""
    cap = f"{ENVIRONMENT_PREFIX}CARD_MEMORY_MB"
    return card_provider(os.environ | {cap: str(CARD_MEMORY_MB)}).environment


def _provider_of(arguments: argparse.Namespace) -> Mapping[str, str]:
    return FAKE_PROVIDER if arguments.dry_run else _card_environment()


def _audio_by_name(paths: Sequence[Path]) -> dict[str, Audio]:
    """Each file's audio, by its name, once the proof's check accepts it."""
    names = [path.name for path in paths]
    if len(set(names)) != len(names):
        message = "--audio names a file name twice"
        raise SystemExit(message)
    return {path.name: read_audio(path) for path in paths}


def _arguments(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, required=True, help="the service's log")
    parser.add_argument(
        "--audio",
        type=Path,
        nargs="+",
        required=True,
        help="mono 16-bit WAV files, one sentence each; the page chooses by name",
    )
    parser.add_argument(
        "--look-image",
        type=Path,
        help="the face image the service takes, served as the look alpha",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="drive the fake provider"
    )
    parser.add_argument("--idle-seconds", type=float, default=IDLE_SECONDS)
    parser.add_argument("--package", type=Path, default=PACKAGE_BUILD)
    parser.add_argument("--fragment", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, default=0, help=argparse.SUPPRESS)
    arguments = parser.parse_args(argv)
    checked_fragment(arguments)
    return arguments


def _checked(arguments: argparse.Namespace) -> tuple[dict[str, Audio], bytes | None]:
    """Check the arguments before any service starts; the audio and the image."""
    arguments.log = checked_record(arguments.log, "--log")
    audio = _audio_by_name(arguments.audio)
    if shutil.which(RELAY_PROGRAM) is None:
        message = (
            f"the media relay needs coturn: {RELAY_PROGRAM} is not on the path "
            "(install the coturn package, with its system unit masked)"
        )
        raise SystemExit(message)
    if not (arguments.package / "index.js").is_file():
        message = (
            "the browser package is not built: run `pnpm run build` in packages/browser"
        )
        raise SystemExit(message)
    if arguments.look_image is None:
        return audio, None
    arguments.look_image = arguments.look_image.resolve()
    return audio, checked_look_image(arguments.look_image)


def checked_relay_port(fragment: Path) -> int:
    """The relay's port the group's starter left for this process, or one line."""
    text = relay_port_file(fragment).read_text()
    port = int(text) if text.isascii() and text.isdecimal() else 0
    if not MIN_RELAY_PORT <= port <= MAX_RELAY_PORT:
        message = (
            f"the relay port file holds {text[:20]!r}, not a decimal port from "
            f"{MIN_RELAY_PORT} to {MAX_RELAY_PORT}"
        )
        raise SystemExit(message)
    return port


def _child(arguments: argparse.Namespace) -> int:
    """Run the relay, the service and the page where `probe-run` started them."""
    identity_directory = begun_child(arguments.fragment)
    audio, look_image = _checked(arguments)
    relay_port = checked_relay_port(arguments.fragment)
    with (
        running_relay(relay_port, arguments.fragment.parent) as ice,
        throwaway_identity(
            identity_directory, HOST, look_image, looks=LOOK_NAMES[:1]
        ) as identity,
        running_service(
            ServiceStart(
                identity=identity,
                log=arguments.log,
                max_lag_ms=MAX_LAG_MS,
                compiler_home=compiler_home(arguments.fragment.parent),
                service_started_file=service_started_file(arguments.fragment),
                provider=_provider_of(arguments),
            )
        ) as service,
    ):
        ended = STOP.run_until_stopped(
            _show(service, identity, audio, arguments, ice), service.stop
        )
    print(f"ended: {ended.reason}")
    return 1 if ended.failed else 0


def _under_probe_run(
    arguments: argparse.Namespace,
    fragment: Path,
    supervision: Supervision,
) -> int | None:
    """Run the child under `probe-run`; its status, none when it did not start.

    A child that never began, with no stop to explain it and a status `probe-run` does
    not end with by itself before the start, was refused by `probe-run`, most likely
    because another process took a forwarded port since it was picked. That is reported
    and not retried.
    """
    page_port, relay_port = free_loopback_ports(2)
    relay_port_file(fragment).write_text(str(relay_port))
    options = [
        "--log",
        str(arguments.log),
        "--fragment",
        str(fragment),
        "--idle-seconds",
        str(arguments.idle_seconds),
        "--package",
        str(arguments.package),
        "--port",
        str(page_port),
        "--audio",
        *map(str, arguments.audio),
        *(["--look-image", str(arguments.look_image)] if arguments.look_image else []),
        *(["--dry-run"] if arguments.dry_run else []),
    ]
    status = started_under_probe_run(
        GroupScript(Path(__file__).resolve(), options),
        GROUP_NAME,
        fragment,
        supervision,
        (page_port, relay_port),
    ).status
    if status not in {0, None, *PROBE_RUN_UNSTARTED_STATUSES} and not (
        child_began(fragment) or supervision.stops.recorded
    ):
        named, holder = _unforwardable(page_port, relay_port)
        print(
            f"probe-run could not forward {named} "
            f"(status {status}); another process may hold {holder}",
            file=sys.stderr,
        )
    return status


def _bindable(port: int) -> bool:
    """Whether nothing holds `port` on the loopback now."""
    try:
        socket.create_server((HOST, port)).close()
    except OSError:
        return False
    return True


def _unforwardable(page_port: int, relay_port: int) -> tuple[str, str]:
    """The forwarded port that cannot be bound now, or both when neither is told."""
    page = f"the page's port {page_port}"
    relay = f"the relay's port {relay_port}"
    return {
        (False, True): (page, "it"),
        (True, False): (relay, "it"),
    }.get((_bindable(page_port), _bindable(relay_port)), (f"{page} or {relay}", "one"))


def _report_stop(line: str) -> None:
    """Write the line of a stop that ends the group to standard error."""
    print(line, file=sys.stderr)


def main(argv: Sequence[str] | None = None, control: ProcessControl = KERNEL) -> int:
    """Serve the page until it ends; non-zero when the card or the service failed."""
    given = sys.argv[1:] if argv is None else argv
    in_group = os.environ.get(CHILD_MARKER) == GROUP_NAME
    arguments = _arguments(child_arguments(given) if in_group else given)
    if in_group:
        return _child(arguments)
    _checked(arguments)
    if not arguments.dry_run:
        _card_environment()
    become_subreaper(control)
    stops = Stops()
    for stopping in STOP_SIGNALS:
        signal.signal(stopping, stops.record)
    watch = (
        None
        if arguments.dry_run
        else GroupWatch(read_card_memory, CARD_MEMORY_MB, int(FREE_MEMORY_LINE.limit))
    )
    with tempfile.TemporaryDirectory(prefix="watch-live-") as scratch:
        compiler_home(Path(scratch)).mkdir()
        # Only its name is used: the files beside it are the service-started file, the
        # identity directory and the relay's port file, which the parent writes.
        fragment = Path(scratch) / "watch.json"
        status = _under_probe_run(
            arguments, fragment, Supervision(stops, control, watch, _report_stop)
        )
        kill = ended_below(control, watch)
    return _outcome(status, kill_failed=kill.failed, stops=stops, watch=watch)


def _outcome(
    status: int | None, *, kill_failed: bool, stops: Stops, watch: GroupWatch | None
) -> int:
    """The command's status once the child is gone and what was left is killed."""
    if kill_failed:
        message = "a process below the command was not ended"
        raise SystemExit(message)
    if watch is not None and watch.stop is not None:
        return 1
    if (interrupt := stops.to_act_on) is not None:
        print(f"stopped by {signal.Signals(interrupt).name}")
        return 0
    if status == CAP_STATUS:
        print("ended at the cap")
        return 0
    return 0 if status == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
