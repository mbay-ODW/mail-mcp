"""Token binding: only tokens of the allowed OIDC clients get in."""

import httpx
import pytest
from starlette.testclient import TestClient

from mail_mcp import server as srv
from mail_mcp.oidc_guard import (
    allowed_client_ids,
    check_introspection,
    looks_like_non_access_token,
)

OWN = frozenset({"own-mcp"})


def test_default_is_own_client_only():
    assert allowed_client_ids("own-mcp") == OWN
    assert allowed_client_ids("own-mcp", " ") == OWN


def test_explicit_list_replaces_default():
    assert allowed_client_ids("own-mcp", "a, b,,") == frozenset({"a", "b"})


@pytest.mark.parametrize(
    "data",
    [
        {"active": True, "client_id": "other-app"},  # foreign client
        {"active": True},  # field missing
        {"active": True, "client_id": ""},
        {"active": True, "client_id": ["own-mcp"]},  # wrong type
        {"active": False, "client_id": "own-mcp"},
        {"active": "true", "client_id": "own-mcp"},  # not a real boolean
        {"active": True, "client_id": "own-mcp", "token_use": "refresh_token"},
        ["active"],
        None,
    ],
)
def test_denied(data):
    ok, _ = check_introspection(data, OWN)
    assert ok is False


def test_own_client_accepted():
    assert check_introspection({"active": True, "client_id": "own-mcp"}, OWN) == (True, "ok")
    ok, _ = check_introspection(
        {"active": True, "client_id": "own-mcp", "token_use": "access_token"}, OWN
    )
    assert ok is True


def test_empty_allow_list_denies():
    ok, _ = check_introspection({"active": True, "client_id": "own-mcp"}, frozenset())
    assert ok is False


def test_refresh_token_prefix():
    assert looks_like_non_access_token("authelia_rt_abc")
    assert not looks_like_non_access_token("authelia_at_abc")


# --- wiring: the HTTP gate really uses the check -------------------------------


@pytest.fixture
def app(monkeypatch):
    """Build the Starlette app of _run_sse without starting a server."""
    monkeypatch.setenv("MCP_API_KEY", "static-key-for-tests")
    monkeypatch.setenv("OIDC_INTROSPECTION_URL", "https://issuer.example/introspect")
    monkeypatch.setenv("OIDC_CLIENT_ID", "own-mcp")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "s3cret")
    monkeypatch.delenv("OIDC_ALLOWED_CLIENT_IDS", raising=False)
    monkeypatch.setenv("EMAIL_DB_ENABLED", "false")
    captured = {}
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda a, **kw: captured.setdefault("app", a))
    srv._run_sse()
    return captured["app"]


def _fake_issuer(monkeypatch, responses, seen):
    async def post(self, url, data=None, auth=None, timeout=None, **kw):
        seen.append(dict(data))
        status, body = responses[data["token"]]
        return httpx.Response(status, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)


INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}
HEADERS = {"Accept": "application/json, text/event-stream"}


def _call(client, token):
    return client.post("/mcp", json=INIT, headers={**HEADERS, "Authorization": f"Bearer {token}"})


def test_http_gate(app, monkeypatch):
    seen: list[dict] = []
    _fake_issuer(
        monkeypatch,
        {
            "tok-own": (200, {"active": True, "client_id": "own-mcp"}),
            "tok-foreign": (200, {"active": True, "client_id": "photo-app"}),
            "tok-nofield": (200, {"active": True}),
            "tok-inactive": (200, {"active": False}),
            "tok-error": (500, {"active": True, "client_id": "own-mcp"}),
        },
        seen,
    )
    with TestClient(app) as client:
        assert _call(client, "tok-own").status_code == 200
        assert _call(client, "static-key-for-tests").status_code == 200
        for bad in ("tok-foreign", "tok-nofield", "tok-inactive", "tok-error"):
            assert _call(client, bad).status_code == 401, bad
        # refresh tokens never reach the issuer
        before = len(seen)
        assert _call(client, "authelia_rt_xyz").status_code == 401
        assert len(seen) == before
        assert client.post("/mcp", json=INIT, headers=HEADERS).status_code == 401
        # an empty bearer value never matches
        assert _call(client, "").status_code == 401
    assert all(d.get("token_type_hint") == "access_token" for d in seen)


