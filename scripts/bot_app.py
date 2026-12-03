# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Authenticate as the GitHub App itself and read its own record.

Every bot repository carries this file verbatim. An installation
token speaks for one installation; the App's own record, with its
slug and the permissions it holds on every installation at once,
needs a JWT that the App's private key signs.
``preflight.py app-permissions`` reads it through :func:`app_record`.

The key reaches ``openssl`` on its standard input and never a file or
a command line. The JWT lives a minute and leaves this module only in
the ``Authorization`` header of one request to ``APP_URL``: a
redirect is refused, not followed. Every failure raises
:class:`AppError`, and no message carries the key, the JWT or
anything ``openssl`` printed.
"""

from __future__ import annotations

import base64
import http.client
import json
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, cast

import bot_github as github

APP_URL = "https://api.github.com/app"
# GitHub accepts an App JWT issued up to 60 seconds in the past, which
# allows for a runner clock running ahead; this one lapses a minute
# after it is made.
JWT_SKEW = 60
JWT_LIFETIME = 60
MAX_REPLY_BYTES = 256 * 1024
# Named, never looked up on PATH: this binary is handed the App's
# private key. GitHub's Ubuntu runners and macOS both ship it here.
OPENSSL = "/usr/bin/openssl"
OPENSSL_TIMEOUT = 30


class AppError(Exception):
    """The App's record could not be read; its message names no secret."""


class TransientError(AppError):
    """A failure the next attempt may not meet: a 5xx, a timeout, no reply."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect, so a 3xx surfaces as an ``HTTPError``.

    urllib re-sends a request's headers to wherever a redirect points,
    and this request's ``Authorization`` header is the App's JWT.
    """

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        """Build no follow-up request, whatever the reply asked for."""
        del args, kwargs


OPENER = urllib.request.build_opener(NoRedirect)


def b64url(data: bytes) -> str:
    """Unpadded base64url, as a JWT segment is written."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sign_rs256(data: bytes, private_key: str) -> bytes:
    """An RS256 signature of ``data`` made by the openssl at ``OPENSSL``.

    Nothing openssl prints is reported: a message about the key could
    quote it. The key is read as the token action that mints with it
    reads it, so a secret that mints also signs here: surrounding
    whitespace is trimmed, then each newline a secret wrote as a
    backslash and an n is restored. No PEM holds a backslash, so
    nothing else changes.
    """
    key = private_key.strip().replace("\\n", "\n")
    if not Path(OPENSSL).is_file():
        raise AppError(f"{OPENSSL} is missing on the runner")
    try:
        with tempfile.TemporaryDirectory() as holder:
            signing_input = Path(holder) / "signing-input"
            signing_input.write_bytes(data)
            proc = subprocess.run(
                [OPENSSL, "dgst", "-sha256", "-sign", "/dev/stdin", str(signing_input)],
                input=key.encode("utf-8"),
                capture_output=True,
                check=False,
                timeout=OPENSSL_TIMEOUT,
            )
    except subprocess.TimeoutExpired:
        raise AppError(
            f"openssl did not sign the App JWT within {OPENSSL_TIMEOUT} seconds"
        ) from None
    except OSError as exc:
        raise AppError(f"openssl could not be run ({type(exc).__name__})") from None
    if proc.returncode != 0 or not proc.stdout:
        raise AppError(f"openssl could not sign the App JWT (exit {proc.returncode})")
    return proc.stdout


def app_jwt(client_id: str, private_key: str, now: int | None = None) -> str:
    """A JWT that authenticates as the App, issued by its client id."""
    issued = int(time.time()) if now is None else now
    header = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = {"iat": issued - JWT_SKEW, "exp": issued + JWT_LIFETIME, "iss": client_id}
    signing_input = f"{header}.{b64url(json.dumps(claims).encode())}"
    signature = sign_rs256(signing_input.encode("ascii"), private_key)
    return f"{signing_input}.{b64url(signature)}"


def fetch(jwt: str) -> bytes:
    """One ``GET /app`` with the JWT; the reply's body, cut at the bound.

    gh sends a token under the ``token`` scheme and would need the JWT
    on its command line to send it as ``Bearer``, so this one request
    goes through the standard library.
    """
    request = urllib.request.Request(
        APP_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {jwt}",
            "X-GitHub-Api-Version": github.API_VERSION,
        },
        method="GET",
    )
    try:
        with OPENER.open(request, timeout=github.TIMEOUT_SECONDS) as reply:
            return cast("bytes", reply.read(MAX_REPLY_BYTES + 1))
    except urllib.error.HTTPError as exc:
        # The error holds the response, and its socket, until closed.
        exc.close()
        kind = TransientError if exc.code in github.TRANSIENT else AppError
        raise kind(f"GET /app answered HTTP {exc.code}") from None
    except (OSError, http.client.HTTPException) as exc:
        raise TransientError(f"GET /app failed ({type(exc).__name__})") from None


def read_record(jwt: str) -> dict[str, Any]:
    """The App's record from one ``GET /app``: a bounded JSON object.

    The caller checks the fields it reads. Any failure raises.
    """
    body = fetch(jwt)
    if len(body) > MAX_REPLY_BYTES:
        raise AppError("the App record is implausibly large")
    try:
        record: Any = json.loads(body)
    except (ValueError, RecursionError):
        raise AppError("the App record is not JSON") from None
    if not isinstance(record, dict):
        raise AppError("the App record is not an object")
    return cast("dict[str, Any]", record)


def app_record(client_id: str, private_key: str) -> dict[str, Any]:
    """The App's own record, read with a JWT signed for each attempt.

    A transient failure is tried once more. The JWT and the request's
    timeout both last a minute, so a retry after a timeout needs a JWT
    of its own. A redirect, a refusal or a reply that cannot be a
    record is not retried.
    """
    try:
        return read_record(app_jwt(client_id, private_key))
    except TransientError:
        time.sleep(github.RETRY_DELAY_SECONDS)
    return read_record(app_jwt(client_id, private_key))
