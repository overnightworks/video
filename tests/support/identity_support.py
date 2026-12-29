"""The tests' caller: an issuer of its own, its key set and its tokens."""

from __future__ import annotations

import time
from functools import cache
from typing import TYPE_CHECKING, Final

from webauth.admission import GroupPath
from webauth.issuer_exchange import KeySetFetchError
from webauth.testing import FakeIssuer

from card_identity import (
    AUDIENCE,
    GROUP_CLAIM,
    SERVICE_GROUP,
    WORKLOAD_ROLE,
    app_table,
    caller_configuration,
    member_groups,
    person_claims,
    workload_claims,
)
from video_client.wire import caller_headers
from video_service.callers import VideoCallers
from video_service.config import AppConfig, CallerConfig, IdentityConfig

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

ISSUER: Final = "https://identity.test/realm"
KEY_SET_ADDRESS: Final = "https://identity.test/certs?credential=SENTINEL"
APP: Final = "quiz"
CLIENT: Final = "quiz-client"
OTHER_APP: Final = "chess"
OTHER_CLIENT: Final = "chess-client"


@cache
def _issuer() -> FakeIssuer:
    """The one issuer of a test process; making its key costs time."""
    return FakeIssuer(issuer=ISSUER, client_id=CLIENT)


class KeySet:
    """The issuer's key-set endpoint: it publishes the key, and can go down."""

    def __init__(self) -> None:
        """Start up."""
        self.down = False

    def __call__(self, url: str) -> bytes:
        """Answer the fetch like the issuer: the key set, or a failure."""
        if self.down:
            message = "the key set is down"
            raise KeySetFetchError(message)
        return _issuer().fetch_key_set(url)


def _caller_config() -> CallerConfig:
    return CallerConfig(
        identity=IdentityConfig(
            issuer=ISSUER,
            jwks_url=KEY_SET_ADDRESS,
            audience=AUDIENCE,
            workload_role=WORKLOAD_ROLE,
            group_claim=GROUP_CLAIM,
            service_group=GroupPath(SERVICE_GROUP),
        ),
        apps={
            APP: AppConfig(workload_client=CLIENT),
            OTHER_APP: AppConfig(workload_client=OTHER_CLIENT),
        },
    )


def callers_over(key_set: KeySet | None = None) -> VideoCallers:
    """Callers that verify against `key_set` on the real clocks."""
    return VideoCallers.from_config(
        _caller_config(),
        fetch_key_set=key_set or KeySet(),
        wall_clock=time.time,
        monotonic_clock=time.monotonic,
    )


def workload_token(clock: Callable[[], float] = time.time, **claims: object) -> str:
    """The app's workload token, with `claims` set over the valid ones."""
    valid = workload_claims(
        issuer=ISSUER,
        client=CLIENT,
        subject="quiz-service-account",
        issued=int(clock()),
    )
    return _issuer().sign(valid | claims)


def person_token(
    clock: Callable[[], float] = time.time,
    groups: tuple[str, ...] = member_groups(APP),
    **claims: object,
) -> str:
    """The person's token, in `groups`, with `claims` set over the valid ones."""
    valid = person_claims(
        issuer=ISSUER,
        client=CLIENT,
        subject="quiz-player",
        issued=int(clock()),
        groups=groups,
    )
    return _issuer().sign(valid | claims)


def valid_headers() -> dict[str, str]:
    """The headers of a session upgrade the scenario issuer vouches for."""
    return caller_headers(workload_token=workload_token(), person_token=person_token())


def headers_of(
    *, app: str = APP, client: str = CLIENT, subject: str = "quiz-player"
) -> dict[str, str]:
    """The headers of a call by `subject` through the registered `client` of `app`."""
    return caller_headers(
        workload_token=workload_token(azp=client, client_id=client),
        person_token=person_token(groups=member_groups(app), azp=client, sub=subject),
    )


def caller_config_text(*, identity: str = "", apps: str | None = None) -> str:
    """The TOML file that trusts the scenario issuer, as the service reads it.

    `identity` adds lines to the identity table; `apps` replaces the app tables.
    """
    return caller_configuration(
        issuer=ISSUER,
        key_set_url=KEY_SET_ADDRESS,
        apps=app_table(APP, CLIENT) if apps is None else apps,
        identity=identity,
    )


def write_caller_config(directory: Path, text: str | None = None) -> Path:
    """Write the caller configuration (by default the issuer's) under `directory`."""
    path = directory / "caller-config.toml"
    path.write_text(caller_config_text() if text is None else text, encoding="utf-8")
    return path
