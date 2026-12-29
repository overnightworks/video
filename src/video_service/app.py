"""The HTTP app: health, the session upgrade, its viewers, other paths refused."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

import uvicorn
from fastapi import FastAPI
from logline import RequestLineMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException

from video_client.wire import HEALTH_PATH, Health
from video_service.refusals import unknown_path_response
from video_service.session_route import mount_session_route
from video_service.viewer_route import mount_viewer_route

if TYPE_CHECKING:
    from collections.abc import Generator

    from fastapi import Request
    from fastapi.responses import JSONResponse

    from video_service.callers import VideoCallers
    from video_service.runtime import Runtime


class CallerStoppedServer(uvicorn.Server):
    """uvicorn's server without its own signal handling: its caller owns the stop."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None]:
        """Install no signal handler."""
        yield


def _refused(request: Request, _error: Exception) -> JSONResponse:
    """The refusal of a path or method the service does not offer."""
    return unknown_path_response(request.url.path)


def create_app(runtime: Runtime, callers: VideoCallers) -> FastAPI:
    """Build the app: health, sessions and their viewers, no docs or administration."""
    app = FastAPI(
        docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False
    )
    app.add_middleware(RequestLineMiddleware)
    app.add_exception_handler(StarletteHTTPException, _refused)

    @app.get(HEALTH_PATH)
    def health() -> Health:
        return runtime.health()

    mount_session_route(app, runtime, callers)
    mount_viewer_route(app, runtime, callers)
    return app
