"""The throwaway issuer the card proof's service trusts, served over its own HTTPS.

The claims of a caller's two tokens and the caller configuration that trusts them
are written here, for the card proof and for the tests. One local HTTPS server
answers the issuer's key set and the look files. Its certificate comes from a
certificate authority made for the run and handed to the service as
`SSL_CERT_FILE`; every file lives under the directory the caller gives.
"""

from __future__ import annotations

import hashlib
import io
import json
import ssl
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Final

import trustme
from PIL import Image
from webauth.testing import FakeIssuer

from video_client.wire import CallerTokens, caller_headers

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence
    from pathlib import Path

LOOK_NAMES: Final = ("alpha", "beta")
LOOKS_PATH: Final = "/looks/"
_KEY_SET_PATH: Final = "/certs"
_ISSUER_PATH: Final = "/realm"
AUDIENCE: Final = "video-service"
WORKLOAD_ROLE: Final = "workload"
GROUP_CLAIM: Final = "groups"
SERVICE_GROUP: Final = "/services/video-service"
_APP: Final = "proof"
_WORKLOAD_CLIENT: Final = "proof-workload"
_TOKEN_SECONDS: Final = 300
_LOOK_SIZE: Final = (16, 16)
_LOOK_COLOURS: Final = {"alpha": (200, 30, 90), "beta": (30, 90, 200)}


def member_groups(app: str) -> tuple[str, str]:
    """The groups of a person who belongs to `app` and may use the service."""
    return f"/apps/{app}", SERVICE_GROUP


def _token_claims(issuer: str, client: str, issued: int) -> dict[str, object]:
    return {
        "iss": issuer,
        "aud": AUDIENCE,
        "azp": client,
        "iat": issued,
        "exp": issued + _TOKEN_SECONDS,
    }


def workload_claims(
    *, issuer: str, client: str, subject: str, issued: int
) -> dict[str, object]:
    """The claims of a valid workload token of the app's `client`."""
    return _token_claims(issuer, client, issued) | {
        "client_id": client,
        "sub": subject,
        "realm_access": {"roles": [WORKLOAD_ROLE]},
    }


def person_claims(
    *, issuer: str, client: str, subject: str, issued: int, groups: Iterable[str]
) -> dict[str, object]:
    """The claims of a valid person token, issued through `client`."""
    return _token_claims(issuer, client, issued) | {
        "sub": subject,
        GROUP_CLAIM: list(groups),
    }


def app_table(app: str, client: str) -> str:
    """The configuration's table that registers `client` as the workload of `app`."""
    return f"[apps.{app}]\nworkload_client = {json.dumps(client)}\n"


def caller_configuration(
    *, issuer: str, key_set_url: str, apps: str, identity: str = ""
) -> str:
    """The TOML file that trusts `issuer`, as the service reads it.

    `apps` holds the app tables; `identity` adds lines to the identity table.
    """
    return "\n".join(
        [
            "[identity]",
            f"issuer = {json.dumps(issuer)}",
            f"jwks_url = {json.dumps(key_set_url)}",
            f"audience = {json.dumps(AUDIENCE)}",
            f"workload_role = {json.dumps(WORKLOAD_ROLE)}",
            f"group_claim = {json.dumps(GROUP_CLAIM)}",
            f"service_group = {json.dumps(SERVICE_GROUP)}",
            identity,
            "",
            apps,
        ]
    )


@dataclass(frozen=True)
class Identity:
    """What the service is configured with, and the issuer that signs the tokens."""

    ca_file: Path
    config_file: Path
    looks_file: Path
    look_sources: str
    issuer: str
    _signer: FakeIssuer

    def headers(self) -> dict[str, str]:
        """Fresh caller headers for one session upgrade."""
        tokens = self.tokens()
        return caller_headers(
            workload_token=tokens.workload_token, person_token=tokens.person_token
        )

    def tokens(self) -> CallerTokens:
        """Fresh tokens of the app and its person for one call."""
        issued = int(time.time())
        workload = workload_claims(
            issuer=self.issuer,
            client=_WORKLOAD_CLIENT,
            subject="proof-service-account",
            issued=issued,
        )
        person = person_claims(
            issuer=self.issuer,
            client=_WORKLOAD_CLIENT,
            subject="proof-person",
            issued=issued,
            groups=member_groups(_APP),
        )
        return CallerTokens(self._signer.sign(workload), self._signer.sign(person))


def _look_png(name: str) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", _LOOK_SIZE, _LOOK_COLOURS[name]).save(buffer, "PNG")
    return buffer.getvalue()


def _write_chain(directory: Path, host: str) -> tuple[Path, Path, Path]:
    """Write the authority's certificate and a server certificate and key it signed."""
    authority = trustme.CA(key_type=trustme.KeyType.ECDSA)
    server = authority.issue_cert(host, key_type=trustme.KeyType.ECDSA)
    ca_file = directory / "ca.pem"
    chain_file = directory / "server.pem"
    key_file = directory / "server-key.pem"
    authority.cert_pem.write_to_path(ca_file)
    chain_file.write_bytes(b"".join(blob.bytes() for blob in server.cert_chain_pems))
    key_file.touch(mode=0o600)
    server.private_key_pem.write_to_path(key_file)
    return ca_file, chain_file, key_file


def _handler(files: dict[str, bytes]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            del args

        def do_GET(self) -> None:
            body = files.get(self.path)
            self.send_response(HTTPStatus.NOT_FOUND if body is None else HTTPStatus.OK)
            body = body or b""
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


@contextmanager
def throwaway_identity(
    directory: Path,
    host: str,
    alpha_image: bytes | None = None,
    looks: Sequence[str] = LOOK_NAMES,
) -> Iterator[Identity]:
    """Serve the issuer and the looks `looks` on `host` until the block ends.

    `alpha_image` is served unchanged as the look `alpha`, in place of its square, when
    `looks` has it.
    """
    images = {
        name: _look_png(name) if name != "alpha" or alpha_image is None else alpha_image
        for name in looks
    }
    files = {f"{LOOKS_PATH}{name}": data for name, data in images.items()}
    ca_file, chain_file, key_file = _write_chain(directory, host)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(chain_file, key_file)
    server = ThreadingHTTPServer((host, 0), _handler(files))
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    base = f"https://{host}:{server.server_address[1]}"
    issuer = base + _ISSUER_PATH
    signer = FakeIssuer(issuer=issuer, client_id=_WORKLOAD_CLIENT)
    files[_KEY_SET_PATH] = signer.fetch_key_set(base + _KEY_SET_PATH)
    config_file = directory / "callers.toml"
    config_file.write_text(
        caller_configuration(
            issuer=issuer,
            key_set_url=base + _KEY_SET_PATH,
            apps=app_table(_APP, _WORKLOAD_CLIENT),
        )
    )
    looks_file = directory / "looks.toml"
    looks_file.write_text(
        "".join(
            f'[{name}]\nurl = "{base}{LOOKS_PATH}{name}"\n'
            f'sha256 = "{hashlib.sha256(data).hexdigest()}"\n'
            for name, data in images.items()
        )
    )
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield Identity(
            ca_file=ca_file,
            config_file=config_file,
            looks_file=looks_file,
            look_sources=json.dumps([f"{base}{LOOKS_PATH}"]),
            issuer=issuer,
            _signer=signer,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
