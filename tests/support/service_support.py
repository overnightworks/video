"""A service started the way the process starts it: `serve` on a free loopback port."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
from typing import TYPE_CHECKING, Final

from websockets.asyncio.client import connect

from support.identity_support import callers_over, valid_headers
from support.session_support import pcm, sentence_events, session_url, update_event
from video_client.health import fetch_health
from video_client.wire import Health
from video_service.__main__ import serve

if TYPE_CHECKING:
    from websockets.asyncio.client import ClientConnection

    from support.identity_support import KeySet
    from video_service.config import Settings
    from video_service.runtime import Runtime

READY_WITHIN_SECONDS: Final = 20.0


def free_port() -> int:
    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        return bound.getsockname()[1]


def base_url_of(port: int) -> str:
    return f"http://127.0.0.1:{port}"


def health_of(base_url: str) -> Health | None:
    """The service's health at `base_url`, or None when it does not answer one."""
    outcome = fetch_health(base_url, deadline_seconds=2, cap_bytes=65536)
    return outcome if isinstance(outcome, Health) else None


async def connect_and_update(url: str) -> ClientConnection:
    """Connect to `url`, take the first event and send the session's update."""
    session = await connect(url, additional_headers=valid_headers())
    await session.recv()
    await session.send(json.dumps(update_event()))
    return session


async def open_session(url: str) -> ClientConnection:
    """Connect to `url` and return once the update is answered."""
    session = await connect_and_update(url)
    await session.recv()
    return session


async def speak(session: ClientConnection, sentence: str, milliseconds: int) -> None:
    """Send a sentence's start, its audio and its end."""
    start, end = sentence_events(sentence)
    await session.send(json.dumps(start))
    await session.send(pcm(milliseconds))
    await session.send(json.dumps(end))


def logged_field(record: logging.LogRecord, name: str) -> object:
    """The field `name` a log call put on `record` through its `extra`."""
    return vars(record)[name]


class ReadyAnnouncement(logging.Handler):
    """Sets an event when the service logs `process.ready`, which follows the load."""

    def __init__(self) -> None:
        """Wait for the line."""
        super().__init__(logging.INFO)
        self.announced = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        """Note the line when it is the start's end."""
        if record.getMessage() == "process.ready":
            self.announced.set()


async def start_service(
    runtime: Runtime,
    settings: Settings,
    stop: asyncio.Event,
    key_set: KeySet | None = None,
) -> tuple[asyncio.Task[int], str]:
    """Start `serve` on a free port and return its task and its session URL."""
    ready = ReadyAnnouncement()
    logger = logging.getLogger("video_service.__main__")
    logger.addHandler(ready)
    logger.setLevel(logging.INFO)
    task = asyncio.create_task(serve(settings, runtime, callers_over(key_set), stop))
    try:
        assert await asyncio.to_thread(ready.announced.wait, READY_WITHIN_SECONDS)
    finally:
        logger.removeHandler(ready)
        logger.setLevel(logging.NOTSET)
    return task, f"ws://127.0.0.1:{settings.port}{session_url()}"
