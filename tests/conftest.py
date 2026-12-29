"""The look source and the service the tests share."""

from __future__ import annotations

import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from video_provider_fake import FakeProvider

from support.clock_support import ClockedLoop
from support.identity_support import KeySet, callers_over, write_caller_config
from support.look_server import LookServer, hosted_picture, look_server
from support.runtime_support import (
    CARD_MEMORY_MB,
    MAX_BYTES,
    MAX_PIXELS,
    BuildRuntime,
    session_terms,
)
from support.service_support import free_port
from support.viewer_support import Service, run_live
from support.worker_support import CALL_SECONDS, install_worker, is_gone
from video_service.app import create_app
from video_service.looks import LookLimits, LookSource
from video_service.provider_process import (
    ProcessBounds,
    ProcessProvider,
    ProviderLaunch,
)
from video_service.providers import ProviderName, worker_executable
from video_service.runtime import ProviderSeat, Runtime, SessionTerms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator, Mapping
    from pathlib import Path

    from video_provider_contract import Provider

    from support.worker_support import MakeProvider


LIVE_WITHIN_SECONDS = 90.0


@pytest.fixture
def source() -> Iterator[LookServer]:
    """A look source that serves what a test puts into it."""
    with look_server() as served:
        yield served


@pytest.fixture
def build_runtime(source: LookServer) -> BuildRuntime:
    """Compose a runtime over the look source, which it allows unless told otherwise."""

    def build(
        looks: Mapping[str, LookSource],
        *,
        provider: Provider | None = None,
        provider_failed: Callable[[], bool] = lambda: False,
        sources: tuple[str, ...] | None = None,
        terms: SessionTerms | None = None,
    ) -> Runtime:
        return Runtime(
            seat=ProviderSeat(
                name=ProviderName.FAKE,
                provider=provider or FakeProvider(),
                failed=provider_failed,
            ),
            looks=looks,
            limits=LookLimits(
                sources=(source.base_url,) if sources is None else sources,
                max_bytes=MAX_BYTES,
                max_pixels=MAX_PIXELS,
            ),
            terms=session_terms() if terms is None else terms,
            memory_probe=lambda: CARD_MEMORY_MB,
        )

    return build


@pytest.fixture
def live(source: LookServer, build_runtime: BuildRuntime) -> Callable[..., None]:
    """Run a scenario against the service served the way the process serves it."""

    def run(
        scenario: Callable[[Service], Awaitable[None]],
        *,
        provider: Provider | None = None,
        provider_failed: Callable[[], bool] = lambda: False,
        terms: SessionTerms | None = None,
    ) -> None:
        runtime = build_runtime(
            {"mozart": hosted_picture(source)},
            provider=provider,
            provider_failed=provider_failed,
            terms=terms,
        )
        asyncio.run(asyncio.wait_for(run_live(runtime, scenario), LIVE_WITHIN_SECONDS))

    return run


@pytest.fixture
def live_in_browser(
    live: Callable[..., None], make_provider: MakeProvider
) -> Callable[..., None]:
    """Run a scenario as `live` does, on a thread of its own, over the fake child.

    aioice binds the lock of its mDNS resolver to the first event loop that contends
    for it, on that thread, and Chromium's candidates are mDNS names; a thread for
    each scenario keeps the next scenario's loop clear of the last one's.
    """

    def run(
        scenario: Callable[[Service], Awaitable[None]],
        terms: SessionTerms | None = None,
    ) -> None:
        provider = make_provider()
        with ThreadPoolExecutor(max_workers=1) as thread:
            thread.submit(
                live,
                scenario,
                provider=provider,
                provider_failed=lambda: provider.failed,
                terms=terms,
            ).result()

    return run


@pytest.fixture
def process_port(
    source: LookServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> int:
    """The environment of a service process that shows `mozart`; the port it takes."""
    shown = hosted_picture(source)
    looks_file = tmp_path / "looks.toml"
    looks_file.write_text(
        f'[mozart]\nurl = "{shown.url}"\nsha256 = "{shown.sha256}"\n', encoding="utf-8"
    )
    port = free_port()
    monkeypatch.setenv("VIDEO_PROVIDER", "fake")
    monkeypatch.setenv("VIDEO_CONFIG_FILE", str(write_caller_config(tmp_path)))
    monkeypatch.setenv("VIDEO_PORT", str(port))
    monkeypatch.setenv("VIDEO_LOOKS_FILE", str(looks_file))
    monkeypatch.setenv("VIDEO_LOOK_SOURCES", json.dumps([source.base_url]))
    return port


@pytest.fixture
def key_set() -> KeySet:
    """The issuer's key-set endpoint, which a test can take down."""
    return KeySet()


@pytest.fixture
def wire(key_set: KeySet) -> Iterator[Callable[[Runtime], TestClient]]:
    """The HTTP and WebSocket boundary of a runtime, on one event loop per client."""
    with ExitStack() as clients:
        yield lambda runtime: clients.enter_context(
            TestClient(
                create_app(runtime, callers_over(key_set)),
                backend_options={"loop_factory": ClockedLoop},
            )
        )


@pytest.fixture
def started(source: LookServer, build_runtime: BuildRuntime) -> Callable[..., Runtime]:
    """Compose a runtime offering the look `mozart` and run its start."""

    def start(
        provider: Provider | None = None, terms: SessionTerms | None = None
    ) -> Runtime:
        runtime = build_runtime(
            {"mozart": hosted_picture(source)}, provider=provider, terms=terms
        )
        runtime.load()
        return runtime

    return start


@pytest.fixture
def provider() -> FakeProvider:
    """The provider a `client` runs over."""
    return FakeProvider()


@pytest.fixture
def client(
    provider: FakeProvider,
    started: Callable[..., Runtime],
    wire: Callable[[Runtime], TestClient],
) -> TestClient:
    """A client of the started service over `provider`."""
    return wire(started(provider))


@pytest.fixture
def stub_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The pid file and the pipe a scripted worker reports through; the pid file."""
    pidfile = tmp_path / "worker.pid"
    fifo = tmp_path / "worker.fifo"
    os.mkfifo(fifo)
    monkeypatch.setenv("STUB_PIDFILE", str(pidfile))
    monkeypatch.setenv("STUB_FIFO", str(fifo))
    return pidfile


@pytest.fixture
def make_provider(stub_environment: Path, tmp_path: Path) -> Iterator[MakeProvider]:
    """Build a provider; at the end each is closed and no worker of it is left."""
    made: list[ProcessProvider] = []

    def build(
        body: str | None = None,
        bounds: ProcessBounds | None = None,
        call_seconds: float = CALL_SECONDS,
        card_memory_mb: int | None = None,
        max_image_pixels: int = 1_000_000,
    ) -> ProcessProvider:
        executable = (
            worker_executable(ProviderName.FAKE, None)
            if body is None
            else install_worker(tmp_path / "root", body)
        )
        provider = ProcessProvider(
            ProviderLaunch(
                executable=executable,
                max_image_pixels=max_image_pixels,
                card_memory_mb=card_memory_mb,
            ),
            bounds or ProcessBounds(),
            call_seconds,
        )
        made.append(provider)
        return provider

    yield build
    for provider in made:
        provider.close()
    if stub_environment.exists():
        assert is_gone(int(stub_environment.read_text(encoding="utf-8")))