def test_messages_mount_is_gated(app, monkeypatch):
    """Classic SSE posts go through the same check. Past the gate the transport
    answers 400 here, because the request names no session."""
    _fake_issuer(
        monkeypatch,
        {
            "tok-own": (200, {"active": True, "client_id": "own-mcp"}),
            "tok-foreign": (200, {"active": True, "client_id": "photo-app"}),
        },
        [],
    )

    def post(client, token=None):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        return client.post("/messages/", json=INIT, headers=headers).status_code

    with TestClient(app) as client:
        assert post(client) == 401
        assert post(client, "tok-foreign") == 401
        assert post(client, "tok-own") == 400
        assert post(client, "static-key-for-tests") == 400


@pytest.mark.parametrize("key", ["", "static-key-for-tests"])
def test_empty_key_and_allow_list_from_env(monkeypatch, key):
    monkeypatch.setenv("MCP_API_KEY", key)
    monkeypatch.setenv("OIDC_INTROSPECTION_URL", "https://issuer.example/introspect")
    monkeypatch.setenv("OIDC_CLIENT_ID", "own-mcp")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "s3cret")
    monkeypatch.setenv("OIDC_ALLOWED_CLIENT_IDS", "other-mcp")
    monkeypatch.setenv("EMAIL_DB_ENABLED", "false")
    captured = {}
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda a, **kw: captured.setdefault("app", a))
    srv._run_sse()
    _fake_issuer(
        monkeypatch,
        {
            "tok-own": (200, {"active": True, "client_id": "own-mcp"}),
            "tok-other": (200, {"active": True, "client_id": "other-mcp"}),
        },
        [],
    )
    with TestClient(captured["app"]) as client:
        assert client.post("/mcp", json=INIT, headers=HEADERS).status_code == 401
        assert _call(client, "tok-other").status_code == 200
        # a set list replaces the default
        assert _call(client, "tok-own").status_code == 401


# --- /internal/* keeps its own token and is not opened by the MCP credentials ---

INTERNAL_TOKEN = "i" * 40
INTERNAL_PATHS = ("/internal/outbound", "/internal/known")


@pytest.fixture
def internal_app(monkeypatch, request):
    monkeypatch.setenv("MAIL_INTERNAL_TOKEN", INTERNAL_TOKEN)
    return request.getfixturevalue("app")


@pytest.mark.parametrize("path", INTERNAL_PATHS)
def test_internal_needs_its_own_token(internal_app, monkeypatch, path):
    seen: list[dict] = []
    _fake_issuer(monkeypatch, {"tok-own": (200, {"active": True, "client_id": "own-mcp"})}, seen)

    def post(client, token=None):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        # not JSON: behind the gate this is a 422, before anything touches IMAP
        return client.post(path, content=b"x", headers=headers).status_code

    with TestClient(internal_app) as client:
        # the OIDC token is valid for the MCP routes ...
        assert _call(client, "tok-own").status_code == 200
        asked = len(seen)
        # ... but opens nothing under /internal, and neither does the static key
        for token in (None, "", "wrong", "tok-own", "static-key-for-tests"):
            assert post(client, token) == 401, token
        assert len(seen) == asked
        assert post(client, INTERNAL_TOKEN) == 422


@pytest.mark.parametrize("path", INTERNAL_PATHS)
def test_internal_needs_token_even_without_mcp_auth(monkeypatch, path):
    for key in ("MCP_API_KEY", "OIDC_INTROSPECTION_URL", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET"):
        monkeypatch.setenv(key, "")
    monkeypatch.setenv("ALLOW_NO_AUTH", "true")
    monkeypatch.setenv("MAIL_INTERNAL_TOKEN", INTERNAL_TOKEN)
    monkeypatch.setenv("EMAIL_DB_ENABLED", "false")
    captured = {}
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda a, **kw: captured.setdefault("app", a))
    srv._run_sse()
    with TestClient(captured["app"]) as client:
        assert client.post(path, content=b"x").status_code == 401
