"""Guarded outbound path, used by a separate sending service.

Mail content comes from strangers and is read by a language model, so the
connector that reads mail should not be able to send it. With
``MAIL_SEND_TOOLS=false`` the ``send_*`` MCP tools disappear and mail leaves
only through ``POST /internal/outbound`` (Bearer ``MAIL_INTERNAL_TOKEN``).

This server resolves the real recipients itself – including Reply-To and
reply-all, which the caller cannot know beforehand – and transmits only if
**every** envelope recipient is in ``approved``. Otherwise nothing is sent and
the recipients are reported together with ``known``: whether the owner has
written to that address before (exact match in the Sent folder).
"""

from __future__ import annotations

import base64
import logging
import os
import re
from email import message_from_bytes
from email.message import Message
from email.utils import formatdate, getaddresses
from typing import Any

from . import compose
from .operations import drafts as draft_ops
from .smtp import Attachment
from .smtp.operations.send import _send_message, send_prepared

logger = logging.getLogger(__name__)

SEND_TOOLS = frozenset({"send_email", "send_reply", "send_forward", "send_draft"})

_ADDRESS_RX = re.compile(r"[a-z0-9._%+'=~&/-]+@[a-z0-9-]+(\.[a-z0-9-]+)+")
_MAX_SENT_HITS = 50


def send_tools_enabled() -> bool:
    return os.getenv("MAIL_SEND_TOOLS", "true").strip().lower() not in ("0", "false", "no", "off")


# -----------------------------------------------------------------------------
# Sent folder = evidence for "known recipient", so tools must not write to it
# -----------------------------------------------------------------------------


def _last_segment(folder: str) -> str:
    return re.split(r"[./\\]", folder.strip().strip('"').strip())[-1].casefold()


_SENT_NAMES = frozenset(_last_segment(f) for f in draft_ops._SENT_FOLDER_FALLBACKS)
_FOLDER_ARGS = {
    "create_folder": ("folder_name",),
    "delete_folder": ("folder_name",),
    "rename_folder": ("old_name", "new_name"),
    "move_email": ("target_folder",),
    "copy_email": ("target_folder",),
    "save_draft": ("drafts_folder",),
    "update_draft": ("drafts_folder",),
    "delete_draft": ("drafts_folder",),
    "save_reply_draft": ("drafts_folder",),
    "save_forward_draft": ("drafts_folder",),
}


def check_tool_allowed(name: str, arguments: dict, sent_folder=None) -> None:
    """Raise if a tool call is not available while sending is split off.

    ``sent_folder`` is a callable returning the account's real Sent folder; it
    is only evaluated for calls that name a folder.
    """
    if send_tools_enabled():
        return
    if name in SEND_TOOLS:
        raise ValueError(
            f"{name} ist hier abgeschaltet – gesendet wird über den Connector Versand."
        )
    folders = [arguments[key] for key in _FOLDER_ARGS.get(name, ()) if arguments.get(key)]
    if not folders:
        return
    blocked = set(_SENT_NAMES)
    if sent_folder is not None:
        blocked.add(_last_segment(sent_folder()))
    for folder in folders:
        if _last_segment(str(folder)) in blocked:
            raise ValueError("Der Gesendet-Ordner ist für dieses Werkzeug gesperrt.")


# -----------------------------------------------------------------------------
# Recipients
# -----------------------------------------------------------------------------


def envelope(*fields: list[str] | None) -> list[str]:
    """Plain, lower-cased, de-duplicated addresses of all recipient fields."""
    out: list[str] = []
    for field in fields:
        for _name, addr in getaddresses([str(v) for v in field or []]):
            addr = addr.strip().lower()
            if addr and addr not in out:
                out.append(addr)
    return out


def own_addresses(sender: str) -> set[str]:
    extra = os.getenv("MAIL_OWN_ADDRESSES", "")
    return {a.strip().lower() for a in [sender, *extra.split(",")] if a.strip()}


def known_recipients(connection, sender: str, addresses: list[str]) -> set[str]:
    """Those of ``addresses`` the owner has already written to."""
    own = own_addresses(sender)
    wanted = {a.strip().lower() for a in addresses}
    known = wanted & own
    # Only plain addresses go into an IMAP SEARCH string; anything else stays unknown.
    todo = sorted(a for a in wanted - own if _ADDRESS_RX.fullmatch(a))
    if not todo:
        return known
    folder = draft_ops.find_sent_folder(connection)
    typ, _ = connection.select(f'"{folder}"', readonly=True)
    if typ != "OK":
        logger.warning("Sent folder %r not readable, treating recipients as unknown", folder)
        return known
    for address in todo:
        if any(_sent_to(connection, header, address, own) for header in ("TO", "CC", "BCC")):
            known.add(address)
    return known


