# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Authenticating as the App: a short-lived JWT and a read of its record."""

from __future__ import annotations

import base64
import http.client
import http.server
import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from email.message import Message
from importlib import import_module
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
bot_app = import_module("bot_app")
github = import_module("bot_github")
preflight = import_module("preflight")

CLIENT_ID = "Iv23liB4s8f6cI7i0oQB"
# Never a real key: the signing is stubbed wherever this is passed.
KEY = "not-a-key-" + "x" * 64
RECORD: dict[str, Any] = {"slug": "a-bot", "permissions": {"contents": "read"}}


def unpad(part: str) -> bytes:
    """Decode one unpadded base64url segment of a JWT."""
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


class FakeReply:
    """What ``urlopen`` returns: a context manager with a body."""

    def __init__(self, body: bytes) -> None:
        """Hold the body the reply will yield."""
        self.body = body

    def __enter__(self) -> FakeReply:
        """Enter the ``with`` block."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Leave the ``with`` block."""

    def read(self, limit: int = -1) -> bytes:
        """The body, cut to ``limit`` bytes as a real reply would be."""
        return self.body if limit < 0 else self.body[:limit]


class FakeGitHub:
    """Stands in for ``urlopen``, recording each request it receives."""

    def __init__(self, reply: Any = None, error: Exception | None = None) -> None:
        """Answer every request with ``reply``, or raise ``error``.

        Bytes are sent as they are; anything else as JSON.
        """
        self.reply = reply
        self.error = error
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request: urllib.request.Request, timeout: float) -> FakeReply:
        """Record the request, then answer or fail."""
        del timeout
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        if isinstance(self.reply, bytes):
            return FakeReply(self.reply)
        return FakeReply(json.dumps(self.reply).encode())


def refusal(code: int) -> urllib.error.HTTPError:
    """The error ``open`` raises for an HTTP status it does not handle."""
    return urllib.error.HTTPError(
        bot_app.APP_URL, code, "refused", Message(), io.BytesIO(b"{}")
    )


class Scripted:
    """Stands in for the opener's ``open``: one outcome per request, in order."""

    def __init__(self, *outcomes: Any) -> None:
        """Raise each exception; send bytes as they are and the rest as JSON."""
        self.outcomes = list(outcomes)
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request: urllib.request.Request, timeout: float) -> FakeReply:
        """Record the request, then give the next outcome."""
        del timeout
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, bytes):
            return FakeReply(outcome)
        return FakeReply(json.dumps(outcome).encode())

    def tokens(self) -> list[str]:
        """The JWT each request carried."""
        return [
            str(request.get_header("Authorization")).removeprefix("Bearer ")
            for request in self.requests
        ]


class Canned(http.server.BaseHTTPRequestHandler):
    """Answer every GET with the server's bytes, recording the request."""

    def do_GET(self) -> None:
        """Record the path and the credential, then send the canned reply."""
        server = cast("CannedServer", self.server)
        server.seen.append((self.path, str(self.headers.get("Authorization"))))
        self.wfile.write(server.reply)

    def log_message(self, format: str, *args: Any) -> None:
        """Keep access logs out of the suite's output."""


class CannedServer(http.server.HTTPServer):
    """A loopback server that sends ``reply`` verbatim to every request."""

    def __init__(self, reply: bytes) -> None:
        """Listen on a free loopback port."""
        super().__init__(("127.0.0.1", 0), Canned)
        self.reply = reply
        self.seen: list[tuple[str, str]] = []

    @property
    def url(self) -> str:
        """Where a client reaches this server's ``/app``."""
        return f"http://127.0.0.1:{self.server_port}/app"


