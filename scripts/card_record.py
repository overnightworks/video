"""The card proof's record: its shape, the lines it is judged against and the verdicts.

Every figure is a JSON object. A measured figure holds its `value`; one judged against
a line adds the line's text and a verdict. A figure nothing measured holds only
`verdict` `not_measured` and the `reason`. The record is closed: no member is left out
or holds a bare null.
"""

from __future__ import annotations

import operator
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, TypedDict, cast

from logline import Outcome

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence
    from pathlib import Path

    from card_drive import Service

# What JSON can hold, which is all the record, a fragment and a log line are made of.
type Json = str | int | float | Sequence[Json] | Mapping[str, Json] | None
type JsonObject = dict[str, Json]
type Figure = JsonObject


class _Starved(TypedDict, total=False):
    """Whether a swept value starved: the figure's value, or why it has none."""

    value: bool
    reason: str


def present[Value](value: Value | None) -> Value:
    """`value` where the types allow none and the run cannot give one."""
    (found,) = (each for each in (value,) if each is not None)
    return found


class Verdict(StrEnum):
    """What a figure came to against its line."""

    MET = "met"
    MISSED = "missed"
    NOT_MEASURED = "not_measured"


class Reason(StrEnum):
    """Why a figure was not measured: the proof ended before it or it had no subject."""

    CELL_FAILED = "cell_failed"
    GROUP_ENDED = "group_ended"
    EARLIER_GROUP_FAILED = "earlier_group_failed"
    NO_FRAGMENT = "no_fragment"
    EXITED_BEFORE_STOP = "exited_before_stop"
    KILL_FAILED = "kill_failed"
    MEMORY_REFUSED = "memory_refused"
    WATCHDOG_BREACH = "watchdog_breach"
    SAMPLE_FAILED = "sample_failed"
    NO_CARD = "no_card"
    NO_LOUD_AUDIO_BEFORE_CLEAR = "no_loud_audio_before_clear"
    PROVIDER_NOT_LOADED = "provider_not_loaded"
    LOOK_NOT_PREPARED = "look_not_prepared"
    NO_VALUE_STARVED = "no_value_starved"
    LARGEST_VALUE_STARVED = "largest_value_starved"
    VOICE_EXITED_BEFORE_SIGNAL = "voice_exited_before_signal"
    VOICE_GAVE_UP_WAITING = "voice_gave_up_waiting"
    VOICE_FAILED = "voice_failed"
    SESSION_ENDED_BEFORE_VOICE = "session_ended_before_voice"


class NotMeasuredError(Exception):
    """A cell that cannot be measured, with the reason its record entry gives."""

    def __init__(self, reason: Reason, message: str) -> None:
        """Hold `reason` for the record and `message`, the one line the run prints."""
        super().__init__(message)
        self.reason = reason


class CompilerHome(StrEnum):
    """What the compilers' home held just before a group's service started."""

    EMPTY = "empty"
    FILLED = "filled"


class StopReason(StrEnum):
    """Why the top ended a group for memory; a code set apart from `Reason`."""

    SHORT_FOR_CAP = "short_for_cap"
    BELOW_FLOOR = "below_floor"
    SAMPLE_FAILED = "sample_failed"
    WATCHDOG_FAILED = "watchdog_failed"


@dataclass(frozen=True)
class Line:
    """A limit a figure is judged against, with the text the record shows."""

    text: str
    limit: float
    compare: Callable[[float, float], bool]

    def verdict(self, value: float) -> Verdict:
        """Whether `value` is within the limit."""
        return Verdict.MET if self.compare(value, self.limit) else Verdict.MISSED