def _sent_to(connection, header: str, address: str, own: set[str]) -> bool:
    typ, data = connection.uid("SEARCH", None, header, f'"{address}"')
    uids = (data[0] or b"").split() if typ == "OK" and data else []
    if not uids:
        return False
    # SEARCH matches substrings (a@b.de also finds xa@b.de.evil) – compare exactly.
    spec = b",".join(uids[-_MAX_SENT_HITS:]).decode()
    typ, rows = connection.uid("FETCH", spec, "(BODY.PEEK[HEADER.FIELDS (FROM TO CC BCC)])")
    if typ != "OK":
        return False
    for row in rows or []:
        if not isinstance(row, tuple) or len(row) < 2:
            continue
        msg = message_from_bytes(row[1])
        if not set(envelope(msg.get_all("From", []))) & own:
            continue
        if address in envelope(msg.get_all(header, [])):
            return True
    return False


# -----------------------------------------------------------------------------
# Composition (shared by the MCP send tools and the internal endpoint)
# -----------------------------------------------------------------------------


def compose_outgoing(
    name: str, arguments: dict, connection, *, sender: str, cfg: compose.ComposeConfig
) -> compose.Composed:
    """Build the message for send_email / send_reply / send_forward.

    Extra attachments are added by the caller, after the recipient check.
    ``connection`` is a callable so send_email needs no IMAP round trip.
    """
    signature = bool(arguments.get("signature", True))

    def original(mid_key: str) -> Message:
        conn = connection()
        folder = arguments.get("original_folder") or "INBOX"
        uid = arguments.get("original_uid")
        if uid is None:
            mid = arguments.get(mid_key)
            if not mid:
                raise ValueError(f"original_uid or {mid_key} is required")
            uid = compose.find_uid_by_message_id(conn, folder, mid)
        return compose.fetch_original(conn, folder, int(uid))

    if name == "send_email":
        if not arguments.get("body_text") and not arguments.get("body_html"):
            raise ValueError("body_text or body_html is required")
        text, html = compose.assemble_bodies(
            arguments.get("body_text"), arguments.get("body_html"), signature=signature, cfg=cfg
        )
        return compose.Composed(
            to=arguments["to"],
            cc=arguments.get("cc"),
            bcc=arguments.get("bcc"),
            subject=arguments["subject"],
            body_text=text,
            body_html=html,
        )
    if name == "send_reply":
        return compose.compose_reply(
            original("reply_to_message_id"),
            own_address=sender,
            body_text=arguments.get("body_text"),
            body_html=arguments.get("body_html"),
            reply_all=arguments.get("reply_all", False),
            include_quote=arguments.get("quote_original", True),
            signature=signature,
            to=arguments.get("to"),
            cc=arguments.get("cc"),
            cfg=cfg,
        )
    if name == "send_forward":
        return compose.compose_forward(
            original("original_message_id"),
            to=arguments["to"],
            cc=arguments.get("cc"),
            bcc=arguments.get("bcc"),
            body_text=arguments.get("body_text"),
            body_html=arguments.get("body_html"),
            forward_attachments=arguments.get("forward_attachments", True),
            signature=signature,
            cfg=cfg,
        )
    raise ValueError(f"Unknown send action: {name}")


def to_attachments(dicts: list[dict] | None) -> list[Attachment] | None:
    if not dicts:
        return None
    return [
        Attachment(
            filename=att["filename"],
            content_type=att.get("content_type", "application/octet-stream"),
            data=base64.b64decode(att["data_base64"]),
        )
        for att in dicts
    ]


# -----------------------------------------------------------------------------
# Internal endpoint
# -----------------------------------------------------------------------------


def _file_copy(connection, raw: bytes) -> dict[str, Any]:
    """Sent copy. The mail is already out, so a failure here is only a warning."""
    try:
        return {"sent_folder": draft_ops.append_to_sent(connection, raw)}
    except Exception as e:
        logger.warning("Sent copy failed: %s", e)
        return {"warning": f"Gesendet, aber Kopie im Gesendet-Ordner fehlgeschlagen: {e}"}


