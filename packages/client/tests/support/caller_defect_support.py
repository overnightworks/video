"""The inputs every bounded call of the client refuses before it connects."""

from __future__ import annotations

from typing import TypedDict, cast


class Bounds(TypedDict, total=False):
    """The bounds of a call that a case sets."""

    deadline_seconds: float
    cap_bytes: int


# In every base URL below that holds text of its own, so that a quoted part is found.
LEAK_MARK = "leakmark"

_HOST = f"{LEAK_MARK}.invalid"

REFUSED_BASE_URLS = {
    "userinfo-with-a-password": f"http://{LEAK_MARK}:{LEAK_MARK}@127.0.0.1:1",
    "userinfo-without-a-password": f"http://{LEAK_MARK}@127.0.0.1:1",
    "cr-lf-in-the-host": f"http://{LEAK_MARK}\r\n.invalid:1",
    "tab-in-the-host": f"http://{LEAK_MARK}\t.invalid:1",
    "nul-in-the-host": f"http://127.0.0.1\0{LEAK_MARK}:1",
    "delete-in-the-host": f"http://{LEAK_MARK}\x7f.invalid:1",
    "space-in-the-host": f"http://{LEAK_MARK} b:1",
    "no-break-space-in-the-host": f"http://{LEAK_MARK}\u00a0b:1",
    "leading-space": f" http://{_HOST}:1",
    "trailing-newline": f"http://{_HOST}:1\n",
    "a-backslash": f"http://{_HOST}\\b:1",
    "scheme-in-capitals": f"HTTP://{_HOST}:1",
    "https": f"https://{_HOST}:1",
    "a-path": f"http://{_HOST}:1/{LEAK_MARK}",
    "a-bare-slash": f"http://{_HOST}:1/",
    "a-bare-question-mark": f"http://{_HOST}:1?",
    "a-bare-number-sign": f"http://{_HOST}:1#",
    "no-host": "http://:1",
    "a-port-that-is-no-number": f"http://{_HOST}:{LEAK_MARK}",
    "a-port-above-65535": f"http://{_HOST}:65536",
    "a-host-with-an-empty-label": f"http://{LEAK_MARK}..b:1",
    "a-host-label-over-63-characters": f"http://\u00e9{LEAK_MARK * 8}:1",
    "a-lone-surrogate": f"http://{LEAK_MARK}\udc80:1",
}

# Bounds that are not above 0, or that no socket timeout can hold.
REFUSED_BOUNDS: dict[str, Bounds] = {
    "a-deadline-that-is-nan": {"deadline_seconds": float("nan")},
    "an-infinite-deadline": {"deadline_seconds": float("inf")},
    "a-deadline-past-the-interpreters-longest": {"deadline_seconds": 1e12},
    # A caller that checks no types can hand a float where a count of bytes belongs.
    "a-cap-that-is-nan": {"cap_bytes": cast("int", float("nan"))},
}
