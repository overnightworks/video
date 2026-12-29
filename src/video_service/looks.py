"""The looks the service offers: the look file and each look's image, fetched once.

An image is fetched from an allowed source, over one redirect at most and only to an
allowed source again, kept only when its sha256 matches, and decoded under a pixel cap.
Nothing here runs during a session: the service fetches at start and never again.
"""

from __future__ import annotations

import hashlib
import io
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from enum import StrEnum
from http import HTTPStatus
from http.client import HTTPException
from typing import IO, TYPE_CHECKING, Annotated, Final, override
from urllib.parse import urljoin, urlsplit

from PIL import Image
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)
from video_provider_contract import DecodedImage

from video_client.wire import LookName
from video_service.toml_file import read_toml_file

if TYPE_CHECKING:
    from collections.abc import Sequence
    from http.client import HTTPMessage
    from pathlib import Path

_FETCH_SECONDS: Final = 30
_REDIRECTS: Final = frozenset(
    {
        HTTPStatus.MOVED_PERMANENTLY,
        HTTPStatus.FOUND,
        HTTPStatus.SEE_OTHER,
        HTTPStatus.TEMPORARY_REDIRECT,
        HTTPStatus.PERMANENT_REDIRECT,
    }
)
_IMAGE_FORMATS: Final = ("PNG", "JPEG", "WEBP")
_WEBP_HEADER_BYTES: Final = 30
_VP8_SIGNATURE: Final = b"\x9d\x01\x2a"
_VP8L_SIGNATURE: Final = 0x2F
_SEGMENT: Final = r"[A-Za-z0-9._~-]+"
_PREFIX_PATH: Final = re.compile(rf"/({_SEGMENT}/)*")
_FILE_PATH: Final = re.compile(rf"({_SEGMENT}/)*{_SEGMENT}")
_SOURCE_ERROR = (
    "a look source must be an http or https URL with a lowercase host, no user, "
    "no query or fragment, and a path that starts and ends with / and holds only "
    "ASCII letters, digits and -._~/, with no empty, . or .. segment"
)


def _has_dot_segment(path: str) -> bool:
    return any(segment in {".", ".."} for segment in path.split("/"))


def _source_prefix(prefix: str) -> str:
    address = urlsplit(prefix)
    if (
        address.scheme not in {"http", "https"}
        or not address.hostname
        or address.netloc != address.netloc.lower()
        or "@" in address.netloc
        or "?" in prefix
        or "#" in prefix
        or _PREFIX_PATH.fullmatch(address.path) is None
        or _has_dot_segment(address.path)
    ):
        raise ValueError(_SOURCE_ERROR)
    return prefix


SourcePrefix = Annotated[str, AfterValidator(_source_prefix)]


class LookSource(BaseModel):
    """Where a look's image is and the sha256 it must have."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    url: str
    sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


_LOOK_NAME = TypeAdapter(LookName)


def _look_names_are_valid(tables: dict[str, object]) -> dict[str, object]:
    # Runs before the tables are read: a refused name never reaches a location.
    for name in tables:
        try:
            _LOOK_NAME.validate_python(name)
        except ValidationError:
            message = "a look's name breaks the look name form"
            raise ValueError(message) from None
    return tables


_LOOK_FILE = TypeAdapter(
    Annotated[dict[LookName, LookSource], BeforeValidator(_look_names_are_valid)],
    config=ConfigDict(hide_input_in_errors=True),
)


def read_look_file(path: Path) -> dict[str, LookSource]:
    """Each look the file names with its image source; a bad file echoes no value."""
    return read_toml_file(
        path, _LOOK_FILE, variable="VIDEO_LOOKS_FILE", form="the look file form"
    )


class LookFailure(StrEnum):
    """Why a look is not ready; logged, never answered."""

    SOURCE_NOT_ALLOWED = "source_not_allowed"
    FETCH_FAILED = "fetch_failed"
    TOO_LARGE = "too_large"
    DIGEST_MISMATCH = "digest_mismatch"
    NOT_AN_IMAGE = "not_an_image"
    TOO_MANY_PIXELS = "too_many_pixels"
    PROVIDER_FAILED = "provider_failed"


class LookRefusedError(Exception):
    """A look's image failed one of the start checks."""

    def __init__(self, failure: LookFailure) -> None:
        """Carry the closed reason."""
        super().__init__(failure.value)
        self.failure = failure


@dataclass(frozen=True, slots=True)
class LookLimits:
    """The sources an image may come from and the bounds it must stay within."""

    sources: Sequence[str]
    max_bytes: int
    max_pixels: int


class _RedirectsUnfollowed(urllib.request.HTTPRedirectHandler):
    """A redirect stays an error answer, its target unparsed and its body unread."""

    @override
    def http_error_302(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
    ) -> None:
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