def _run(payload: dict, attachments: list[dict] | None, *, probe: bool) -> dict[str, Any]:
    """Blocking part. ``probe`` stops after the recipient check, before any download."""
    from .client import IMAPClient
    from .config import IMAPConfig
    from .smtp import SMTPClient, SMTPConfig

    name = payload["action"]
    arguments = payload.get("arguments") or {}
    approved = {str(a).strip().lower() for a in payload.get("approved") or []}
    cfg = compose.get_compose_config()
    # Own connections: the shared ones are also used by the background sync.
    imap = IMAPClient(IMAPConfig.from_env())
    smtp = SMTPClient(SMTPConfig.from_env())
    sender = imap.config.user
    try:
        connection = imap._ensure_connected()
        draft: Message | None = None
        if name == "send_draft":
            uid = int(arguments["uid"])
            folder, draft = draft_ops.load_draft(connection, uid, None)
            recipients = envelope(
                draft.get_all("To", []), draft.get_all("Cc", []), draft.get_all("Bcc", [])
            )
            subject = compose.decode_mime_header(draft.get("Subject"))
        else:
            composed = compose_outgoing(name, arguments, lambda: connection, sender=sender, cfg=cfg)
            recipients = envelope(composed.to, composed.cc, composed.bcc)
            subject = composed.subject
        if not recipients:
            raise ValueError("Keine Empfänger – nichts gesendet.")

        base = {"account": sender, "recipients": recipients, "subject": subject}
        as_draft = bool(payload.get("draft"))
        if not as_draft and not set(recipients) <= approved:
            known = known_recipients(connection, sender, recipients)
            return {
                **base,
                "status": "not_approved",
                "recipients": [{"address": a, "known": a in known} for a in recipients],
            }
        if probe:
            return {**base, "status": "ready"}

        if draft is not None:
            if as_draft:
                return {**base, "status": "draft", "folder": folder, "uid": uid}
            del draft["Date"]
            draft["Date"] = formatdate(localtime=True)
            _send_message(smtp, draft, from_addr=sender, to_addrs=recipients)
            result = {**base, "status": "sent", "message_id": draft.get("Message-ID")}
            result |= _file_copy(connection, draft.as_bytes())
            if "warning" not in result:
                draft_ops.delete_draft(connection=connection, uid=uid, folder=folder)
            return result

        composed.attachments = (composed.attachments or []) + (attachments or []) or None
        if as_draft:
            saved = draft_ops._save_composed(
                connection,
                sender,
                composed,
                sender_name=cfg.from_name or None,
                drafts_folder=None,
                flags=None,
            )
            return {**base, "status": "draft", "folder": saved["folder"], "uid": saved["uid"]}
        sent, message = send_prepared(
            smtp,
            sender=sender,
            sender_name=cfg.from_name or None,
            to=composed.to,
            cc=composed.cc,
            bcc=composed.bcc,
            subject=composed.subject,
            body_text=composed.body_text,
            body_html=composed.body_html,
            attachments=to_attachments(composed.attachments),
            headers=composed.headers,
        )
        if not sent.success or message is None:
            raise RuntimeError(sent.error or "Versand fehlgeschlagen")
        result = {**base, "status": "sent", "message_id": sent.message_id}
        return result | _file_copy(connection, message.as_bytes())
    finally:
        imap.disconnect()
        smtp.disconnect()


async def handle_outbound(payload: dict) -> dict[str, Any]:
    """``{"action", "arguments", "approved": [...], "draft": bool}`` → result dict."""
    import anyio

    from .transfer import resolve_attach_from

    if payload.get("action") not in SEND_TOOLS:
        raise ValueError(f"action must be one of {', '.join(sorted(SEND_TOOLS))}")
    arguments = payload.get("arguments") or {}
    attachments: list[dict] = list(arguments.get("attachments") or [])
    if arguments.get("attach_from"):
        # Check recipients first, so nothing is fetched for a mail that will not go out.
        probe = await anyio.to_thread.run_sync(lambda: _run(payload, None, probe=True))
        if probe["status"] != "ready":
            return probe
        attachments += await resolve_attach_from(arguments["attach_from"])
    return await anyio.to_thread.run_sync(lambda: _run(payload, attachments, probe=False))


async def handle_known(payload: dict) -> dict[str, Any]:
    """``{"addresses": [...]}`` → ``{"known": [...]}``."""
    import anyio

    from .client import IMAPClient
    from .config import IMAPConfig

    addresses = [str(a) for a in payload.get("addresses") or []][:100]

    def run() -> list[str]:
        imap = IMAPClient(IMAPConfig.from_env())
        try:
            return sorted(known_recipients(imap._ensure_connected(), imap.config.user, addresses))
        finally:
            imap.disconnect()

    return {"known": await anyio.to_thread.run_sync(run)}


async def handle_files(payload: dict) -> dict[str, Any]:
    """``{"attach_from": [...]}`` → ``{"files": [...]}``, for messages on other channels.

    Same sources and limits (``ATTACH_*``) as for mail attachments.
    """
    from .transfer import resolve_attach_from

    return {"files": await resolve_attach_from(payload.get("attach_from"))}


def internal_routes() -> list:
    """Starlette routes, empty unless ``MAIL_INTERNAL_TOKEN`` is set."""
    import hmac

    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    token = os.getenv("MAIL_INTERNAL_TOKEN", "").strip()
    if not token:
        return []
    if len(token) < 32:
        raise RuntimeError("MAIL_INTERNAL_TOKEN must have at least 32 characters")
    expected = f"Bearer {token}".encode()

    def endpoint(handler):
        async def handle(request: Request) -> Response:
            given = request.headers.get("authorization", "").encode()
            if not hmac.compare_digest(given, expected):
                return Response("Unauthorized", status_code=401)
            try:
                return JSONResponse(await handler(await request.json()))
            except Exception as e:
                logger.warning("%s failed: %s", request.url.path, type(e).__name__)
                return JSONResponse({"status": "error", "error": str(e)}, status_code=422)

        return handle

    return [
        Route("/internal/outbound", endpoint(handle_outbound), methods=["POST"]),
        Route("/internal/known", endpoint(handle_known), methods=["POST"]),
        Route("/internal/files", endpoint(handle_files), methods=["POST"]),
    ]