class JwtTest(unittest.TestCase):
    """``app_jwt`` issues an RS256 token the App can authenticate with."""

    def test_claims(self) -> None:
        """RS256, backdated a minute, valid a minute, issued by the client id."""
        signed: list[tuple[bytes, str]] = []

        def fake_sign(data: bytes, key: str) -> bytes:
            signed.append((data, key))
            return b"\x00signature"

        with patch.object(bot_app, "sign_rs256", side_effect=fake_sign):
            token = bot_app.app_jwt(CLIENT_ID, KEY, now=1_000_000)
        header, payload, signature = token.split(".")
        self.assertEqual(json.loads(unpad(header)), {"alg": "RS256", "typ": "JWT"})
        self.assertEqual(
            json.loads(unpad(payload)),
            {"iat": 999_940, "exp": 1_000_060, "iss": CLIENT_ID},
        )
        self.assertEqual(unpad(signature), b"\x00signature")
        self.assertEqual(signed, [(f"{header}.{payload}".encode(), KEY)])
        self.assertNotIn("=", token)

    @unittest.skipUnless(shutil.which("openssl"), "openssl is not installed")
    def test_signature_verifies_with_the_public_key(self) -> None:
        """openssl signs with the key on stdin, and the signature checks out."""

        def openssl(*args: str, stdin: str | None = None) -> str:
            return subprocess.run(
                ["openssl", *args],
                input=stdin,
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            ).stdout

        with tempfile.TemporaryDirectory() as holder:
            root = Path(holder)
            key = openssl("genrsa", "2048")
            (root / "public.pem").write_text(
                openssl("pkey", "-pubout", stdin=key), encoding="utf-8"
            )
            (root / "data").write_bytes(b"header.payload")
            (root / "signature").write_bytes(bot_app.sign_rs256(b"header.payload", key))
            verified = subprocess.run(
                [
                    "openssl",
                    "dgst",
                    "-sha256",
                    "-verify",
                    str(root / "public.pem"),
                    "-signature",
                    str(root / "signature"),
                    str(root / "data"),
                ],
                capture_output=True,
                check=False,
                timeout=30,
            )
        self.assertEqual(verified.returncode, 0)

    def test_signing_failure_names_no_key(self) -> None:
        """A key openssl cannot use fails, and what openssl said is dropped."""
        failed = subprocess.CompletedProcess([], 1, stdout=b"", stderr=KEY.encode())
        with (
            patch.object(bot_app.subprocess, "run", return_value=failed),
            self.assertRaises(bot_app.AppError) as caught,
        ):
            bot_app.sign_rs256(b"data", KEY)
        self.assertNotIn(KEY, str(caught.exception))

    def test_missing_openssl_fails(self) -> None:
        """No openssl on the runner is a failure, not a silent skip."""
        with (
            patch.object(bot_app.shutil, "which", return_value=None),
            self.assertRaises(bot_app.AppError),
        ):
            bot_app.sign_rs256(b"data", KEY)

    @unittest.expectedFailure
    def test_signs_with_the_key_format_a_github_app_issues(self) -> None:
        """A PKCS#1 key the credential check accepts signs, and verifies.

        OpenSSL 3's ``genrsa`` writes PKCS#8, which the gate refuses;
        LibreSSL's writes PKCS#1 and has no ``-traditional``.
        """
        binary = str(bot_app.OPENSSL)
        if not Path(binary).is_file():
            self.skipTest(f"{binary} is not installed")

        def openssl(*args: str, stdin: str | None = None) -> str:
            return subprocess.run(
                [binary, *args],
                input=stdin,
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            ).stdout

        key = openssl("genrsa", "2048")
        if not key.startswith(preflight.PEM_HEAD):
            key = openssl("pkey", "-traditional", stdin=key)
        with redirect_stdout(io.StringIO()):
            preflight.check_credentials(CLIENT_ID, key, "")
        with tempfile.TemporaryDirectory() as holder:
            root = Path(holder)
            (root / "public.pem").write_text(
                openssl("pkey", "-pubout", stdin=key), encoding="utf-8"
            )
            (root / "data").write_bytes(b"header.payload")
            for name, variant in (
                ("as issued", key),
                ("crlf", key.replace("\n", "\r\n")),
                ("no trailing newline", key.rstrip("\n")),
            ):
                with self.subTest(key=name):
                    (root / "signature").write_bytes(
                        bot_app.sign_rs256(b"header.payload", variant)
                    )
                    openssl(
                        "dgst",
                        "-sha256",
                        "-verify",
                        str(root / "public.pem"),
                        "-signature",
                        str(root / "signature"),
                        str(root / "data"),
                    )

    @unittest.expectedFailure
    def test_openssl_is_named_not_looked_up(self) -> None:
        """The binary handed the key is one fixed path, never a PATH lookup."""
        self.assertEqual(bot_app.OPENSSL, "/usr/bin/openssl")
        signed = subprocess.CompletedProcess([], 0, stdout=b"sig", stderr=b"")
        with (
            patch.object(bot_app, "OPENSSL", sys.executable),
            patch("shutil.which", side_effect=AssertionError("PATH lookup")),
            patch.object(bot_app.subprocess, "run", return_value=signed) as run,
        ):
            self.assertEqual(bot_app.sign_rs256(b"data", KEY), b"sig")
        self.assertEqual(run.call_args.args[0][0], sys.executable)

    @unittest.expectedFailure
    def test_missing_openssl_names_the_path(self) -> None:
        """No binary at the fixed path is a failure that says which path."""
        with (
            patch.object(bot_app, "OPENSSL", "/nonexistent/openssl"),
            self.assertRaises(bot_app.AppError) as caught,
        ):
            bot_app.sign_rs256(b"data", KEY)
        self.assertIn("/nonexistent/openssl", str(caught.exception))

    @unittest.expectedFailure
    def test_openssl_that_hangs_or_cannot_start_is_an_app_error(self) -> None:
        """A timeout or a failed start raises AppError, quoting nothing."""
        hung = subprocess.TimeoutExpired(
            ["openssl"], 30, output=KEY.encode(), stderr=KEY.encode()
        )
        for error in (hung, PermissionError(13, KEY), OSError(8, KEY)):
            with (
                self.subTest(error=type(error).__name__),
                patch.object(bot_app, "OPENSSL", sys.executable),
                patch.object(bot_app.subprocess, "run", side_effect=error),
                self.assertRaises(bot_app.AppError) as caught,
            ):
                bot_app.sign_rs256(b"data", KEY)
            self.assertNotIn(KEY, str(caught.exception))
            self.assertIsNone(caught.exception.__cause__)


