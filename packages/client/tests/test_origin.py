"""The public check of a base URL, which an app may call before any call."""

from __future__ import annotations

import pytest

from video_client.origin import check_base_url

from .support.caller_defect_support import LEAK_MARK, REFUSED_BASE_URLS


@pytest.mark.parametrize(
    "base_url",
    [
        "http://127.0.0.1:8000",
        "http://video:8000",
        "http://[::1]:8000",
        "http://b\u00fccher.example:8000",
        "http://video",
        "http://[::1]",
    ],
    ids=[
        "an-address",
        "a-host-name",
        "an-ipv6-host-in-brackets",
        "an-international-name",
        "no-port",
        "an-ipv6-host-without-a-port",
    ],
)
def test_a_plain_http_host_and_port_is_accepted(base_url: str) -> None:
    assert check_base_url(base_url) is None


@pytest.mark.parametrize(
    "base_url", REFUSED_BASE_URLS.values(), ids=REFUSED_BASE_URLS.keys()
)
def test_any_other_text_raises_without_quoting_it(base_url: str) -> None:
    with pytest.raises(ValueError, match=r"^base_url\b") as raised:
        check_base_url(base_url)

    error = raised.value
    assert error.__cause__ is None
    assert error.__context__ is None
    assert LEAK_MARK not in f"{error!s} {error!r} {error.args} {vars(error)}"