_OPENER: Final = urllib.request.build_opener(_RedirectsUnfollowed)


def _under_a_source(url: str, sources: Sequence[str]) -> bool:
    return any(
        url.startswith(source)
        and _FILE_PATH.fullmatch(url[len(source) :]) is not None
        and not _has_dot_segment(url[len(source) :])
        for source in sources
    )


def _redirect_target(url: str, location: str | None, sources: Sequence[str]) -> str:
    """Where the redirect of `url` to `location` leads, or `LookRefusedError`."""
    if not location:
        raise LookRefusedError(LookFailure.FETCH_FAILED)
    target = urljoin(url, location)
    # A signed address carries a query. The fragment is looked for in `location`,
    # since `urljoin` drops an empty one.
    if "#" in location or not _under_a_source(target.partition("?")[0], sources):
        raise LookRefusedError(LookFailure.SOURCE_NOT_ALLOWED)
    return target


def _get(url: str, max_bytes: int) -> bytes:
    # The URL lies under an allowed source, and those are http or https.
    with _OPENER.open(url, timeout=_FETCH_SECONDS) as response:
        return response.read(max_bytes + 1)


def _fetch(url: str, limits: LookLimits) -> bytes:
    # A `ValueError` is a target that cannot be read or sent. No cause is chained: it
    # quotes the target, whose query is a signature.
    try:
        try:
            body = _get(url, limits.max_bytes)
        except urllib.error.HTTPError as answer:
            answer.close()
            if answer.code not in _REDIRECTS:
                raise
            location = answer.headers.get("Location")
            target = _redirect_target(url, location, limits.sources)
            body = _get(target, limits.max_bytes)
    except OSError, HTTPException, ValueError:
        raise LookRefusedError(LookFailure.FETCH_FAILED) from None
    if len(body) > limits.max_bytes:
        raise LookRefusedError(LookFailure.TOO_LARGE)
    return body


def _webp_canvas_pixels(data: bytes) -> int | None:
    """The canvas of a WebP read from its header, `None` when it is not a WebP."""
    header = data[:_WEBP_HEADER_BYTES].ljust(_WEBP_HEADER_BYTES, b"\0")
    if header[:4] != b"RIFF" or header[8:12] != b"WEBP":
        return None
    chunk = header[12:16]
    if chunk == b"VP8X":
        width = int.from_bytes(header[24:27], "little") + 1
        height = int.from_bytes(header[27:30], "little") + 1
    elif chunk == b"VP8L" and header[20] == _VP8L_SIGNATURE:
        bits = int.from_bytes(header[21:25], "little")
        width, height = (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    elif chunk == b"VP8 " and header[23:26] == _VP8_SIGNATURE:
        width = int.from_bytes(header[26:28], "little") & 0x3FFF
        height = int.from_bytes(header[28:30], "little") & 0x3FFF
    else:
        raise LookRefusedError(LookFailure.NOT_AN_IMAGE)
    return width * height


def decode_image(data: bytes, max_pixels: int) -> DecodedImage:
    """The decoded image of `data`, or `LookRefusedError` for the check it failed."""
    # Pillow's own cap would refuse above the operator's setting as not an image; the
    # setting is the only pixel cap, and it is checked before any pixel is decoded.
    Image.MAX_IMAGE_PIXELS = None
    # Pillow allocates a WebP's whole canvas when it opens the file, so the cap is
    # checked on the header first; PNG and JPEG open without allocating pixels.
    pixels = _webp_canvas_pixels(data)
    if pixels is not None and pixels > max_pixels:
        raise LookRefusedError(LookFailure.TOO_MANY_PIXELS)
    try:
        with Image.open(io.BytesIO(data), formats=_IMAGE_FORMATS) as image:
            if image.width * image.height > max_pixels:
                raise LookRefusedError(LookFailure.TOO_MANY_PIXELS)
            rgb = image.convert("RGB")
    except OSError, SyntaxError, ValueError:
        raise LookRefusedError(LookFailure.NOT_AN_IMAGE) from None
    return DecodedImage(width=rgb.width, height=rgb.height, rgb=rgb.tobytes())


def fetch_image(source: LookSource, limits: LookLimits) -> DecodedImage:
    """The decoded image of `source`, or `LookRefusedError` for the check it failed."""
    if not _under_a_source(source.url, limits.sources):
        raise LookRefusedError(LookFailure.SOURCE_NOT_ALLOWED)
    data = _fetch(source.url, limits)
    if hashlib.sha256(data).hexdigest() != source.sha256:
        raise LookRefusedError(LookFailure.DIGEST_MISMATCH)
    return decode_image(data, limits.max_pixels)