class RecordTest(unittest.TestCase):
    """``read_permissions`` reads ``GET /app`` with the JWT and fails closed."""

    def test_record_is_read_with_the_jwt_as_bearer(self) -> None:
        """GET /app on the REST API, at the pinned version, with the JWT."""
        fake = FakeGitHub({"slug": "x", "permissions": {"contents": "write"}})
        with patch.object(bot_app.urllib.request, "urlopen", side_effect=fake):
            grants = bot_app.read_permissions("a.b.c")
        self.assertEqual(grants, {"contents": "write"})
        (request,) = fake.requests
        self.assertEqual(request.full_url, "https://api.github.com/app")
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), "Bearer a.b.c")
        self.assertEqual(request.get_header("X-github-api-version"), github.API_VERSION)

    def test_failed_or_unreadable_reply_fails_closed(self) -> None:
        """No reply, a refusal, or a reply without permissions is an error."""
        refused = urllib.error.HTTPError(
            "https://api.github.com/app", 401, "Unauthorized", Message(), None
        )
        for name, fake in (
            ("unreachable", FakeGitHub(error=urllib.error.URLError("down"))),
            ("refused", FakeGitHub(error=refused)),
            ("timed out", FakeGitHub(error=TimeoutError())),
            ("not json", FakeGitHub(b"<html>")),
            ("too large", FakeGitHub(b" " * (bot_app.MAX_REPLY_BYTES + 1))),
            ("not an object", FakeGitHub([])),
            ("no permissions", FakeGitHub({"slug": "x"})),
            ("permissions not an object", FakeGitHub({"permissions": []})),
        ):
            with (
                self.subTest(name=name),
                patch.object(bot_app.urllib.request, "urlopen", side_effect=fake),
                self.assertRaises(bot_app.AppError) as caught,
            ):
                bot_app.read_permissions("a.b.c")
            self.assertNotIn("a.b.c", str(caught.exception))

    def test_app_permissions_signs_then_reads(self) -> None:
        """The one entry point a caller needs: credentials in, grants out."""
        fake = FakeGitHub({"permissions": {"issues": "write"}})
        with (
            patch.object(bot_app, "sign_rs256", return_value=b"sig"),
            patch.object(bot_app.urllib.request, "urlopen", side_effect=fake),
        ):
            grants = bot_app.app_permissions(CLIENT_ID, KEY)
        self.assertEqual(grants, {"issues": "write"})
        (request,) = fake.requests
        token = str(request.get_header("Authorization")).removeprefix("Bearer ")
        self.assertEqual(json.loads(unpad(token.split(".")[1]))["iss"], CLIENT_ID)

    @unittest.expectedFailure
    def test_record_comes_back_whole(self) -> None:
        """The caller reads the slug as well as the permissions."""
        record = {**RECORD, "id": 7}
        fake = Scripted(record)
        with patch.object(bot_app.OPENER, "open", side_effect=fake):
            self.assertEqual(bot_app.read_record("a.b.c"), record)
        self.assertEqual(fake.tokens(), ["a.b.c"])

    @unittest.expectedFailure
    def test_refusal_is_closed_before_it_is_reported(self) -> None:
        """An HTTP error holds the response; it is closed, not left to leak."""
        body = io.BytesIO(b"{}")
        refused = urllib.error.HTTPError(
            bot_app.APP_URL, 401, "Unauthorized", Message(), body
        )
        with (
            patch.object(bot_app.OPENER, "open", side_effect=Scripted(refused)),
            self.assertRaises(bot_app.AppError),
        ):
            bot_app.read_record("a.b.c")
        self.assertTrue(body.closed)