# Each line is a budget row the card proof confirms: the record meets it or names
# the miss.
FIRST_OUTPUT_LINE: Final = Line(
    "first PCM byte to first frame out at most 1000 ms", 1000, operator.le
)
CLEAR_TO_SILENCE_LINE: Final = Line(
    "clear to the last loud audio frame at the peer at most 500 ms", 500, operator.le
)
FRAMES_PER_SECOND_LINE: Final = Line(
    "steady state at least 25 frames per second, no starved session", 25, operator.ge
)
START_TO_READY_LINE: Final = Line(
    "start to ready, every look prepared, at most 300000 ms", 300_000, operator.le
)
ENCODER_CORES_LINE: Final = Line(
    "the service's CPU at five viewers beyond none at most 2 cores", 2, operator.le
)
# The voice's lines in the units of speech's command, which judges them on the loaded
# half by the slowest warm run; the final holds on each route named.
VOICE_ROUTE: Final = "both"
VOICE_LINES: Final = MappingProxyType(
    {"--first-audio-max": 0.1, "--rtf-max": 0.5, "--final-max": 1.5}
)
# In MiB, the unit `nvidia-smi` reports; the limit is also the floor's default.
FREE_MEMORY_LINE: Final = Line(
    "free card memory at least 1024 MiB at the peak", 1024, operator.ge
)

# What the top counts below itself at a group's end: before and after its kill. The
# first is above 0 only for a group the top ends while it runs, for the card's memory:
# a group that ends by itself takes every process of its namespace with it.
KILL_FIGURES: Final = ("processes_left_after_stop", "processes_alive_after_kill")


class MemoryFigure(StrEnum):
    """What the top's samples say of one group, in MiB."""

    USED_BEFORE = "card_used_before_mb"
    FREE_LEAST = "card_free_least_mb"
    USED_MOST = "card_used_most_mb"
    USED_AFTER = "card_used_after_mb"
    USED_AFTER_MINUS_BEFORE = "card_used_after_minus_before_mb"
    USED_BEYOND_CAP = "card_used_beyond_cap_mb"
    FLOOR = "card_floor_mb"


MEMORY_FIGURES: Final = tuple(MemoryFigure)


class LagFigure(StrEnum):
    """What the lag sweep concludes, in ms."""

    SMALLEST_WITHOUT_STARVATION = "smallest_without_starvation_ms"
    LARGEST_STARVED = "largest_starved_ms"


# Only a group the top ended for memory has this entry.
MEMORY_STOP: Final = "memory_stop"
# What a service's entry in the record names, in its order.
SERVICE_FIGURES: Final = (
    "max_lag_ms",
    "compiler_home_at_start",
    "start_to_ready_ms",
    "provider_load",
    "look_preparations",
    "stop_to_exit_ms",
    *KILL_FIGURES,
    *MEMORY_FIGURES,
    "log",
)


def beside(record: Path, suffix: str) -> Path:
    """A path beside `record`, named after it."""
    return record.with_name(f"{record.stem}.{suffix}")


def value_of(value: Json) -> Figure:
    """A figure with no line to judge it by."""
    return {"value": value}


def not_measured(reason: str, line: Line | None = None) -> Figure:
    """A figure nothing measured, with why."""
    figure: Figure = {"verdict": Verdict.NOT_MEASURED, "reason": reason}
    return figure if line is None else {"line": line.text, **figure}


def judged(value: float, line: Line, *, dry_run: bool) -> Figure:
    """`value` against `line`; a run with no card gives the value, no verdict."""
    if dry_run:
        return value_of(value) | not_measured(Reason.NO_CARD, line)
    return value_of(value) | {"line": line.text, "verdict": line.verdict(value)}


def closed_record(
    *, dry_run: bool, cells: Mapping[str, Json], services: Mapping[str, Json]
) -> JsonObject:
    """The whole record: the cells run and each service's start and stop."""
    return {
        "mode": "dry-run" if dry_run else "card",
        "cells": cells,
        "services": services,
    }


def completed_cells(
    names: Sequence[str],
    cells: Mapping[str, Json],
    reason: Reason,
    *,
    replacing: Collection[Reason] = (),
) -> JsonObject:
    """Every cell of `names`: its figures in `cells`, or not measured for `reason`.

    A cell `cells` holds as not measured for a reason in `replacing` counts as missing.
    """
    return {
        name: (
            not_measured(reason)
            if _not_measured_for(cells.get(name), replacing)
            else cells[name]
        )
        for name in names
    }


def _not_measured_for(figure: Json, reasons: Collection[Reason]) -> bool:
    """Whether `figure` is missing, or not measured for one of `reasons`."""
    return figure is None or (
        isinstance(figure, dict)
        and figure.get("verdict") == Verdict.NOT_MEASURED
        and figure.get("reason") in reasons
    )


