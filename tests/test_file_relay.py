"""File-Relay: get_attachment(as_link) and attach_from with relay links.

Runs against a small fake relay (http.server in a thread) that implements
``POST /intern/ablegen`` and ``GET /f/<id>`` like the real file-relay, and
the in-process IMAP test server.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from mail_mcp import transfer

from .test_seen_regression import _call, _mail, imap  # noqa: F401 (fixture)

TOKEN = "intern-test-token"
PUBLIC_HOST = "relay.test"
PDF = b"%PDF-1.7 Foerderbescheid " + b"x" * 100_000


class _FakeRelay:
    def __init__(self) -> None:
        self.files: dict[str, tuple[bytes, str]] = {}
        self.requests: list[dict] = []
        self.status = 201
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep pytest output clean
                pass

            def do_POST(self):  # noqa: N802
                parts = urlsplit(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                relay.requests.append(
                    {
                        "path": parts.path,
                        "query": query,
                        "auth": self.headers.get("Authorization"),
                        "content_type": self.headers.get("Content-Type"),
                        "body": body,
                    }
                )
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self._reply(401, {"detail": "token"})
                if relay.status != 201:
                    return self._reply(relay.status, {"detail": "nein"})
                upload_id = f"u{len(relay.files) + 1}"
                relay.files[upload_id] = (body, query["filename"])
                self._reply(
                    201,
                    {
                        "upload_id": upload_id,
                        "download_url": f"https://{PUBLIC_HOST}/f/{upload_id}",
                        "filename": query["filename"],
                        "mime_type": self.headers.get("Content-Type"),
                        "size_bytes": len(body),
                        "sha256": hashlib.sha256(body).hexdigest(),
                        "expires_in_seconds": 3600,
                        "max_downloads": int(query.get("max_downloads", 1)),
                    },
                )

            def do_GET(self):  # noqa: N802
                relay.requests.append({"path": self.path, "method": "GET"})
                upload_id = self.path.rsplit("/", 1)[-1]
                if not self.path.startswith("/f/") or upload_id not in relay.files:
                    return self._reply(404, {})
                data, name = relay.files[upload_id]
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{name}")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _reply(self, status: int, payload: dict) -> None:
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def relay(monkeypatch):
    fake = _FakeRelay()
    monkeypatch.setattr(transfer, "_cfg", None)
    monkeypatch.setenv("RELAY_INTERN_URL", fake.url)
    monkeypatch.setenv("RELAY_INTERN_TOKEN", TOKEN)
    monkeypatch.setenv("RELAY_PUBLIC_HOST", PUBLIC_HOST)
    yield fake
    fake.stop()
    transfer._cfg = None


@pytest.fixture
def no_relay(monkeypatch):
    monkeypatch.setattr(transfer, "_cfg", None)
    monkeypatch.delenv("RELAY_INTERN_TOKEN", raising=False)
    monkeypatch.delenv("RELAY_INTERN_URL", raising=False)
    monkeypatch.delenv("RELAY_PUBLIC_HOST", raising=False)
    yield
    transfer._cfg = None


def _add_mail(server) -> int:
    return server.add(_mail("Bescheid", "Anbei.", attachments=[("Bescheid.pdf", PDF)]))


# ---------------------------------------------------------------------------
# get_attachment(as_link)
# ---------------------------------------------------------------------------


async def test_get_attachment_returns_link(imap, relay):  # noqa: F811
    uid = _add_mail(imap)
    out = ast.literal_eval(await _call("get_attachment", uid=str(uid), max_downloads=2))

    assert out["filename"] == "Bescheid.pdf" and out["size"] == len(PDF)
    assert "data_base64" not in out
    assert out["download_url"] == f"https://{PUBLIC_HOST}/f/u1"
    assert out["expires_in_seconds"] == 3600
    assert out["max_downloads"] == 2
    assert out["sha256"] == hashlib.sha256(PDF).hexdigest()
    assert "post_document" in out["link_hint"] and "attach_from" in out["link_hint"]

    req = relay.requests[0]
    assert req["path"] == "/intern/ablegen"
    assert req["auth"] == f"Bearer {TOKEN}"
    assert req["query"] == {
        "filename": "Bescheid.pdf",
        "quelle": "mail-mcp",
        "max_downloads": "2",
    }
    assert req["content_type"] == "application/pdf"
    assert req["body"] == PDF


async def test_get_attachment_as_link_false_keeps_old_behaviour(imap, relay):  # noqa: F811
    uid = _add_mail(imap)
    out = ast.literal_eval(await _call("get_attachment", uid=str(uid), as_link=False))
    assert set(out) == {"uid", "filename", "content_type", "size"}
    assert relay.requests == []


async def test_get_attachment_without_token_returns_metadata_and_hint(imap, no_relay):  # noqa: F811
    uid = _add_mail(imap)
    out = ast.literal_eval(await _call("get_attachment", uid=str(uid)))
    assert out["filename"] == "Bescheid.pdf" and out["size"] == len(PDF)
    assert "download_url" not in out
    assert "RELAY_INTERN_TOKEN" in out["link_hint"]


async def test_get_attachment_relay_refuses(imap, relay):  # noqa: F811
    relay.status = 413
    uid = _add_mail(imap)
    out = ast.literal_eval(await _call("get_attachment", uid=str(uid)))
    assert out["download_url"] is None
    assert "413" in out["link_error"]
    assert out["size"] == len(PDF)


async def test_get_attachment_include_data_still_works(imap, relay):  # noqa: F811
    small = b"%PDF-1.7 klein"
    uid = imap.add(_mail("Klein", "x", attachments=[("klein.pdf", small)]))
    out = ast.literal_eval(await _call("get_attachment", uid=str(uid), include_data=True))
    assert base64.b64decode(out["data_base64"]) == small
    assert out["download_url"].startswith(f"https://{PUBLIC_HOST}/f/")


# ---------------------------------------------------------------------------
# relay_ablegen
# ---------------------------------------------------------------------------


async def test_relay_ablegen_without_token(no_relay):
    with pytest.raises(transfer.RelayNotConfigured, match="RELAY_INTERN_TOKEN"):
        await transfer.relay_ablegen(b"x", "a.pdf", "application/pdf")


@pytest.mark.parametrize("n", [0, 4])
async def test_relay_ablegen_max_downloads_range(relay, n):
    with pytest.raises(ValueError, match="1–3"):
        await transfer.relay_ablegen(b"x", "a.pdf", max_downloads=n)


async def test_relay_ablegen_wrong_token(relay, monkeypatch):
    monkeypatch.setattr(transfer, "_cfg", None)
    monkeypatch.setenv("RELAY_INTERN_TOKEN", "falsch")
    with pytest.raises(RuntimeError, match="401"):
        await transfer.relay_ablegen(b"x", "a.pdf")


# ---------------------------------------------------------------------------
# attach_from url → relay host rewritten to RELAY_INTERN_URL
# ---------------------------------------------------------------------------


async def test_attach_from_relay_link_fetched_internally(relay):
    link = (await transfer.relay_ablegen(PDF, "Bescheid.pdf", "application/pdf"))["download_url"]
    out = await transfer.resolve_attach_from([{"source": "url", "url": link}])
    assert out[0]["filename"] == "Bescheid.pdf"
    assert out[0]["content_type"] == "application/pdf"
    assert base64.b64decode(out[0]["data_base64"]) == PDF
    # fetched from the fake relay (127.0.0.1, a private address) under the same path
    assert relay.requests[-1] == {"path": "/f/u1", "method": "GET"}


def test_relay_rewrite_only_for_relay_host(relay):
    assert transfer._relay_intern_url(f"https://{PUBLIC_HOST}/f/abc?x=1") == (
        f"{relay.url}/f/abc?x=1"
    )
    assert transfer._relay_intern_url(f"https://{PUBLIC_HOST.upper()}/f/abc") == (
        f"{relay.url}/f/abc"
    )
    assert transfer._relay_intern_url(f"http://{PUBLIC_HOST}/f/abc") is None
    assert transfer._relay_intern_url(f"https://{PUBLIC_HOST}:8443/f/abc") is None
    assert transfer._relay_intern_url("https://other.test/f/abc") is None
    assert transfer._relay_intern_url(f"https://{PUBLIC_HOST}.evil.test/f/abc") is None


@pytest.mark.parametrize(
    "url", [f"http://{PUBLIC_HOST}/f/u1", "https://127.0.0.1/f/u1", "https://localhost/f/u1"]
)
async def test_other_hosts_still_checked(relay, url):
    with pytest.raises(ValueError):
        await transfer.resolve_attach_from([{"source": "url", "url": url}])