class RetryTest(unittest.TestCase):
    """``app_record`` tries a transient failure once more, with a new JWT."""

    def read(self, fake: Scripted, clock: list[int] | None = None) -> Any:
        """Run ``app_record`` against ``fake``; signing and sleeping are stubbed.

        The sleeps asked for are left in ``self.sleeps``.
        """
        self.sleeps: list[float] = []
        times = clock or [1_000_000, 1_000_062]
        with (
            patch.object(bot_app, "sign_rs256", return_value=b"sig"),
            patch.object(bot_app.OPENER, "open", side_effect=fake),
            patch.object(bot_app.time, "time", side_effect=times),
            patch.object(bot_app.time, "sleep", side_effect=self.sleeps.append),
        ):
            return bot_app.app_record(CLIENT_ID, KEY)

    @unittest.expectedFailure
    def test_transient_status_is_retried_with_a_fresh_jwt(self) -> None:
        """A 502 then a 200 succeeds; the second JWT is signed at retry time."""
        fake = Scripted(refusal(502), RECORD)
        self.assertEqual(self.read(fake), RECORD)
        first, second = fake.tokens()
        self.assertNotEqual(first, second)
        issued = [json.loads(unpad(token.split(".")[1])) for token in (first, second)]
        self.assertEqual([claims["iat"] for claims in issued], [999_940, 1_000_002])
        self.assertEqual([claims["exp"] for claims in issued], [1_000_060, 1_000_122])
        self.assertEqual(self.sleeps, [github.RETRY_DELAY_SECONDS])

    @unittest.expectedFailure
    def test_second_transient_failure_fails_closed(self) -> None:
        """Two attempts in all: a 502 twice is an error naming the status."""
        fake = Scripted(refusal(502), refusal(502), RECORD)
        with self.assertRaises(bot_app.AppError) as caught:
            self.read(fake)
        self.assertEqual(len(fake.requests), 2)
        self.assertIn("502", str(caught.exception))

    @unittest.expectedFailure
    def test_timeout_and_connection_failures_are_retried(self) -> None:
        """No reply at all may be a blip: each is tried once more."""
        for error in (
            TimeoutError(),
            urllib.error.URLError("down"),
            ConnectionResetError(),
            http.client.BadStatusLine("junk"),
            http.client.IncompleteRead(b""),
        ):
            with self.subTest(error=type(error).__name__):
                fake = Scripted(error, RECORD)
                self.assertEqual(self.read(fake), RECORD)
                self.assertEqual(len(fake.requests), 2)
                self.assertNotEqual(*fake.tokens())

    @unittest.expectedFailure
    def test_refusals_and_bad_replies_are_tried_once(self) -> None:
        """A 3xx, a 4xx and a reply that cannot be a record never repeat."""
        cases: tuple[tuple[str, Any], ...] = (
            ("redirect", refusal(302)),
            ("unauthorised", refusal(401)),
            ("absent", refusal(404)),
            ("not json", b"<html>"),
            ("too large", b" " * (bot_app.MAX_REPLY_BYTES + 1)),
            ("not an object", []),
        )
        for name, outcome in cases:
            with self.subTest(name=name):
                fake = Scripted(outcome, RECORD)
                with self.assertRaises(bot_app.AppError) as caught:
                    self.read(fake)
                self.assertEqual(len(fake.requests), 1)
                self.assertEqual(self.sleeps, [])
                self.assertNotIn(fake.tokens()[0], str(caught.exception))


class LoopbackTest(unittest.TestCase):
    """The request against real servers: no redirect, no stray exception."""

    def serve(self, reply: bytes) -> CannedServer:
        """Start a loopback server that the test's cleanup stops."""
        server = CannedServer(reply)
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    @unittest.expectedFailure
    def test_redirect_is_never_followed(self) -> None:
        """A 3xx fails closed; the JWT goes nowhere the reply points."""
        body = json.dumps(RECORD).encode()
        target = self.serve(
            b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        origin = self.serve(
            f"HTTP/1.0 302 Found\r\nLocation: {target.url}\r\n"
            "Content-Length: 0\r\n\r\n".encode()
        )
        with (
            patch.object(bot_app, "APP_URL", origin.url),
            self.assertRaises(bot_app.AppError) as caught,
        ):
            bot_app.read_record("a.b.c")
        self.assertEqual(origin.seen, [("/app", "Bearer a.b.c")])
        self.assertEqual(target.seen, [])
        self.assertIn("302", str(caught.exception))
        self.assertNotIn("a.b.c", str(caught.exception))

    @unittest.expectedFailure
    def test_junk_status_line_is_an_app_error(self) -> None:
        """A reply that is not HTTP is tried twice, then fails as AppError."""
        origin = self.serve(b"junk\r\n\r\n")
        with (
            patch.object(bot_app, "APP_URL", origin.url),
            patch.object(bot_app, "sign_rs256", return_value=b"sig"),
            patch.object(bot_app.time, "sleep"),
            self.assertRaises(bot_app.AppError),
        ):
            bot_app.app_record(CLIENT_ID, KEY)
        self.assertEqual(len(origin.seen), 2)


if __name__ == "__main__":
    unittest.main()
