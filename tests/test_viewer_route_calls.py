"""The client's two viewer calls against the service as it is served."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from support.identity_support import person_token, workload_token
from support.runtime_support import session_terms
from support.viewer_support import WITHIN_SECONDS, Watcher, offer_of
from video_client.outcomes import Refused
from video_client.viewers import (
    Ended,
    Viewer,
    ViewerBounds,
    ViewerOffer,
    add_viewer,
    end_viewer,
)
from video_client.wire import MAX_OFFER_BYTES, CallerTokens, RefusalCode

if TYPE_CHECKING:
    from collections.abc import Callable

    from support.viewer_support import Service

pytestmark = pytest.mark.integration

_CAP_BYTES = 64 * 1024
_UNKNOWN = "0" * 32


def _opener() -> CallerTokens:
    return CallerTokens(workload_token(), person_token())


def _another_person() -> CallerTokens:
    return CallerTokens(workload_token(), person_token(sub="another-player"))


def _no_tokens_of_the_issuer() -> CallerTokens:
    return CallerTokens("not-a-token", "not-a-token")


def _bounds(service: Service) -> ViewerBounds:
    return ViewerBounds(service.base_url, WITHIN_SECONDS, _CAP_BYTES)


def test_a_viewer_is_added_watched_and_ended_and_ending_again_is_not_found(
    live: Callable[..., None],
) -> None:
    """WIRE-9 and WIRE-20."""

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        watcher = Watcher()
        service.stack.push_async_callback(watcher.close)
        offer = ViewerOffer(session.session_id, (await watcher.offer()).encode())
        tokens = _opener()

        viewer = await asyncio.to_thread(add_viewer, _bounds(service), tokens, offer)

        assert isinstance(viewer, Viewer), viewer
        shown = f"{_bounds(service)!r} {tokens!r} {offer!r} {viewer!r}"
        for secret in (tokens.workload_token, tokens.person_token, "v=0"):
            assert secret not in shown
        await watcher.accept(viewer.answer.decode())
        await watcher.received.until(lambda got: len(got.video_pts) >= 1)

        ending = (_bounds(service), tokens, session.session_id, viewer.viewer_id)
        ended = await asyncio.to_thread(end_viewer, *ending)
        again = await asyncio.to_thread(end_viewer, *ending)

        assert ended == Ended()
        assert again == Refused(RefusalCode.NOT_FOUND)

    live(scenario)


@pytest.mark.parametrize(
    ("tokens", "session_id", "offer", "code"),
    [
        (_opener, _UNKNOWN, None, RefusalCode.NOT_FOUND),
        (_another_person, None, None, RefusalCode.FORBIDDEN),
        (_no_tokens_of_the_issuer, None, None, RefusalCode.UNAUTHORIZED),
        (_opener, None, bytes(MAX_OFFER_BYTES + 1), RefusalCode.TOO_LARGE),
        (_opener, None, b"not an offer", RefusalCode.INVALID_REQUEST),
    ],
    ids=[
        "an-unknown-session",
        "another-person",
        "tokens-the-issuer-did-not-sign",
        "an-offer-over-the-cap",
        "a-body-that-is-no-offer",
    ],
)
def test_an_offer_the_service_refuses_ends_in_its_code_and_makes_no_viewer(
    live: Callable[..., None],
    tokens: Callable[[], CallerTokens],
    session_id: str | None,
    offer: bytes | None,
    code: RefusalCode,
) -> None:
    """WIRE-9 and WIRE-19."""

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        sent = ViewerOffer(
            session_id or session.session_id, offer or (await offer_of()).encode()
        )

        outcome = await asyncio.to_thread(add_viewer, _bounds(service), tokens(), sent)

        assert outcome == Refused(code)
        assert service.runtime.session(session.session_id).media.admitted == 0

    live(scenario)


@pytest.mark.parametrize(
    ("updated", "viewers_before", "code"),
    [(True, 1, RefusalCode.BUSY), (False, 0, RefusalCode.UNAVAILABLE)],
    ids=["a-full-session", "a-session-without-its-ice-servers"],
)
def test_an_offer_the_session_cannot_take_now_ends_in_its_code_and_makes_no_viewer(
    live: Callable[..., None],
    *,
    updated: bool,
    viewers_before: int,
    code: RefusalCode,
) -> None:
    """WIRE-9 and WIRE-19."""

    async def scenario(service: Service) -> None:
        session = await service.open_session(update=updated)
        offer = ViewerOffer(session.session_id, (await offer_of()).encode())
        adding = (_bounds(service), _opener(), offer)
        for _ in range(viewers_before):
            assert isinstance(await asyncio.to_thread(add_viewer, *adding), Viewer)

        outcome = await asyncio.to_thread(add_viewer, *adding)

        assert outcome == Refused(code)
        media = service.runtime.session(session.session_id).media
        assert media.admitted == viewers_before

    live(scenario, terms=session_terms(max_viewers=1))


@pytest.mark.parametrize(
    ("tokens", "code"),
    [
        (_another_person, RefusalCode.FORBIDDEN),
        (_no_tokens_of_the_issuer, RefusalCode.UNAUTHORIZED),
    ],
    ids=["another-person", "tokens-the-issuer-did-not-sign"],
)
def test_an_ending_the_service_refuses_ends_in_its_code(
    live: Callable[..., None],
    tokens: Callable[[], CallerTokens],
    code: RefusalCode,
) -> None:
    """WIRE-9."""

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        offer = ViewerOffer(session.session_id, (await offer_of()).encode())
        viewer = await asyncio.to_thread(add_viewer, _bounds(service), _opener(), offer)
        assert isinstance(viewer, Viewer), viewer

        outcome = await asyncio.to_thread(
            end_viewer,
            _bounds(service),
            tokens(),
            session.session_id,
            viewer.viewer_id,
        )

        assert outcome == Refused(code)

    live(scenario)
