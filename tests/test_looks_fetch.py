"""The start checks of a look's image: source, size, digest, format."""

from __future__ import annotations

import logging
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from PIL import Image

from support.images import noisy_picture, picture, webp_claiming_a_canvas
from support.look_server import Redirect, hosted_picture
from support.runtime_support import MAX_BYTES, MAX_PIXELS, ready_looks
from support.service_support import logged_field
from video_service.looks import LookFailure, LookSource

if TYPE_CHECKING:
    from collections.abc import Callable

    from support.look_server import LookServer
    from support.runtime_support import BuildRuntime

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP"])
def test_each_image_format_a_look_may_have_is_ready(
    fmt: str,
    source: LookServer,
    build_runtime: BuildRuntime,
) -> None:
    """CONFIG-5."""
    runtime = build_runtime({"mozart": source.host("face", picture(fmt=fmt).data)})

    runtime.load()

    assert ready_looks(runtime.health()) == {"mozart": True}


def test_the_pixel_cap_holds_above_the_pillow_default(
    source: LookServer, build_runtime: BuildRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CONFIG-5."""
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1)
    runtime = build_runtime({"mozart": hosted_picture(source)})

    runtime.load()

    assert ready_looks(runtime.health()) == {"mozart": True}


def _truncated() -> bytes:
    data = picture().data
    return data[: len(data) // 2]


def _missing(source: LookServer) -> LookSource:
    return LookSource(url=source.url("missing.png"), sha256=picture().sha256)


def _moved_to(source: LookServer, target: LookSource) -> LookSource:
    """A look whose address redirects to `target`."""
    source.redirects["moved.png"] = Redirect(target.url)
    return LookSource(url=source.url("moved.png"), sha256=target.sha256)


def _unreachable(_source: LookServer) -> LookSource:
    return LookSource(url=f"{_NOBODY}a.png", sha256=picture().sha256)


def _over_the_byte_cap(source: LookServer) -> LookSource:
    """A whole, valid picture within the pixel cap that is too many bytes."""
    data = noisy_picture(40, 40).data
    assert len(data) > MAX_BYTES
    return source.host("huge", data)


_NOBODY = "http://127.0.0.1:1/looks/"
_REFUSED_BY_A_CHECK: dict[
    str, tuple[Callable[[LookServer], LookSource], LookFailure]
] = {
    "missing": (_missing, LookFailure.FETCH_FAILED),
    "unreachable": (_unreachable, LookFailure.FETCH_FAILED),
    "over-the-byte-cap": (_over_the_byte_cap, LookFailure.TOO_LARGE),
    "another-digest": (
        lambda source: source.host("other", picture().data, sha256="0" * 64),
        LookFailure.DIGEST_MISMATCH,
    ),
    "not-an-image": (
        lambda source: source.host("text", b"hello"),
        LookFailure.NOT_AN_IMAGE,
    ),
    "truncated": (
        lambda source: source.host("cut", _truncated()),
        LookFailure.NOT_AN_IMAGE,
    ),
    "a-format-no-look-may-have": (
        lambda source: source.host("anim", picture(fmt="GIF").data),
        LookFailure.NOT_AN_IMAGE,
    ),
    "a-lossless-webp-canvas-over-the-pixel-cap": (
        lambda source: source.host(
            "canvas", webp_claiming_a_canvas(16383, 16383, extended=False)
        ),
        LookFailure.TOO_MANY_PIXELS,
    ),
    "an-extended-webp-canvas-over-the-pixel-cap": (
        lambda source: source.host(
            "extended", webp_claiming_a_canvas(16383, 16383, extended=True)
        ),
        LookFailure.TOO_MANY_PIXELS,
    ),
    "a-webp-whose-bitstream-header-is-wrong": (
        lambda source: source.host("short", b"RIFF\0\0\0\0WEBPVP8L"),
        LookFailure.NOT_AN_IMAGE,
    ),
    "over-the-pixel-cap": (
        lambda source: source.host("big", picture(MAX_PIXELS + 1, 1).data),
        LookFailure.TOO_MANY_PIXELS,
    ),
    "over-the-byte-cap-behind-a-redirect": (
        lambda source: _moved_to(source, _over_the_byte_cap(source)),
        LookFailure.TOO_LARGE,
    ),
    "another-digest-behind-a-redirect": (
        lambda source: _moved_to(
            source, source.host("other", picture().data, sha256="0" * 64)
        ),
        LookFailure.DIGEST_MISMATCH,
    ),
}


def _refusal_beside_a_serving_look(
    refused: LookSource,
    source: LookServer,
    build_runtime: BuildRuntime,
    caplog: pytest.LogCaptureFixture,
) -> object:
    """Start `refused` before a good look; the reason it logs while the other serves."""
    runtime = build_runtime(
        {"refused": refused, "mozart": hosted_picture(source)},
        sources=(source.base_url, _NOBODY),
    )

    with caplog.at_level(logging.INFO):
        runtime.load()
    health = runtime.health()

    assert health.ready
    assert ready_looks(health) == {"refused": False, "mozart": True}
    (failed,) = [
        line for line in caplog.records if vars(line).get("outcome") == "failed"
    ]
    assert logged_field(failed, "look") == "refused"
    return logged_field(failed, "reason")


@pytest.mark.parametrize(
    ("make", "failure"), _REFUSED_BY_A_CHECK.values(), ids=_REFUSED_BY_A_CHECK
)
def test_a_look_that_fails_a_check_is_not_ready_logs_why_and_the_others_serve(
    make: Callable[[LookServer], LookSource],
    failure: LookFailure,
    source: LookServer,
    build_runtime: BuildRuntime,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CONFIG-5."""
    reason = _refusal_beside_a_serving_look(make(source), source, build_runtime, caplog)

    assert reason == failure.value


@pytest.mark.parametrize(
    "path",
    [
        "../outside.png",
        "a/../../outside.png",
        "./a.png",
        "a//b.png",
        "a.png?x=1",
        "a.png#x",
        "%2e%2e/a.png",
    ],
)
def test_a_look_url_that_leaves_the_allowed_source_is_never_fetched(
    path: str, source: LookServer, build_runtime: BuildRuntime
) -> None:
    """CONFIG-5."""
    shown = picture()
    runtime = build_runtime(
        {"mozart": LookSource(url=source.url(path), sha256=shown.sha256)}
    )

    runtime.load()

    assert source.requested == []
    assert not runtime.health().looks["mozart"].ready


@pytest.mark.parametrize(
    "allowed", [(), ("http://127.0.0.1:1/looks/",)], ids=["no-source", "other-source"]
)
def test_a_look_from_a_source_that_is_not_allowed_is_never_fetched(
    allowed: tuple[str, ...], source: LookServer, build_runtime: BuildRuntime
) -> None:
    """CONFIG-5."""
    runtime = build_runtime({"mozart": hosted_picture(source)}, sources=allowed)

    runtime.load()

    assert source.requested == []
    assert not runtime.health().looks["mozart"].ready


_ASSET = "assets/portrait.png?X-Amz-Signature=signed&id=1"

_FOLLOWED: dict[str, Callable[[str], Redirect]] = {
    "moved-permanently": lambda base: Redirect(
        f"{base}{_ASSET}", HTTPStatus.MOVED_PERMANENTLY
    ),
    "found": lambda base: Redirect(f"{base}{_ASSET}"),
    "see-other": lambda base: Redirect(f"{base}{_ASSET}", HTTPStatus.SEE_OTHER),
    "temporary": lambda base: Redirect(
        f"{base}{_ASSET}", HTTPStatus.TEMPORARY_REDIRECT
    ),
    "permanent": lambda base: Redirect(
        f"{base}{_ASSET}", HTTPStatus.PERMANENT_REDIRECT
    ),
    "a-target-relative-to-the-look": lambda _: Redirect(f"../{_ASSET}"),
    "an-answer-whose-body-never-comes": lambda base: Redirect(
        f"{base}{_ASSET}", unsent_bytes=MAX_BYTES
    ),
}


@pytest.mark.parametrize("redirect", _FOLLOWED.values(), ids=_FOLLOWED)
def test_a_redirect_to_an_address_under_a_source_loads_the_look(
    redirect: Callable[[str], Redirect],
    source: LookServer,
    build_runtime: BuildRuntime,
) -> None:
    """CONFIG-5."""
    shown = source.host(_ASSET, picture().data)
    source.redirects["releases/mozart.png"] = redirect(source.base_url)
    look = LookSource(url=source.url("releases/mozart.png"), sha256=shown.sha256)
    runtime = build_runtime(
        {"mozart": look},
        sources=(source.url("releases/"), source.url("assets/")),
    )

    runtime.load()

    assert ready_looks(runtime.health()) == {"mozart": True}
    assert source.requested == ["releases/mozart.png", _ASSET]


def _once(location: Callable[[str], str]) -> Callable[[str], dict[str, Redirect]]:
    """One redirect of `moved.png`, to the address `location` makes of the source."""
    return lambda base: {"moved.png": Redirect(location(base))}


def _twice(location: Callable[[str], str]) -> Callable[[str], dict[str, Redirect]]:
    """A redirect to an allowed address that redirects again, to `location`."""
    return lambda base: {
        "moved.png": Redirect(f"{base}again.png"),
        "again.png": Redirect(location(base)),
    }


_NOT_FOLLOWED: dict[str, tuple[Callable[[str], dict[str, Redirect]], LookFailure]] = {
    "outside-the-source-path": (
        _once(lambda _: "/outside.png"),
        LookFailure.SOURCE_NOT_ALLOWED,
    ),
    "a-dot-segment": (
        _once(lambda base: f"{base}../outside.png"),
        LookFailure.SOURCE_NOT_ALLOWED,
    ),
    "another-host": (
        _once(lambda base: f"{base.replace('127.0.0.1', 'localhost')}b.png"),
        LookFailure.SOURCE_NOT_ALLOWED,
    ),
    "a-user": (
        _once(lambda base: f"{base.replace('//', '//user@')}b.png"),
        LookFailure.SOURCE_NOT_ALLOWED,
    ),
    "another-scheme": (
        _once(lambda base: f"{base.replace('http:', 'https:')}b.png"),
        LookFailure.SOURCE_NOT_ALLOWED,
    ),
    "a-file": (
        _once(lambda _: "file:///etc/hostname"),
        LookFailure.SOURCE_NOT_ALLOWED,
    ),
    "a-fragment": (
        _once(lambda base: f"{base}b.png#x"),
        LookFailure.SOURCE_NOT_ALLOWED,
    ),
    "an-empty-fragment": (
        _once(lambda base: f"{base}b.png#"),
        LookFailure.SOURCE_NOT_ALLOWED,
    ),
    "a-fragment-after-a-query": (
        _once(lambda base: f"{base}b.png?s=1#x"),
        LookFailure.SOURCE_NOT_ALLOWED,
    ),
    "a-second-redirect-under-a-source": (
        _twice(lambda base: f"{base}third.png"),
        LookFailure.FETCH_FAILED,
    ),
    "a-second-redirect-under-no-source": (
        _twice(lambda _: "/outside.png"),
        LookFailure.FETCH_FAILED,
    ),
    "a-status-that-is-no-redirect": (
        lambda base: {
            "moved.png": Redirect(f"{base}b.png", HTTPStatus.MULTIPLE_CHOICES)
        },
        LookFailure.FETCH_FAILED,
    ),
    "no-target": (
        lambda _: {"moved.png": Redirect(None)},
        LookFailure.FETCH_FAILED,
    ),
    "an-empty-target": (_once(lambda _: ""), LookFailure.FETCH_FAILED),
    "a-target-that-cannot-be-read": (
        _once(lambda _: "http://[x]/a"),
        LookFailure.FETCH_FAILED,
    ),
    "a-query-that-cannot-be-sent": (
        _once(lambda base: f"{base}b.png?x=\xe9"),
        LookFailure.FETCH_FAILED,
    ),
}


@pytest.mark.parametrize(
    ("redirects", "failure"), _NOT_FOLLOWED.values(), ids=_NOT_FOLLOWED
)
def test_a_redirect_that_may_not_be_followed_refuses_that_look_and_asks_no_further(
    redirects: Callable[[str], dict[str, Redirect]],
    failure: LookFailure,
    source: LookServer,
    build_runtime: BuildRuntime,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CONFIG-5."""
    source.redirects.update(redirects(source.base_url))
    look = LookSource(url=source.url("moved.png"), sha256=picture().sha256)

    reason = _refusal_beside_a_serving_look(look, source, build_runtime, caplog)

    assert reason == failure.value
    assert source.requested == [*source.redirects, "mozart.png"]


_SIGNED = "secret-path.png?secret-query=1"
_TARGETS: dict[str, Callable[[str], str]] = {
    "followed": lambda base: f"{base}{_SIGNED}",
    "answered-not-found": lambda base: f"{base}missing-{_SIGNED}",
    "under-no-source": lambda _: f"https://secret-host.invalid/{_SIGNED}",
    "unreadable": lambda _: f"http://[secret-host]/{_SIGNED}",
    "with-a-byte-that-cannot-be-sent": lambda base: f"{base}{_SIGNED}\xe9",
    "with-a-space-that-cannot-be-sent": lambda base: f"{base}{_SIGNED} 2",
}


@pytest.mark.parametrize("target", _TARGETS.values(), ids=_TARGETS)
def test_no_log_line_carries_any_part_of_a_redirect_target(
    target: Callable[[str], str],
    source: LookServer,
    build_runtime: BuildRuntime,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CONFIG-5."""
    shown = source.host(_SIGNED, picture().data)
    source.redirects["moved.png"] = Redirect(target(source.base_url))
    look = LookSource(url=source.url("moved.png"), sha256=shown.sha256)
    runtime = build_runtime({"mozart": look})

    with caplog.at_level(logging.DEBUG):
        runtime.load()

    logged = caplog.text + "".join(str(vars(line)) for line in caplog.records)
    assert caplog.records
    for part in ("127.0.0.1", "secret-host", "secret-path", "secret-query"):
        assert part not in logged