def completed_service(figures: Mapping[str, Json], reason: Reason) -> JsonObject:
    """A service's every figure: those in `figures`, the rest not measured for `reason`.

    No figure in `figures` is dropped, so one the proof adds without naming it in
    `SERVICE_FIGURES` shows in the record, where a finished group's keys are checked.
    """
    return {name: not_measured(reason) for name in SERVICE_FIGURES} | dict(figures)


def step_figures(line: Mapping[str, Json]) -> JsonObject:
    """A load or preparation as the service logged it: outcome, reason, duration."""
    return {
        name: value_of(line[name])
        for name in ("outcome", "reason", "duration_ms")
        if name in line
    }


def service_figures(
    service: Service,
    log: Path,
    max_lag_ms: int,
    *,
    dry_run: bool,
) -> JsonObject:
    """The service's lag, start, load and preparations; its stop comes once it ends.

    A service whose load or preparation failed has no verdict on its start.
    """
    failure = failed_load(service)
    start = judged(service.start_to_ready_ms, START_TO_READY_LINE, dry_run=dry_run)
    return {
        "max_lag_ms": value_of(max_lag_ms),
        "start_to_ready_ms": (
            start if failure is None else start | not_measured(failure[0])
        ),
        "provider_load": step_figures(service.lines("provider_load.ended")[0]),
        "look_preparations": [
            {"look": value_of(line["look"])} | step_figures(line)
            for line in service.lines("look_preparation.ended")
        ],
        "log": value_of(log.name),
    }


def failed_load(service: Service) -> tuple[Reason, str] | None:
    """Why the cells cannot run, and the line that says so, when the load failed.

    A step is failed by its logged outcome; a failed step read after ready carries the
    reason the service logged.
    """
    load = service.lines("provider_load.ended")[0]
    if load["outcome"] == Outcome.FAILED:
        return (
            Reason.PROVIDER_NOT_LOADED,
            f"the provider did not load ({load['reason']})",
        )
    for line in service.lines("look_preparation.ended"):
        if line["outcome"] == Outcome.FAILED:
            return (
                Reason.LOOK_NOT_PREPARED,
                f"the look {line['look']} was not prepared ({line['reason']})",
            )
    return None


def _lag_entry(max_lag_ms: int, cell: Figure) -> JsonObject:
    """One swept value's figures: its cell's, or its cell's reason where it has none."""
    figures: JsonObject = (
        cell if "starved" in cell else {"starved": cell, "sentences": cell}
    )
    return {"max_lag_ms": value_of(max_lag_ms)} | figures


def lag_cell(sweep: Mapping[int, Json]) -> JsonObject:
    """The `lag` cell: each swept value's figures and the two figures the sweep is for.

    `sweep` holds each value's cell as its group left it: its figures, or not
    measured. The smallest value without starvation lies above every value that
    starved. A value with no outcome leaves both figures not measured, for the reason
    of the smallest such value.
    """
    lags = sorted(sweep)
    # A group's fragment holds its lag cell, a JSON object with its figure in it.
    entries = [_lag_entry(lag, cast("Figure", sweep[lag])) for lag in lags]
    outcomes: list[_Starved] = [cast("_Starved", entry["starved"]) for entry in entries]
    figures: JsonObject = {"values": entries}
    if reason := next(
        (outcome["reason"] for outcome in outcomes if "reason" in outcome), None
    ):
        gap = not_measured(reason)
        return figures | {
            LagFigure.SMALLEST_WITHOUT_STARVATION: gap,
            LagFigure.LARGEST_STARVED: gap,
        }
    starved = [
        lag for lag, outcome in zip(lags, outcomes, strict=True) if outcome.get("value")
    ]
    above = [lag for lag in lags if not starved or lag > max(starved)]
    conclusions: JsonObject = {
        LagFigure.SMALLEST_WITHOUT_STARVATION: (
            value_of(above[0]) if above else not_measured(Reason.LARGEST_VALUE_STARVED)
        ),
        LagFigure.LARGEST_STARVED: (
            value_of(max(starved)) if starved else not_measured(Reason.NO_VALUE_STARVED)
        ),
    }
    return figures | conclusions
