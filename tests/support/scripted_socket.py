"""A client socket that plays a script, read at once rather than over time.

A step of the script that is a coroutine function runs before the next message is
handed out, so a test can wait for the session or move its clock in between.
A server event can be held until the client event that must overtake it is handed out.
"""

from __future__ import annotations

import asyncio
import json
from collections import deque
from typing import TYPE_CHECKING

from video_client.session_wire import (
    OutputAudioBufferStarted,
    OutputAudioBufferStopped,
    parse_server_event,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from starlette.types import Message

    from video_client.session_wire import ServerEvent

type Step = Callable[[ScriptedSocket], Awaitable[None]]


class ScriptedSocket:
    """Hands the session its `script`, then stays until the sentences have stopped."""

    def __init__(
        self, script: Sequence[Mapping[str, object] | bytes | Step], sentences: int
    ) -> None:
        """Take the client events, audio and steps to play, in order, of `sentences`."""
        self.sent: list[ServerEvent] = []
        self.close_code: int | None = None
        self.started = asyncio.Event()
        self.held = asyncio.Event()
        self._script = deque(script)
        self._sentences_left = sentences
        self._all_stopped = asyncio.Event()
        self._holds: dict[type[ServerEvent], str] = {}
        self._handed_out: dict[str, asyncio.Event] = {}
        if not sentences:
            self._all_stopped.set()

    def hold(self, event: type[ServerEvent], *, until_received: str) -> None:
        """Hold a server `event` back until a client event of that type is read.

        `held` is set once one waits. The client event is handed out first, so the
        session has taken it up when the held event arrives.
        """
        self._holds[event] = until_received
        self._handed_out[until_received] = asyncio.Event()

    async def accept(self) -> None:
        """Take the upgrade."""

    async def receive(self) -> Message:
        """The next scripted message, which waits only for the steps before it."""
        while self._script and callable(step := self._script[0]):
            self._script.popleft()
            await step(self)
        if not self._script:
            await self._all_stopped.wait()
            return {"type": "websocket.disconnect"}
        event = self._script.popleft()
        if isinstance(event, bytes):
            return {"type": "websocket.receive", "bytes": event}
        assert not callable(event), "the steps before it have run"
        if (gate := self._handed_out.get(str(event.get("type")))) is not None:
            gate.set()
        return {"type": "websocket.receive", "text": json.dumps(event)}

    async def send_text(self, text: str) -> None:
        """Keep the server event that arrives."""
        event = parse_server_event(text)
        if (awaited := self._holds.get(type(event))) is not None:
            self.held.set()
            await self._handed_out[awaited].wait()
        self.sent.append(event)
        if isinstance(event, OutputAudioBufferStarted):
            self.started.set()
        if isinstance(event, OutputAudioBufferStopped):
            self._sentences_left -= 1
            if not self._sentences_left:
                self._all_stopped.set()

    async def close(self, code: int) -> None:
        """Note the close."""
        self.close_code = code
