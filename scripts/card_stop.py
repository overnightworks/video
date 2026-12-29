"""The stop of the group's process: a signal records it, the group ends on the record.

A handler that raised, waited or took a lock would run inside whatever the stopped
code was doing, in the middle of a lock the handler's own work needs. The handler
only records; the waits and the async drive read the record and end through their
ordinary `finally` chain. A teardown that still overruns leaves every stack in the
log before `probe-run` kills the group's process.
"""

from __future__ import annotations

import asyncio
import faulthandler
import os
import signal
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Generator
    from typing import IO

STOP_SIGNALS: Final = (signal.SIGINT, signal.SIGTERM)
SIGNAL_EXIT_BASE: Final = 128
# How long `probe-run` leaves the group's process after a stop before it kills it.
KILL_GRACE_SECONDS: Final = 30
# Early enough that the stacks are written before the kill.
STACKS_AFTER_STOP_SECONDS: Final = KILL_GRACE_SECONDS - 5


class GroupStop:
    """The first stop the group's process has seen."""

    # Set by `stacks_into`, which every stop happens inside.
    _stacks_to: IO[bytes]

    def __init__(self) -> None:
        """Start with no stop."""
        self.signum = 0
        self._armed = False

    def record(self, signum: int, _frame: object = None) -> None:
        """Remember the first stop. It never raises, waits or takes a lock."""
        if not self.signum:
            self.signum = signum

    @property
    def recorded(self) -> bool:
        """Whether a stop has arrived; its signal is the `signum`, else 0."""
        return bool(self.signum)

    def wait(self, seconds: float) -> bool:
        """Wait `seconds`; whether a stop is recorded by then.

        A flag the handler sets and the wait reads, not a `threading.Event`: its lock
        could be held by the very code the signal interrupted.
        """
        time.sleep(seconds)
        return self.recorded

    def arm_stacks(self) -> None:
        """Arm, once, the dump of every stack should the teardown overrun the grace.

        The dump goes to a duplicate of the log's descriptor that stays open for the
        rest of the process, so the interpreter's shutdown, which joins threads that
        are no daemons, is covered after the log's block ended.
        """
        if not self._armed:
            self._armed = True
            target = os.dup(self._stacks_to.fileno())
            faulthandler.dump_traceback_later(STACKS_AFTER_STOP_SECONDS, file=target)

    def ending(self) -> SystemExit:
        """The exit that ends the group on the recorded stop, as a signal's status."""
        self.arm_stacks()
        return SystemExit(SIGNAL_EXIT_BASE + self.signum)

    @contextmanager
    def stacks_into(self, file: IO[bytes]) -> Generator[None]:
        """Dump the stacks into `file` once a stop is recorded, past the block's end."""
        self._stacks_to = file
        try:
            yield
        finally:
            if self.recorded:
                self.arm_stacks()

    async def _until_stopped[Result](
        self,
        work: Coroutine[object, object, Result],
        on_stop: Callable[[], bool | None],
    ) -> Result:
        loop = asyncio.get_running_loop()
        task = loop.create_task(work)

        def end(signum: int) -> None:
            if task.cancelling():
                return
            self.record(signum)
            self.arm_stacks()
            on_stop()
            task.cancel()

        before = [signal.getsignal(stopping) for stopping in STOP_SIGNALS]
        for stopping in STOP_SIGNALS:
            loop.add_signal_handler(stopping, end, stopping)
        try:
            if self.recorded:
                end(self.signum)
            return await task
        finally:
            # Narrows the window in which a stop would end the process by the default
            # action, between the loop's handler going and the record's coming back:
            # the mask holds only this thread. A stop delivered to another thread, the
            # loop's executor or aiortc's, in that window still ends the process with
            # no teardown; the service then ends by its parent-death signal and the
            # group's fragment is not written.
            masked = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
            for stopping, handler in zip(STOP_SIGNALS, before, strict=True):
                loop.remove_signal_handler(stopping)
                signal.signal(stopping, handler)
            signal.pthread_sigmask(signal.SIG_SETMASK, masked)

    def run_until_stopped[Result](
        self,
        work: Coroutine[object, object, Result],
        on_stop: Callable[[], bool | None],
    ) -> Result:
        """Run `work` in an event loop of its own; a stop cancels it and ends the group.

        The stop first calls `on_stop`, which ends what the drive's teardown would wait
        on, the service whose connections it closes, and then cancels `work`, so its
        `finally` blocks run in the loop. The handlers the loop took are the caller's
        again when the run ends.
        """
        with asyncio.Runner() as runner:
            try:
                return runner.run(self._until_stopped(work, on_stop))
            except asyncio.CancelledError:
                # Only a recorded stop cancels `work`.
                raise self.ending() from None


STOP: Final = GroupStop()
