"""
IMAP/SMTP MCP Server - MCP Protocol Interface

Provides email management capabilities via the MCP (Model Context Protocol).
Supports stdio (local) and SSE (remote via Traefik + Authelia OIDC) transport.
"""

import asyncio
import logging
import os

import jsonschema
from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
)

from .oidc_guard import allowed_client_ids, check_introspection, looks_like_non_access_token
from .outbound import check_tool_allowed, internal_routes
from .tools import get_all_tools, handle_imap_tool, handle_smtp_tool

_log_level = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, _log_level, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
)


async def list_tools(
    ctx: ServerRequestContext, params: PaginatedRequestParams | None
) -> ListToolsResult:
    """List all available tools."""
    return ListToolsResult(tools=get_all_tools())


def _sent_folder() -> str:
    from .client import get_imap_client
    from .operations.drafts import find_sent_folder

    return find_sent_folder(get_imap_client()._ensure_connected())


async def _dispatch_tool(name: str, arguments: dict) -> list:
    """Handle tool calls. Errors stay plain text without isError on purpose."""
    try:
        check_tool_allowed(name, arguments, _sent_folder)
        result = await handle_imap_tool(name, arguments)
        if result is not None:
            return result
        result = await handle_smtp_tool(name, arguments)
        if result is not None:
            return result
        raise ValueError(f"Unknown tool: {name}")
    except Exception as e:
        return [TextContent(type="text", text=f"Error: {str(e)}")]


