"""A browser page watches a session through its app's route in Chromium."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from starlette.responses import Response

from support.browser_support import (
    REFUSES_AUTOPLAY,
    VIEWERS_PATH,
    Stage,
    stage,
)
from support.identity_support import valid_headers
from support.runtime_support import session_terms
from support.service_support import free_port
from support.viewer_support import Service, beep
from video_client.wire import LOCATION_HEADER, SDP_CONTENT_TYPE, Refusal, RefusalCode
from video_service.media import ViewerEnd

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import httpx2

pytestmark = pytest.mark.browser

_GONE_SECONDS = 2
_SENTENCE_MS = 400
_ADVANCED_FRAMES = 5
_NOT_AN_ANSWER = b"v=0\r\nthis is not an answer\r\n"


def test_show_reports_loading_then_drawn_while_frames_advance_and_sound_arrives(
    live_in_browser: Callable[..., None], tmp_path: Path
) -> None:
    """WIRE-14."""

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        async with stage(service, session, tmp_path / "profile") as page:
            await page.begin()
            assert await page.states() == ["loading"]
            await page.until("seen.states.includes('drawn')")
            await page.page.evaluate("stage.measure()")
            await session.speak("beep", beep(_SENTENCE_MS))

            await page.until("seen.heard.length >= 1")
            first = (await page.read()).presented
            await page.until(f"seen.presented > {first} + {_ADVANCED_FRAMES}")
            assert await page.states() == ["loading", "drawn"]
            assert (await page.read()).thrown == []

    live_in_browser(scenario)


def test_a_refused_play_reports_ended_and_never_a_muted_picture(
    live_in_browser: Callable[..., None], tmp_path: Path
) -> None:
    """WIRE-14."""

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        async with stage(
            service, session, tmp_path / "profile", autoplay_flag=REFUSES_AUTOPLAY
        ) as page:
            await page.begin_on_load()
            await page.until("seen.states.includes('ended')")

            seen = await page.read()
            assert seen.states == ["loading", "ended"]
            assert seen.thrown == []
            assert await page.page.locator("video").count() == 0
            await service.logged.wait_for("viewer.ended")
            assert service.viewer_ends() == [ViewerEnd.DELETED]
            assert (await service.watch(session)).location

    live_in_browser(scenario, terms=session_terms(max_viewers=1))


def _refused_with(status: HTTPStatus) -> Callable[[Stage], str]:
    def arrange(page: Stage) -> str:
        page.app.refusal = status
        return VIEWERS_PATH

    return arrange


def _answered_without_a_location(page: Stage) -> str:
    def alter(relayed: httpx2.Response) -> Response:
        return Response(
            relayed.content, HTTPStatus.CREATED, media_type=SDP_CONTENT_TYPE
        )

    page.app.alter = alter
    return VIEWERS_PATH


def _answered_with_what_does_not_set(page: Stage) -> str:
    def alter(relayed: httpx2.Response) -> Response:
        return Response(
            _NOT_AN_ANSWER,
            HTTPStatus.CREATED,
            media_type=SDP_CONTENT_TYPE,
            headers={LOCATION_HEADER: page.app.location_of(relayed)},
        )

    page.app.alter = alter
    return VIEWERS_PATH


def _to_a_route_that_does_not_listen(_page: Stage) -> str:
    return f"http://127.0.0.1:{free_port()}{VIEWERS_PATH}"


@pytest.mark.parametrize(
    "arrange",
    [
        _refused_with(HTTPStatus.SERVICE_UNAVAILABLE),
        _refused_with(HTTPStatus.FORBIDDEN),
        _to_a_route_that_does_not_listen,
        _answered_without_a_location,
        _answered_with_what_does_not_set,
    ],
    ids=["503", "403", "no route", "no location", "answer that does not set"],
)
def test_a_route_that_does_not_give_a_viewer_reports_ended_and_throws_nothing(
    live_in_browser: Callable[..., None],
    tmp_path: Path,
    arrange: Callable[[Stage], str],
) -> None:
    """WIRE-14."""

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        async with stage(service, session, tmp_path / "profile") as page:
            await page.begin(arrange(page))
            await page.until("seen.states.includes('ended')")

            seen = await page.read()
            assert seen.states == ["loading", "ended"]
            assert seen.thrown == []

    live_in_browser(scenario)


def test_the_services_viewer_cap_reaches_the_page_through_the_route_as_its_refusal(
    live_in_browser: Callable[..., None], tmp_path: Path
) -> None:
    """WIRE-14."""

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        await service.watch(session)
        async with stage(service, session, tmp_path / "profile") as page:
            async with page.page.expect_response(f"**{VIEWERS_PATH}") as answered:
                await page.begin()
            response = await answered.value
            await page.until("seen.states.includes('ended')")

            assert response.status == HTTPStatus.TOO_MANY_REQUESTS
            refusal = Refusal.model_validate_json(await response.body())
            assert refusal.error.code is RefusalCode.BUSY
            seen = await page.read()
            assert seen.states == ["loading", "ended"]
            assert seen.thrown == []

    live_in_browser(scenario, terms=session_terms(max_viewers=1))


def test_an_answer_that_does_not_set_deletes_the_viewer_and_a_later_stop_shows_nothing(
    live_in_browser: Callable[..., None], tmp_path: Path
) -> None:
    """WIRE-14."""

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        async with stage(service, session, tmp_path / "profile") as page:
            await page.begin(_answered_with_what_does_not_set(page))
            await page.until("seen.states.includes('ended')")
            await service.logged.wait_for("viewer.ended")
            assert service.viewer_ends() == [ViewerEnd.DELETED]
            assert (await service.watch(session)).location

            await page.page.evaluate("stage.stop()")
            assert await page.states() == ["loading", "ended"]
            assert service.viewer_ends() == [ViewerEnd.DELETED]

    live_in_browser(scenario, terms=session_terms(max_viewers=1))


def test_stop_sends_the_delete_to_the_routes_location_and_the_service_ends_the_viewer(
    live_in_browser: Callable[..., None], tmp_path: Path
) -> None:
    """WIRE-14."""

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        async with stage(service, session, tmp_path / "profile") as page:
            await page.begin()
            await page.until("seen.states.includes('drawn')")

            await page.page.evaluate("stage.stop()")
            await service.logged.wait_for("viewer.ended")

            assert await page.states() == ["loading", "drawn", "ended"]
            assert service.viewer_ends() == [ViewerEnd.DELETED]

    live_in_browser(scenario)


def test_a_closed_page_deletes_its_viewer_without_waiting_for_consent(
    live_in_browser: Callable[..., None], tmp_path: Path
) -> None:
    """WIRE-14."""

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        async with stage(service, session, tmp_path / "profile") as page:
            await page.begin()
            await page.until("seen.states.includes('drawn')")

            await page.page.close()
            await service.logged.wait_for("viewer.ended", within_seconds=_GONE_SECONDS)

            assert service.viewer_ends() == [ViewerEnd.DELETED]

    live_in_browser(scenario)


def test_two_stops_in_one_tick_delete_the_viewer_before_its_peer_closes(
    live_in_browser: Callable[..., None], tmp_path: Path
) -> None:
    """WIRE-14."""

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        async with stage(service, session, tmp_path / "profile") as page:
            await page.begin()
            await page.until("seen.states.includes('drawn')")

            await page.page.evaluate("stage.stop(); stage.stop()")
            await page.app.deleted.wait()
            await service.logged.wait_for("viewer.ended")

            assert page.app.delete_statuses == [HTTPStatus.OK]
            assert service.viewer_ends() == [ViewerEnd.DELETED]
            assert await page.states() == ["loading", "drawn", "ended"]

    live_in_browser(scenario)


def test_a_stop_before_the_post_has_answered_ends_at_once_and_deletes_after_the_answer(
    live_in_browser: Callable[..., None], tmp_path: Path
) -> None:
    """WIRE-14."""

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        async with stage(service, session, tmp_path / "profile") as page:
            page.app.answer_gate.clear()
            await page.begin()
            await page.app.posted.wait()

            await page.page.evaluate("stage.stop()")
            assert await page.states() == ["loading", "ended"]
            assert service.viewer_ends() == []
            page.app.answer_gate.set()
            await service.logged.wait_for("viewer.ended")

            assert service.viewer_ends() == [ViewerEnd.DELETED]
            assert (await page.read()).thrown == []
            replacement = await service.watch(session)
            assert replacement.location

    live_in_browser(scenario, terms=session_terms(max_viewers=1))


def test_the_end_of_the_session_ends_the_viewer(
    live_in_browser: Callable[..., None], tmp_path: Path
) -> None:
    """WIRE-14."""

    async def scenario(service: Service) -> None:
        session = await service.open_session()
        async with stage(service, session, tmp_path / "profile") as page:
            await page.begin()
            await page.until("seen.states.includes('drawn')")

            await session.socket.close()
            await page.until("seen.states.includes('ended')")

            assert await page.states() == ["loading", "drawn", "ended"]
            assert service.viewer_ends() == [ViewerEnd.SESSION_ENDED]

    live_in_browser(scenario)


def test_no_request_from_the_page_carries_a_token(
    live_in_browser: Callable[..., None], tmp_path: Path
) -> None:
    """WIRE-14."""

    async def scenario(service: Service) -> None:
        opening = valid_headers()
        session = await service.open_session(opening)
        async with stage(service, session, tmp_path / "profile") as page:
            await page.begin()
            await page.until("seen.states.includes('drawn')")
            await page.page.evaluate("stage.stop()")
            await service.logged.wait_for("viewer.ended")

            used = {
                name.lower(): {opening[name], page.app.credentials[name]}
                for name in opening
            }
            assert {request.url for request in page.requests} >= {
                f"{page.address}{VIEWERS_PATH[1:]}"
            }
            for request in page.requests:
                assert used.keys().isdisjoint(request.headers), request.url
                assert not any(
                    token.encode() in text
                    for tokens in used.values()
                    for token in tokens
                    for text in (
                        request.url.encode(),
                        *(value.encode() for value in request.headers.values()),
                        request.body,
                    )
                ), request.url

    live_in_browser(scenario)
