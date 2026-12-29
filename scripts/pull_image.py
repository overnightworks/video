"""Pull a released image from ghcr with a login that lives only for this run.

The login goes into a fresh temporary `DOCKER_CONFIG` that only this command's
children see; the operator's own docker configuration is never read or written. The
directory is removed on every exit, a stop included, and no credential helper of the
machine stores the login. The GitHub token passes from
`gh auth token` to `docker login` on standard input and is never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Final

from card_record import present
from card_stop import SIGNAL_EXIT_BASE, STOP_SIGNALS

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

REGISTRY: Final = "ghcr.io"
_DIGEST: Final = r"@sha256:[0-9a-f]{64}"
# A part of a name, as the image reference grammar separates its letters and digits.
_PART: Final = r"[a-z0-9]+(?:(?:\.|__|_|-+)[a-z0-9]+)*"
_TAG: Final = r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}"
_IMAGE: Final = re.compile(
    rf"{re.escape(REGISTRY)}(?:/{_PART})+"
    rf"(?::{_TAG}(?:{_DIGEST})?|{_DIGEST})"
)


def exit_on_stop(signum: int, _frame: object) -> None:
    """Turn the first stop into an exit that runs the cleanups; ignore a second.

    What the cleanups of cancelled peers print is no use to the operator, so the
    run ends with the one line its command writes.
    """
    for stopping in STOP_SIGNALS:
        signal.signal(stopping, signal.SIG_IGN)
    with Path(os.devnull).open("w", encoding="utf-8") as silence:
        os.dup2(silence.fileno(), sys.stderr.fileno())
    sys.exit(SIGNAL_EXIT_BASE + signum)


def checked_image(named: str) -> str:
    """`named` as an image of the registry, with a tag or digest, or one line.

    The login is for that registry alone, so another image could only fail later.
    """
    image = _IMAGE.fullmatch(named)
    if image is None:
        message = f"{named!r} is no {REGISTRY} image with a tag or a digest"
        raise SystemExit(message)
    return image.group()


def run_step(
    step: str,
    command: Sequence[str],
    environment: Mapping[str, str],
    *,
    standard_input: str | None = None,
    capture: bool = False,
) -> str:
    """Run one step: its output when captured; a failure ends with one line."""
    try:
        finished = subprocess.run(  # noqa: S603 - gh and docker
            command,
            env=environment,
            input=standard_input,
            stdout=subprocess.PIPE if capture else None,
            text=True,
            check=False,
        )
    except OSError as error:
        message = f"{step} failed: {error.strerror}"
        raise SystemExit(message) from None
    if finished.returncode != 0:
        message = f"{step} failed with status {finished.returncode}"
        raise SystemExit(message)
    # Only a captured step has an output.
    return (finished.stdout or "").strip()


def pull(image: str, directory: str) -> None:
    """Log in to ghcr as the gh login inside `directory`, then pull `image`."""
    environment = os.environ | {"DOCKER_CONFIG": directory}
    token = run_step(
        "gh auth token", ["gh", "auth", "token"], environment, capture=True
    )
    login = run_step(
        "gh api user",
        ["gh", "api", "user", "--jq", ".login"],
        environment,
        capture=True,
    )
    # A config that already holds an auths entry keeps docker from looking for a
    # default credential helper, which would store the token outside the directory.
    (Path(directory) / "config.json").write_text(
        json.dumps({"auths": {REGISTRY: {}}}), encoding="utf-8"
    )
    run_step(
        "docker login",
        ["docker", "login", REGISTRY, "-u", login, "--password-stdin"],
        environment,
        standard_input=token,
    )
    run_step("docker pull", ["docker", "pull", image], environment)


def main(argv: Sequence[str] | None = None) -> int:
    """Pull the image; a failed step ends the command with one line naming it."""
    parser = argparse.ArgumentParser(description=present(__doc__).splitlines()[0])
    parser.add_argument(
        "image", help=f"the {REGISTRY} image to pull, with its tag or digest"
    )
    image = checked_image(parser.parse_args(argv).image)
    for stopping in STOP_SIGNALS:
        signal.signal(stopping, exit_on_stop)
    with tempfile.TemporaryDirectory(prefix="pull-image-") as directory:
        try:
            pull(image, directory)
        finally:
            # A stop during the removal would leave the directory and its login.
            signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
    return 0


if __name__ == "__main__":
    sys.exit(main())