def _error_result(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


async def call_tool(ctx: ServerRequestContext, params: CallToolRequestParams) -> CallToolResult:
    """mcp 2.x no longer validates arguments or wraps exceptions, so both happen here."""
    arguments = params.arguments or {}
    try:
        tool = next((t for t in get_all_tools() if t.name == params.name), None)
        if tool is not None:
            try:
                jsonschema.validate(arguments, tool.input_schema)
            except jsonschema.ValidationError as e:
                return _error_result(f"Input validation error: {e.message}")
        return CallToolResult(content=await _dispatch_tool(params.name, arguments), is_error=False)
    except Exception as e:
        return _error_result(str(e))


# Create MCP Server
app = Server("mail-mcp", on_list_tools=list_tools, on_call_tool=call_tool)


# ---------------------------------------------------------------------------
# SSE Transport with OIDC Introspection (Traefik + Authelia)
# ---------------------------------------------------------------------------


def _start_db_syncer() -> None:
    """Initialise SQLite store and start background sync if EMAIL_DB_ENABLED=true."""
    from .config import DBConfig
    from .db import EmailSyncer, init_email_store

    cfg = DBConfig.from_env()
    if not cfg.enabled:
        return

    store = init_email_store(cfg.path)
    syncer = EmailSyncer(
        store=store,
        sync_interval=cfg.sync_interval,
        sync_days=cfg.sync_days,
    )
    syncer.start()
    logging.info(
        "Email DB enabled: path=%s interval=%ds days=%d",
        cfg.path,
        cfg.sync_interval,
        cfg.sync_days,
    )


def _run_sse() -> None:
    import httpx
    import uvicorn
    from mcp.server.sse import SseServerTransport
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import Response
    from starlette.routing import Mount, Route

    mcp_api_key = os.getenv("MCP_API_KEY", "")
    oidc_introspection_url = os.getenv("OIDC_INTROSPECTION_URL", "")
    oidc_client_id = os.getenv("OIDC_CLIENT_ID", "")
    oidc_client_secret = os.getenv("OIDC_CLIENT_SECRET", "")
    # Tokens are only accepted when they were issued to one of these clients.
    # Default: this server's own client. Without this check every active token
    # of the issuer, whichever client it belongs to, would be let in.
    oidc_allowed_clients = allowed_client_ids(
        oidc_client_id, os.getenv("OIDC_ALLOWED_CLIENT_IDS", "")
    )

    auth_configured = bool(mcp_api_key) or all(
        (oidc_introspection_url, oidc_client_id, oidc_client_secret)
    )
    # Fail closed: without any credentials configured the server must not start.
    # ALLOW_NO_AUTH=true is only for local development.
    if not auth_configured:
        if os.getenv("ALLOW_NO_AUTH", "").lower() not in ("1", "true", "yes"):
            raise SystemExit(
                "[auth] Neither MCP_API_KEY nor a complete OIDC triple configured - "
                "refusing to start (set ALLOW_NO_AUTH=true for local dev only)."
            )
        logging.warning("[auth] ALLOW_NO_AUTH set - ALL requests pass unauthenticated.")

    _start_db_syncer()

    # Auth result: (ok, reason). reason ∈ {None, "no_header", "invalid_token"}.
    # See _unauthorized() for how each reason is translated to a 401 response.
    async def _is_authorized(request: Request) -> tuple[bool, str | None]:
        if not auth_configured:
            return True, None
        auth = request.headers.get("Authorization", "")
        logging.debug(
            "Auth check: has_auth=%s starts_bearer=%s has_introspection_url=%s has_client_id=%s has_client_secret=%s",
            bool(auth),
            auth.startswith("Bearer "),
            bool(oidc_introspection_url),
            bool(oidc_client_id),
            bool(oidc_client_secret),
        )
        if not auth:
            return False, "no_header"
        if mcp_api_key and auth == f"Bearer {mcp_api_key}":
            logging.info("Auth OK: statischer Bearer Token")
            return True, None
        if not auth.startswith("Bearer "):
            return False, "invalid_token"
        if oidc_introspection_url and oidc_client_id and oidc_client_secret:
            jwt_token = auth[7:]
            if looks_like_non_access_token(jwt_token):
                logging.warning("[auth] DENY: not an access token")
                return False, "invalid_token"
            try:
                async with httpx.AsyncClient() as client:
                    resp = await client.post(
                        oidc_introspection_url,
                        data={"token": jwt_token, "token_type_hint": "access_token"},
                        auth=(oidc_client_id, oidc_client_secret),
                        timeout=5.0,
                    )
                    if resp.status_code != 200:
                        logging.warning("[auth] DENY: introspection HTTP %s", resp.status_code)
                        return False, "invalid_token"
                    ok, why = check_introspection(resp.json(), oidc_allowed_clients)
                    if ok:
                        logging.info("Auth OK: OIDC Introspection")
                        return True, None
                    logging.warning("[auth] DENY: %s", why)
                    return False, "invalid_token"
            except Exception as e:
                logging.error("Introspection fehlgeschlagen: %s", e)
                return False, "invalid_token"
        return False, "invalid_token"

    def _unauthorized(reason: str | None) -> Response:
        """Build a 401. With reason="invalid_token" we add an RFC 6750
        WWW-Authenticate hint so the OAuth client runs the silent
        refresh-token flow. With reason="no_header" we deliberately omit
        the header – sending `Bearer realm="..."` would short-circuit
        Claude.ai's OAuth discovery and prevent it from reaching
        Authelia."""
        if reason == "invalid_token":
            www = (
                'Bearer realm="mail-mcp", error="invalid_token", '
                'error_description="The access token expired or is invalid"'
            )
            return Response(
                "Unauthorized",
                status_code=401,
                headers={"WWW-Authenticate": www},
            )
        return Response("Unauthorized", status_code=401)

    sse = SseServerTransport("/messages/")

    async def handle_sse(request: Request):
        ok, reason = await _is_authorized(request)
        if not ok:
            return _unauthorized(reason)
        async with sse.connect_sse(request.scope, request.receive, request._send) as streams:
            await app.run(streams[0], streams[1], app.create_initialization_options())
        # Must return Response() – otherwise Starlette calls None() on disconnect
        # and logs "Exception in ASGI application" (MCP SDK ≥ 1.6 requirement)
        return Response()

    async def handle_messages(scope, receive, send):
        """The /messages/ endpoint carries the client's JSON-RPC calls for an SSE
        session, so it needs the same check as every other route -- mounting
        SseServerTransport.handle_post_message directly bypasses _is_authorized."""
        ok, reason = await _is_authorized(Request(scope, receive=receive))
        if not ok:
            await _unauthorized(reason)(scope, receive, send)
            return
        await sse.handle_post_message(scope, receive, send)

    # Streamable-HTTP transport (current MCP spec). Stateful via
    # StreamableHTTPSessionManager – one `initialize` then many tool
    # calls on the same Mcp-Session-Id. Stateless mode rejects every
    # call after the first with "Received request before initialization
    # was complete".
    import contextlib
    from collections.abc import AsyncIterator

    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    class _AlreadySent(Response):
        """No-op response for handlers that have already streamed their
        full response via the raw ASGI `send` callable. Returning a
        regular Response would make Starlette try to send a second one
        and crash with 'response already completed'."""

        def __init__(self) -> None:
            super().__init__(content=b"", status_code=200)

        async def __call__(self, scope, receive, send):  # noqa: D401
            return

    session_manager = StreamableHTTPSessionManager(
        app=app,
        json_response=True,
        # mcp 2.x limits bodies to 4 MiB; base64 attachments need more.
        max_request_body_size=32 * 1024 * 1024,
    )

    async def handle_streamable_http(request: Request):
        ok, reason = await _is_authorized(request)
        if not ok:
            logging.warning(
                "Streamable-HTTP denied – unauthenticated (%s) reason=%s", request.url.path, reason
            )
            return _unauthorized(reason)
        logging.debug("Streamable-HTTP request (%s) from %s", request.url.path, request.client)
        await session_manager.handle_request(request.scope, request.receive, request._send)
        return _AlreadySent()

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with session_manager.run():
            logging.info("StreamableHTTPSessionManager started")
            yield
            logging.info("StreamableHTTPSessionManager stopping")

    starlette_app = Starlette(
        routes=[
            # Streamable-HTTP (current spec) – Claude.ai uses this first.
            Route("/sse", endpoint=handle_streamable_http, methods=["POST"]),
            Route("/mcp", endpoint=handle_streamable_http, methods=["POST"]),
            # Classic SSE (Claude Desktop / older clients).
            Route("/sse", endpoint=handle_sse, methods=["GET"]),
            Mount("/messages/", app=handle_messages),
            # Guarded by their own token (MAIL_INTERNAL_TOKEN), not by _is_authorized.
            *internal_routes(),
        ],
        lifespan=lifespan,
    )

    port = int(os.getenv("PORT", "8000"))
    logging.info("Starting mail-mcp SSE server on port %d", port)
    uvicorn.run(starlette_app, host="0.0.0.0", port=port)


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


async def _main_stdio():
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


def run():
    """Synchronous entry point for console script."""
    if os.getenv("MCP_TRANSPORT", "stdio") == "sse":
        _run_sse()
    else:
        asyncio.run(_main_stdio())


if __name__ == "__main__":
    run()
