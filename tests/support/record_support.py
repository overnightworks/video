"""The card proof's record as a test reads it back: the shape of its cells and services.

A key stands for every figure a test reads; a run that holds no such figure fails the
read.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, Protocol, TypedDict, overload

if TYPE_CHECKING:
    from collections.abc import ItemsView, Iterator, KeysView, ValuesView

    from card_record import MemoryFigure


class Reading[Value](TypedDict):
    """A figure whose value is a `Value`, with what judged it or why it has none."""

    value: Value
    verdict: str
    reason: str
    line: str


class Sentence(TypedDict):
    """A spoken sentence's figures: what the service's line says, against the audio."""

    sentence: str
    first_output_ms: Reading[float]
    frame_count: Reading[float]
    frames_the_audio_needs: Reading[float]
    late_frame_count: Reading[float]
    outcome: Reading[str]


class SentencesCell(TypedDict):
    """The `sentences` cell."""

    sentences: list[Sentence]


class ClearCell(TypedDict):
    """The `clear` cell: a clear inside a sentence."""

    clear_to_confirmation_ms: Reading[float]
    clear_to_last_loud_frame_ms: Reading[float]
    outcome: Reading[str]


class LookSession(TypedDict):
    """One look's session of the `looks` cell."""

    look: str
    frame_count: Reading[float]


class Swept(TypedDict):
    """What one value of the lag sweep came to."""

    max_lag_ms: Reading[float]
    starved: Reading[bool]
    sentences: list[Sentence]


class LagCell(TypedDict):
    """The `lag` cell: each swept value and what the sweep is for."""

    values: list[Swept]
    smallest_without_starvation_ms: Reading[float]
    largest_starved_ms: Reading[float]


class FrameSize(TypedDict):
    """The size of the frames a viewer received."""

    width: int


class ViewerFigures(TypedDict):
    """What one viewer received."""

    frames_per_second_between_sentences: Reading[float]
    frames_per_second_in_sentence: Reading[float]
    loud_audio_frames_between_sentences: Reading[float]
    longest_video_timestamp_gap_ms: Reading[float]
    frame_size: Reading[FrameSize]


class ViewerCores(TypedDict):
    """The service's CPU cores beside one viewer."""

    one_viewer: Reading[float]


class ViewerFiles(TypedDict):
    """The files the `viewer` cell wrote."""

    video: Reading[str]
    sheets: Reading[list[str]]


class ViewerCell(TypedDict):
    """The `viewer` cell."""

    viewer: ViewerFigures
    service_cpu_cores: ViewerCores
    files: ViewerFiles


class ViewersCores(TypedDict):
    """The service's CPU cores beside no viewer and five."""

    no_viewers: Reading[float]
    five_viewers: Reading[float]


class ViewersCell(TypedDict):
    """The five viewers' figures, or only the `reason` when nothing measured them."""

    reason: str
    viewers: list[ViewerFigures]
    service_cpu_cores: ViewersCores
    encoders_cores: Reading[float]


class HoldCell(TypedDict):
    """The `hold` cell."""

    cpus: Reading[list[int]]
    busy_workers_per_cpu: Reading[float]
    max_idle_call_ms: Reading[float]
    ended_by: Reading[str]
    service_cpu_seconds: Reading[float]
    provider_cpu_seconds: Reading[float]


class VoiceDocument(TypedDict):
    """What the voice command printed, of which the record holds the whole."""

    route: str
    final_routes: dict[str, str]
    met: bool


class VoiceCell(TypedDict):
    """The `voice` cell."""

    voice_exit_status: Reading[int]
    voice_document: Reading[VoiceDocument]
    rendered_seconds: Reading[float]
    fps: Reading[float]
    voice_log: Reading[str]


class Cells(TypedDict):
    """Each cell by its name."""

    sentences: SentencesCell
    clear: ClearCell
    looks: list[LookSession]
    lag: LagCell
    viewer: ViewerCell
    viewers: ViewersCell
    hold: HoldCell
    voice: VoiceCell


class Step(TypedDict):
    """The provider's load as the service logged it."""

    outcome: Reading[str]
    reason: Reading[str]
    duration_ms: Reading[float]


class LookPreparation(Step):
    """One look's preparation as the service logged it."""

    look: Reading[str]


class MemoryStop(TypedDict):
    """Why the top ended a group for memory."""

    reason: str
    refused: bool
    free_mb: Reading[float]
    floor_mb: Reading[float]
    seconds_to_no_process_left: Reading[float]


type NumberKey = (
    MemoryFigure
    | Literal[
        "card_free_least_mb",
        "max_lag_ms",
        "compiler_home_at_start",
        "start_to_ready_ms",
        "stop_to_exit_ms",
        "processes_left_after_stop",
        "processes_alive_after_kill",
    ]
)


class ServiceEntry(Protocol):
    """A service's entry: each key with what it names."""

    @overload
    def __getitem__(self, key: Literal["provider_load"]) -> Step: ...

    @overload
    def __getitem__(
        self, key: Literal["look_preparations"]
    ) -> list[LookPreparation]: ...

    @overload
    def __getitem__(self, key: Literal["memory_stop"]) -> MemoryStop: ...

    @overload
    def __getitem__(self, key: Literal["log"]) -> Reading[str]: ...

    @overload
    def __getitem__(self, key: NumberKey) -> Reading[float]: ...

    def __contains__(self, key: object) -> bool:
        """Whether the entry names `key`."""
        ...

    def __iter__(self) -> Iterator[str]:
        """The entry's keys in order."""
        ...

    def keys(self) -> KeysView[str]:
        """The entry's keys."""
        ...

    def items(self) -> ItemsView[str, object]:
        """Each key with what it names."""
        ...

    def values(self) -> ValuesView[object]:
        """What the keys name."""
        ...


class Record(TypedDict):
    """The whole record a run wrote."""

    mode: str
    cells: Cells
    services: dict[str, ServiceEntry]
