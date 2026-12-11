"""MCP Tools definitions and handlers for IMAP operations."""

import asyncio
import base64
import json
import os
import sqlite3

from mcp.types import TextContent, Tool

from ..client import get_imap_client
from ..config import TransferConfig
from ..db import get_email_store
from ..extract import (
    ExtractionError,
    extract_text,
    find_snippets,
    page_ranges,
    parse_page_spec,
)
from ..smtp import Attachment, get_smtp_client
from ..smtp.operations import send_prepared
from ..smtp.operations.send import _send_message
from ..text import html_to_text, page_text

_DB_ENABLED = os.getenv("EMAIL_DB_ENABLED", "false").lower() == "true"
_transfer_cfg = TransferConfig.from_env()
_ATTACHMENT_MAX_BYTES = _transfer_cfg.attachment_max_size_kb * 1024

# Appended to every tool that only reads mail: reading never sets \Seen.
# The read status changes only via mark_read / mark_unread.
_READ_ONLY_NOTE = " Does not change the read status (\\Seen); use mark_read for that."

# Largest attachment get_attachment_text will parse (bytes stay on the server).
_ATTACHMENT_TEXT_MAX_BYTES = int(os.getenv("ATTACHMENT_TEXT_MAX_MB", "40")) * 1024 * 1024

# Characters of body_text shown per hit in list/search results. Use
# db_get_email to read the complete text.
_LIST_BODY_PREVIEW = 500

# Shared schema fragment for the ``attach_from`` parameter exposed by
# send_email / save_draft / update_draft / save_reply_draft / save_forward_draft.
# It lets callers reference documents stored in external systems (currently
# Paperless-ngx; HERO is stubbed for future support). The server fetches the
# binary directly from the source and attaches it as a normal MIME part – no
# bytes ever traverse Claude's context window, and the recipient does not
# need access to the source system.
_ATTACH_FROM_SCHEMA: dict = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "source": {
                "type": "string",
                "enum": ["paperless", "nextcloud", "url"],
                "description": (
                    "'paperless' (needs id), 'nextcloud' (needs path, relative to "
                    "the Nextcloud user's root, e.g. 'Projekte/1105 - Kunde/FUE.pdf') "
                    "or 'url' (needs a public https url)."
                ),
            },
            "id": {
                "type": "integer",
                "description": "paperless: document primary key.",
            },
            "path": {
                "type": "string",
                "description": "nextcloud: file path relative to the user's root.",
            },
            "url": {
                "type": "string",
                "description": (
                    "url: https link the server downloads (e.g. a share link or a "
                    "File-Relay download_url from get_attachment of another mailbox)."
                ),
            },
            "filename": {
                "type": "string",
                "description": (
                    "Optional filename override. Defaults to the source's filename "
                    "(Paperless original_file_name, Nextcloud basename, URL path)."
                ),
            },
            "as_original": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Paperless only: fetch the originally uploaded file "
                    "instead of Paperless's post-OCR archive PDF (default)."
                ),
            },
        },
        "required": ["source"],
    },
    "description": (
        "Files to attach from Paperless-ngx, Nextcloud or an https URL. The "
        "server downloads each one directly and attaches it as a normal MIME "
        "attachment – no binary data passes through the LLM context. Total "
        "size is limited (ATTACH_FROM_MAX_MB, default 20 MB)."
    ),
}

_SIGNATURE_PROP: dict = {
    "type": "boolean",
    "default": True,
    "description": (
        "Append the configured signature (server-side; do NOT write your own "
        "signature into the body). Skipped automatically if the body already "
        "contains it. Set false for no signature."
    ),
}

_ATTACHMENTS_PROP: dict = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "filename": {"type": "string"},
            "content_type": {"type": "string"},
            "data_base64": {"type": "string"},
        },
    },
    "description": "Attachments (base64 encoded). Prefer attach_from for files over a few KB.",
}

_BODY_HINT = (
    " Body layout follows Spark: body → signature → quoted original, in both "
    "the text and the HTML part. body_html may be plain <div> lines; the "
    "server wraps it into a full HTML document. If only body_text is given, "
    "an HTML part is generated when a signature or quote needs it."
)


def _db_search(store, criteria: str, folder: str, limit: int) -> list[dict] | None:
    """Translate simple IMAP criteria string to a DB query.

    Returns a list of result dicts, or None if the criteria can't be
    served from the DB (caller should fall back to live IMAP).
    """
    import re as _re

    c = criteria.strip().upper()

    # --- flag / status criteria ---
    if c == "ALL":
        return store.list_emails(folder=folder, limit=limit)
    if c == "UNSEEN":
        return store.list_emails(folder=folder, limit=limit, unread_only=True)
    if c == "SEEN":
        rows = store.list_emails(folder=folder, limit=limit)
        return [r for r in rows if r.get("is_read")]
    if c == "FLAGGED":
        rows = store.list_emails(folder=folder, limit=limit)
        return [r for r in rows if r.get("is_flagged")]
    if c == "UNFLAGGED":
        rows = store.list_emails(folder=folder, limit=limit)
        return [r for r in rows if not r.get("is_flagged")]

    # --- field searches: exactly ONE "FROM x" / "TO x" / "SUBJECT x" ---
    # Anything combined with it (SINCE, BEFORE, a second key …) is left to
    # IMAP: the old greedy pattern swallowed "x SINCE 01-Sep-2026" as the
    # search value and returned 0 hits (or "no such column: Sep").
    m = _re.match(
        r'^(FROM|TO|SUBJECT)\s+(?:"([^"]*)"|([^\s"]+))$', criteria.strip(), _re.IGNORECASE
    )
    if m:
        field_map = {"FROM": "from_addr", "TO": "to_addr", "SUBJECT": "subject"}
        fts_field = field_map[m.group(1).upper()]
        value = m.group(2) if m.group(2) is not None else m.group(3)
        if not value.strip():
            return None
        # Use FTS5 field filter for precision
        fts_query = f'{fts_field}:"{value}"'
        try:
            results = store.search_fts(
                fts_query, folder=folder if folder != "INBOX" else None, limit=limit
            )
        except sqlite3.Error:
            return None  # let IMAP answer instead of failing
        if folder == "INBOX":
            results = [r for r in results if r.get("folder") == "INBOX"]
        return results

    # Criteria we don't support (DATE ranges, UID ranges, complex AND/OR, etc.)
    # → return None so caller falls back to IMAP
    return None


def _preview_body(row: dict) -> dict:
    """Shorten body_text of a result row in place and flag the cut."""
    row.pop("body_html", None)
    if "body_text" not in row:
        return row  # list rows carry body_length from SQL, no text
    body = row.get("body_text") or ""
    row["body_length"] = len(body)
    row["body_truncated"] = len(body) > _LIST_BODY_PREVIEW
    if row["body_truncated"]:
        row["body_text"] = body[:_LIST_BODY_PREVIEW] + "…"
    return row


def _db_get_email(
    store, client, folder: str, uid: int, offset: int = 0, max_chars: int = 20000
) -> dict:
    """Full (paged) text of one mail: cache first, IMAP (read-only, PEEK) fallback."""
    row = store.get_email_by_uid(folder, uid)
    if row is not None:
        body_text = row.get("body_text") or ""
        from_html = False
        if not body_text.strip() and row.get("body_html"):
            body_text = html_to_text(row["body_html"])
            from_html = True
        attachments = [
            {k: a.get(k) for k in ("filename", "content_type", "size")}
            for a in store.get_attachments_meta(row["id"])
        ]
        flags = []
        if row.get("is_read"):
            flags.append("\\Seen")
        if row.get("is_flagged"):
            flags.append("\\Flagged")
        result = {
            "uid": uid,
            "folder": folder,
            "source": "cache",
            "subject": row.get("subject"),
            "from": row.get("from_addr"),
            "to": row.get("to_addr"),
            "cc": row.get("cc_addr"),
            "date": row.get("date_str"),
            "message_id": row.get("message_id"),
            "flags": flags,
            "flags_as_of": row.get("synced_at"),
        }
    else:
        full = client.get_email(folder=folder, uid=str(uid), include_body=True)
        body_text = full.get("body_text") or ""
        from_html = bool(full.get("body_text_from_html"))
        attachments = [
            {"filename": a.get("filename"), "content_type": a.get("content_type")}
            for a in full.get("attachments", [])
        ]
        result = {
            "uid": uid,
            "folder": folder,
            "source": "imap",
            "note": "Not in the local cache yet – loaded live from IMAP (read-only).",
            "subject": full.get("subject"),
            "from": full.get("from"),
            "to": full.get("to"),
            "cc": full.get("cc"),
            "date": str(full.get("date", "")),
            "flags": full.get("flags", []),
        }
    result.update(page_text(body_text, offset=offset, max_chars=max_chars))
    result["body_text_from_html"] = from_html
    result["attachments"] = attachments
    return result


def _pick(names: list[str], filename: str | None) -> str | None:
    if filename:
        return filename if filename in names else None
    return names[0] if names else None


async def _attachment_link(client, folder: str, uid, filename: str, max_downloads) -> dict:
    """Store one attachment in the File-Relay; return the link fields for get_attachment.

    Without RELAY_INTERN_TOKEN this returns only a hint (no error), so
    get_attachment keeps working as a metadata tool.
    """
    from ..transfer import RelayNotConfigured, _get_cfg, relay_ablegen

    if not _get_cfg().relay_enabled:
        return {
            "link_hint": (
                "No download link: File-Relay not configured (RELAY_INTERN_TOKEN). "
                "Use transfer_to_paperless / transfer_to_hero or include_data for small files."
            )
        }
    raw = None
    content_type = None
    if _DB_ENABLED:
        store = get_email_store()
        if store and uid:
            try:
                hit = store.get_attachment_bytes_by_uid(folder, int(uid), filename)
                if hit:
                    raw, filename, content_type = hit
            except Exception:
                raw = None
    if raw is None:
        raw, filename, content_type = client.get_attachment_bytes(
            folder=folder, uid=uid, filename=filename
        )
    try:
        relay = await relay_ablegen(raw, filename, content_type, max_downloads=max_downloads)
    except RelayNotConfigured as exc:
        return {"link_hint": str(exc)}
    except RuntimeError as exc:
        # Relay refused (size, type, full) – metadata is still useful.
        return {"download_url": None, "link_error": str(exc)}
    n = relay.get("max_downloads", max_downloads)
    return {
        "download_url": relay["download_url"],
        "expires_in_seconds": relay.get("expires_in_seconds"),
        "max_downloads": n,
        "sha256": relay.get("sha256"),
        "link_hint": (
            f"Pass download_url on instead of the file (valid for {n} download(s), "
            f"expires in {relay.get('expires_in_seconds')} s): Paperless "
            "post_document(url=…), Nextcloud upload_from_url(url=…), HERO "
            "hero_upload_document(source_url=…), or attach_from "
            "[{source:'url', url:…}] in another mailbox. Do not open it yourself – "
            "every fetch uses up a download."
        ),
    }


async def _attachment_text(
    store,
    client,
    folder: str,
    uid: int,
    filename: str | None = None,
    offset: int = 0,
    max_chars: int = 15000,
    pages: str | None = None,
    query: str | None = None,
) -> dict:
    """Extract (or load cached) attachment text and return the requested slice."""
    names: list[str] = []
    meta = store.get_attachments_meta_by_uid(folder, uid) if store else None
    if meta:
        names = [m["filename"] for m in meta if m.get("filename")]
    chosen = _pick(names, filename)

    cached = store.get_attachment_text(folder, uid, chosen) if store and chosen else None
    source = "text-cache"
    content_type = None
    size = None

    if cached is None:
        data = None
        if store and chosen:
            hit = store.get_attachment_bytes_by_uid(folder, uid, chosen)
            if hit:
                data, chosen, content_type = hit
                source = "cache"
        if data is None:
            parts = client.get_attachment_parts(folder=folder, uid=str(uid))
            names = [p["filename"] for p in parts]
            chosen = _pick(names, filename)
            if chosen is None:
                wanted = f"'{filename}'" if filename else "any attachment"
                return {
                    "uid": uid,
                    "folder": folder,
                    "error": f"No attachment {wanted} in this email.",
                    "attachments": names,
                }
            part = next(p for p in parts if p["filename"] == chosen)
            data, content_type = part["data"], part["content_type"]
            source = "imap"
        size = len(data)
        if size > _ATTACHMENT_TEXT_MAX_BYTES:
            return {
                "uid": uid,
                "folder": folder,
                "filename": chosen,
                "size": size,
                "error": (
                    f"Attachment is larger than {_ATTACHMENT_TEXT_MAX_BYTES // (1024 * 1024)} MB "
                    "(ATTACHMENT_TEXT_MAX_MB). Use transfer_to_paperless instead."
                ),
                "attachments": names,
            }
        try:
            ex = await asyncio.to_thread(extract_text, data, chosen, content_type)
        except ExtractionError as exc:
            return {
                "uid": uid,
                "folder": folder,
                "filename": chosen,
                "content_type": content_type,
                "size": size,
                "error": str(exc),
                "attachments": names,
            }
        cached = {
            "size": size,
            "kind": ex.kind,
            "page_label": ex.page_label,
            "pages_json": json.dumps(ex.pages),
            "needs_ocr": ex.needs_ocr,
            "warnings_json": json.dumps(ex.warnings),
            "text": ex.text,
        }
        if store:
            try:
                store.put_attachment_text(folder, uid, chosen, **cached)
            except sqlite3.Error:
                pass  # cache is an optimisation only

    text = cached["text"] or ""
    page_list = [tuple(p) for p in json.loads(cached.get("pages_json") or "[]")]
    result: dict = {
        "uid": uid,
        "folder": folder,
        "filename": chosen,
        "source": source,
        "kind": cached.get("kind"),
        "size": cached.get("size") if size is None else size,
        "page_count": len(page_list) or None,
        "page_label": cached.get("page_label") if page_list else None,
        "text_length": len(text),
        "needs_ocr": bool(cached.get("needs_ocr")),
        "warnings": json.loads(cached.get("warnings_json") or "[]"),
    }
    if content_type:
        result["content_type"] = content_type
    if len(names) > 1:
        result["attachments"] = names

    if query:
        total, hits = find_snippets(text, query, page_list)
        result["query"] = query
        result["total_hits"] = total
        result["hits"] = hits
        if total > len(hits):
            result["note"] = "More hits than shown – narrow the query or read by pages."
        return result

    start, end = 0, len(text)
    if pages:
        wanted = parse_page_spec(pages, len(page_list))
        if not page_list:
            result["warnings"].append("This file type has no pages; 'pages' was ignored.")
        elif not wanted:
            result["error"] = f"No such page. {result['page_label']} 1–{len(page_list)} exist."
            return result
        else:
            ranges = page_ranges(page_list, len(text))
            start, end = ranges[wanted[0]][0], ranges[wanted[-1]][1]
            result["pages"] = f"{wanted[0]}-{wanted[-1]}" if len(wanted) > 1 else str(wanted[0])
    offset = max(int(offset or 0), start)
    max_chars = max(1, int(max_chars or 15000))
    stop = min(end, offset + max_chars)
    result["offset"] = offset
    result["text"] = text[offset:stop]
    result["truncated"] = stop < end
    result["next_offset"] = stop if stop < end else None
    return result


def get_transfer_tools() -> list[Tool]:
    """Get transfer tool definitions (only when external services are configured)."""
    tools = []
    if _transfer_cfg.paperless_enabled:
        tools.append(
            Tool(
                name="transfer_to_paperless",
                description=(
                    "Fetch an email attachment directly from IMAP and upload it to "
                    "Paperless-ngx – no binary data passes through Claude's context. "
                    "Returns the Paperless task ID."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "folder": {
                            "type": "string",
                            "description": "Folder containing the email (default: INBOX)",
                            "default": "INBOX",
                        },
                        "uid": {
                            "type": "string",
                            "description": "Unique ID (UID) of the email",
                        },
                        "filename": {
                            "type": "string",
                            "description": "Attachment filename. Omit to use the first attachment.",
                        },
                        "title": {
                            "type": "string",
                            "description": "Document title in Paperless (default: filename)",
                        },
                        "correspondent_id": {
                            "type": "integer",
                            "description": "Paperless correspondent ID (optional)",
                        },
                        "document_type_id": {
                            "type": "integer",
                            "description": "Paperless document type ID (optional)",
                        },
                        "tag_ids": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "description": "List of Paperless tag IDs (optional)",
                        },
                    },
                    "required": ["uid"],
                },
            )
        )
    if _transfer_cfg.hero_enabled:
        tools.append(
            Tool(
                name="transfer_to_hero",
                description=(
                    "Fetch an email attachment from IMAP and upload it to a HERO "
                    "project_match's document storage – binary data is streamed "
                    "server-to-server, never through Claude's context. "
                    "Internally runs HERO's two-step upload: "
                    "(1) POST to /api/external/v1/file-uploads → uuid, "
                    "(2) GraphQL upload_document mutation with file_upload_uuid + "
                    "target=project_match. "
                    "Use this for attachments of any size; the 50 KB limit on "
                    "get_attachment(include_data=true) does NOT apply here."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "folder": {
                            "type": "string",
                            "description": "Folder containing the email (default: INBOX)",
                            "default": "INBOX",
                        },
                        "uid": {
                            "type": "string",
                            "description": "Unique ID (UID) of the email",
                        },
                        "filename": {
                            "type": "string",
                            "description": "Attachment filename. Omit to use the first attachment.",
                        },
                        "project_id": {
                            "type": "string",
                            "description": (
                                "HERO project_match.id (numeric, e.g. '10295003'). "
                                "Use the hero-mcp tool hero_get_projects to look it up."
                            ),
                        },
                    },
                    "required": ["uid", "project_id"],
                },
            )
        )
    return tools


def get_imap_tools() -> list[Tool]:
    """Get all IMAP-related tool definitions."""
    return [
        Tool(
            name="list_folders",
            description="List all email folders",
            input_schema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="create_folder",
            description="Create a new email folder",
            input_schema={
                "type": "object",
                "properties": {
                    "folder_name": {
                        "type": "string",
                        "description": "Name of the folder to create",
                    },
                },
                "required": ["folder_name"],
            },
        ),
        Tool(
            name="delete_folder",
            description="Delete an email folder",
            input_schema={
                "type": "object",
                "properties": {
                    "folder_name": {
                        "type": "string",
                        "description": "Name of the folder to delete",
                    },
                },
                "required": ["folder_name"],
            },
        ),
        Tool(
            name="rename_folder",
            description="Rename an email folder",
            input_schema={
                "type": "object",
                "properties": {
                    "old_name": {
                        "type": "string",
                        "description": "Current folder name",
                    },
                    "new_name": {
                        "type": "string",
                        "description": "New folder name",
                    },
                },
                "required": ["old_name", "new_name"],
            },
        ),
        Tool(
            name="search_emails",
            description="Search emails with criteria." + _READ_ONLY_NOTE,
            input_schema={
                "type": "object",
                "properties": {
                    "folder": {
                        "type": "string",
                        "description": "Folder to search in (default: INBOX)",
                        "default": "INBOX",
                    },
                    "criteria": {
                        "type": "string",
                        "description": "IMAP search criteria (e.g., 'ALL', 'UNSEEN', 'FROM sender@example.com', 'SUBJECT urgent')",
                        "default": "ALL",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of results (default: 10)",
                        "default": 10,
                    },
                },
            },
        ),
        Tool(
            name="get_email",
            description=(
                "Get detailed email information from the live IMAP server. For long "
                "mails prefer db_get_email (paged)." + _READ_ONLY_NOTE
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "folder": {
                        "type": "string",
                        "description": "Folder containing the email (default: INBOX)",
                        "default": "INBOX",
                    },
                    "message_id": {
                        "type": "string",
                        "description": "Message ID (sequence number)",
                    },
                    "uid": {
                        "type": "string",
                        "description": "Unique ID of the message",
                    },
                    "include_body": {
                        "type": "boolean",
                        "description": "Include email body (default: true)",
                        "default": True,
                    },
                },
            },
        ),
        Tool(
            name="mark_read",
            description="Mark email as read (seen)",
            input_schema={
                "type": "object",
                "properties": {
                    "folder": {
                        "type": "string",
                        "description": "Folder containing the email (default: INBOX)",
                        "default": "INBOX",
                    },
                    "message_id": {
                        "type": "string",
                        "description": "Message ID (sequence number)",
                    },
                    "uid": {
                        "type": "string",
                        "description": "Unique ID of the message",
                    },
                },
            },
        ),
        Tool(
            name="mark_unread",
            description="Mark email as unread (remove seen flag)",
            input_schema={
                "type": "object",
                "properties": {
                    "folder": {
                        "type": "string",
                        "description": "Folder containing the email (default: INBOX)",
                        "default": "INBOX",
                    },
                    "message_id": {
                        "type": "string",
                        "description": "Message ID (sequence number)",
                    },
                    "uid": {
                        "type": "string",
                        "description": "Unique ID of the message",
                    },
                },
            },
        ),
        Tool(
            name="mark_flagged",
            description="Mark email as flagged (starred)",
            input_schema={
                "type": "object",
                "properties": {
                    "folder": {
                        "type": "string",
                        "description": "Folder containing the email (default: INBOX)",
                        "default": "INBOX",
                    },
                    "message_id": {
                        "type": "string",
                        "description": "Message ID (sequence number)",
                    },
                    "uid": {
                        "type": "string",
                        "description": "Unique ID of the message",
                    },
                },
            },
        ),
        Tool(
            name="unmark_flagged",
            description="Unmark email as flagged (remove starred)",
            input_schema={
                "type": "object",
                "properties": {
                    "folder": {
                        "type": "string",
                        "description": "Folder containing the email (default: INBOX)",
                        "default": "INBOX",
                    },
                    "message_id": {
                        "type": "string",
                        "description": "Message ID (sequence number)",
                    },
                    "uid": {
                        "type": "string",
                        "description": "Unique ID of the message",
                    },
                },
            },
        ),
        Tool(
            name="move_email",
            description="Move email to another folder",
            input_schema={
                "type": "object",
                "properties": {
                    "source_folder": {
                        "type": "string",
                        "description": "Source folder name",
                    },
                    "target_folder": {
                        "type": "string",
                        "description": "Target folder name",
                    },
                    "message_id": {
                        "type": "string",
                        "description": "Message ID (sequence number)",
                    },
                    "uid": {
                        "type": "string",
                        "description": "Unique ID of the message",
                    },
                },
                "required": ["source_folder", "target_folder"],
            },
        ),
        Tool(
            name="copy_email",
            description="Copy email to another folder",
            input_schema={
                "type": "object",
                "properties": {
                    "source_folder": {
                        "type": "string",
                        "description": "Source folder name",
                    },
                    "target_folder": {
                        "type": "string",
                        "description": "Target folder name",
                    },
                    "message_id": {
                        "type": "string",
                        "description": "Message ID (sequence number)",
                    },
                    "uid": {
                        "type": "string",
                        "description": "Unique ID of the message",
                    },
                },
                "required": ["source_folder", "target_folder"],
            },
        ),
        Tool(
            name="delete_email",
            description="Delete email (mark as deleted and expunge)",
            input_schema={
                "type": "object",
                "properties": {
                    "folder": {
                        "type": "string",
                        "description": "Folder containing the email (default: INBOX)",
                        "default": "INBOX",
                    },
                    "message_id": {
                        "type": "string",
                        "description": "Message ID (sequence number)",
                    },
                    "uid": {
                        "type": "string",
                        "description": "Unique ID of the message",
                    },
                },
            },
        ),
        Tool(
            name="get_current_date",
            description="Get current date and time",
            input_schema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="get_attachment",
            description=(
                "Fetch attachment metadata (filename, content_type, size) and, by "
                "default (as_link=true), a short-lived download link: the server "
                "stores the file in the central File-Relay and returns download_url, "
                "expires_in_seconds and sha256 – no binary data in the context. Pass "
                "the link on instead of the file: Paperless post_document(url=…), "
                "Nextcloud upload_from_url(url=…), HERO hero_upload_document"
                "(source_url=…) or attach_from [{source:'url', url:…}] of another "
                "mailbox. Each link is valid for max_downloads fetches (default 1). "
                "If the relay is not configured, only metadata and a hint are "
                "returned. Set include_data=true only for small files "
                f"(≤ {_transfer_cfg.attachment_max_size_kb} KB). "
                "transfer_to_paperless / transfer_to_hero upload directly. To READ "
                "a document's content use get_attachment_text instead." + _READ_ONLY_NOTE
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "folder": {
                        "type": "string",
                        "description": "Folder containing the email (default: INBOX)",
                        "default": "INBOX",
                    },
                    "uid": {
                        "type": "string",
                        "description": "Unique ID (UID) of the email",
                    },
                    "filename": {
                        "type": "string",
                        "description": (
                            "Exact filename of the attachment. "
                            "If omitted, the first attachment is returned."
                        ),
                    },
                    "include_data": {
                        "type": "boolean",
                        "description": (
                            f"Return base64-encoded content (only for files ≤ "
                            f"{_transfer_cfg.attachment_max_size_kb} KB). "
                            "Default: false."
                        ),
                        "default": False,
                    },
                    "as_link": {
                        "type": "boolean",
                        "description": (
                            "Store the attachment in the File-Relay and return a "
                            "short-lived download_url. Default: true."
                        ),
                        "default": True,
                    },
                    "max_downloads": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 3,
                        "description": "How often the link may be fetched (1–3, default 1).",
                        "default": 1,
                    },
                },
                "required": ["uid"],
            },
        ),
        Tool(
            name="get_attachment_text",
            description=(
                "Read the TEXT of a mail attachment without loading the file into the "
                "context: the server extracts the text (PDF, Word .docx, Excel .xlsx, "
                "PowerPoint .pptx, OpenDocument .odt/.ods/.odp, .txt/.csv/.html, "
                "forwarded .eml) and returns one slice. Use it for large PDFs instead of "
                "get_attachment(include_data=true). Three ways to read: (1) page by "
                "page with offset/max_chars – when truncated=true call again with "
                "offset=next_offset; (2) pages='3' or '2-5' for certain PDF pages, "
                "slides or sheets; (3) query='Rechnungsbetrag Frist' returns only the "
                "matching passages with their page. page_count and text_length tell "
                "how big the document is. Scanned PDFs without text layer return "
                "needs_ocr=true – then use transfer_to_paperless (OCR). Extracted "
                "text is cached, so further pages are fast." + _READ_ONLY_NOTE
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "uid": {
                        "type": "string",
                        "description": "UID of the email",
                    },
                    "folder": {
                        "type": "string",
                        "description": "Folder containing the email (default: INBOX)",
                        "default": "INBOX",
                    },
                    "filename": {
                        "type": "string",
                        "description": (
                            "Exact attachment filename. If omitted, the first attachment "
                            "is used; the response lists all attachments."
                        ),
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Character offset to start from (default: 0)",
                        "default": 0,
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "Maximum characters of text to return (default: 15000)",
                        "default": 15000,
                    },
                    "pages": {
                        "type": "string",
                        "description": (
                            "Only these pages/slides/sheets, e.g. '3', '2-5', '1,4-6'. "
                            "Combine with offset/max_chars for long pages."
                        ),
                    },
                    "query": {
                        "type": "string",
                        "description": (
                            "Search words (case-insensitive, any word matches). Returns "
                            "up to 20 passages of ±300 characters with page and offset "
                            "instead of the running text."
                        ),
                    },
                },
                "required": ["uid"],
            },
        ),
    ]


def get_smtp_tools() -> list[Tool]:
    """Get all SMTP-related tool definitions."""
    return [
        Tool(
            name="send_email",
            description=(
                "Send an email with optional HTML body and attachments. "
                "Use `attach_from` to attach files from Paperless-ngx, Nextcloud "
                "or an https URL – the server fetches the binary directly so no "
                "bytes pass through the LLM context." + _BODY_HINT
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "to": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of recipient email addresses",
                    },
                    "subject": {
                        "type": "string",
                        "description": "Email subject",
                    },
                    "body_text": {
                        "type": "string",
                        "description": "Plain text body",
                    },
                    "body_html": {
                        "type": "string",
                        "description": "HTML body",
                    },
                    "cc": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "CC recipients",
                    },
                    "bcc": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "BCC recipients",
                    },
                    "attachments": _ATTACHMENTS_PROP,
                    "attach_from": _ATTACH_FROM_SCHEMA,
                    "signature": _SIGNATURE_PROP,
                },
                "required": ["to", "subject"],
            },
        ),
        Tool(
            name="send_reply",
            description=(
                "Reply to an email and SEND it immediately. Threaded via "
                "In-Reply-To/References; recipients and 'Re:' subject are taken "
                "from the original unless overridden. Identify the original by "
                "original_uid (preferred) or reply_to_message_id." + _BODY_HINT
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "original_uid": {
                        "type": "integer",
                        "description": "UID of the email being replied to",
                    },
                    "original_folder": {
                        "type": "string",
                        "description": "Folder containing the original (default: INBOX)",
                        "default": "INBOX",
                    },
                    "reply_to_message_id": {
                        "type": "string",
                        "description": "Alternative to original_uid: Message-ID of the original",
                    },
                    "body_text": {"type": "string", "description": "Reply body text"},
                    "body_html": {"type": "string", "description": "Reply body HTML"},
                    "to": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Override recipients (default: Reply-To/From of original)",
                    },
                    "cc": {"type": "array", "items": {"type": "string"}},
                    "reply_all": {
                        "type": "boolean",
                        "default": False,
                        "description": "If true, includes original To+Cc as Cc (minus self)",
                    },
                    "quote_original": {
                        "type": "boolean",
                        "description": "Quote original message (default: true)",
                        "default": True,
                    },
                    "signature": _SIGNATURE_PROP,
                    "attachments": _ATTACHMENTS_PROP,
                    "attach_from": _ATTACH_FROM_SCHEMA,
                },
                "required": [],
            },
        ),
        Tool(
            name="send_forward",
            description=(
                "Forward an email and SEND it immediately. Original headers and "
                "body are quoted, original attachments carried over by default. "
                "Identify the original by original_uid (preferred) or "
                "original_message_id." + _BODY_HINT
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "to": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Forward recipient addresses",
                    },
                    "original_uid": {"type": "integer"},
                    "original_folder": {
                        "type": "string",
                        "description": "Folder of original email (default: INBOX)",
                        "default": "INBOX",
                    },
                    "original_message_id": {
                        "type": "string",
                        "description": "Alternative to original_uid: Message-ID of the original",
                    },
                    "cc": {"type": "array", "items": {"type": "string"}},
                    "bcc": {"type": "array", "items": {"type": "string"}},
                    "body_text": {
                        "type": "string",
                        "description": "Additional comment for forward",
                    },
                    "body_html": {
                        "type": "string",
                        "description": "Additional HTML comment for forward",
                    },
                    "forward_attachments": {
                        "type": "boolean",
                        "default": True,
                        "description": "Carry over the original attachments (default true)",
                    },
                    "signature": _SIGNATURE_PROP,
                    "attachments": _ATTACHMENTS_PROP,
                    "attach_from": _ATTACH_FROM_SCHEMA,
                },
                "required": ["to"],
            },
        ),
        Tool(
            name="send_draft",
            description=(
                "Send an existing draft by UID exactly as stored (after review), "
                "file a copy in the Sent folder and delete the draft."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "uid": {"type": "integer", "description": "UID of the draft"},
                    "drafts_folder": {
                        "type": "string",
                        "description": "Folder containing the draft (default: auto-detected)",
                    },
                },
                "required": ["uid"],
            },
        ),
        # ------------------------------------------------------------------
        # Draft management (IMAP APPEND, no SMTP).
        # Mirror of send_email / send_reply / send_forward but writing to
        # the IMAP Drafts folder so the user can review / edit / send the
        # message manually before it leaves the inbox.
        # ------------------------------------------------------------------
        Tool(
            name="save_draft",
            description=(
                "Save an email as a DRAFT in the IMAP Drafts folder (no send). "
                "Mirror of send_email – returns the new draft's UID + folder. "
                "Drafts folder is auto-detected via SPECIAL-USE; override with "
                "drafts_folder if your server doesn't advertise it." + _BODY_HINT
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "to": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of recipient email addresses",
                    },
                    "subject": {"type": "string", "description": "Email subject"},
                    "body_text": {"type": "string", "description": "Plain text body"},
                    "body_html": {"type": "string", "description": "HTML body"},
                    "cc": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "CC recipients",
                    },
                    "bcc": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "BCC recipients",
                    },
                    "attachments": _ATTACHMENTS_PROP,
                    "attach_from": _ATTACH_FROM_SCHEMA,
                    "signature": _SIGNATURE_PROP,
                    "drafts_folder": {
                        "type": "string",
                        "description": (
                            "Optional override for the drafts folder name. "
                            "Default: auto-detect via IMAP SPECIAL-USE \\Drafts; "
                            "fallback INBOX.Drafts."
                        ),
                    },
                },
                "required": ["to", "subject"],
            },
        ),
        Tool(
            name="update_draft",
            description=(
                "Replace an existing draft with new content. Internally APPENDs "
                "a new draft and EXPUNGEs the old UID, so the returned UID is "
                "different from the input."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "uid": {
                        "type": "integer",
                        "description": "UID of the draft to replace",
                    },
                    "to": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "subject": {"type": "string"},
                    "body_text": {"type": "string"},
                    "body_html": {"type": "string"},
                    "cc": {"type": "array", "items": {"type": "string"}},
                    "bcc": {"type": "array", "items": {"type": "string"}},
                    "attachments": _ATTACHMENTS_PROP,
                    "attach_from": _ATTACH_FROM_SCHEMA,
                    "signature": _SIGNATURE_PROP,
                    "drafts_folder": {"type": "string"},
                },
                "required": ["uid", "to", "subject"],
            },
        ),
        Tool(
            name="delete_draft",
            description=(
                "Permanently delete a draft (STORE \\Deleted + EXPUNGE). "
                "Idempotent: returns deleted=false / reason=draft_not_found if "
                "the UID is no longer in the folder."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "uid": {"type": "integer"},
                    "drafts_folder": {
                        "type": "string",
                        "description": "Folder containing the draft (default: auto-detected drafts folder)",
                    },
                },
                "required": ["uid"],
            },
        ),
        Tool(
            name="save_reply_draft",
            description=(
                "Save a properly-threaded reply as a DRAFT (no send). "
                "Sets In-Reply-To + References from the original message and "
                "prepends 'Re:' to the subject (deduplicating 'Re: Re:'). "
                "If reply_all=true, copies the original To+Cc to Cc (minus "
                "the user's own address). The quote goes into the text AND "
                "the HTML part." + _BODY_HINT
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "original_uid": {
                        "type": "integer",
                        "description": "UID of the email being replied to",
                    },
                    "original_folder": {
                        "type": "string",
                        "description": "Folder containing the original (default: INBOX)",
                        "default": "INBOX",
                    },
                    "body_text": {"type": "string"},
                    "body_html": {"type": "string"},
                    "reply_all": {
                        "type": "boolean",
                        "default": False,
                        "description": "If true, includes original To+Cc as Cc (minus self)",
                    },
                    "include_quote": {
                        "type": "boolean",
                        "default": True,
                        "description": "If true, append a quoted copy of the original body",
                    },
                    "attachments": _ATTACHMENTS_PROP,
                    "attach_from": _ATTACH_FROM_SCHEMA,
                    "signature": _SIGNATURE_PROP,
                    "drafts_folder": {"type": "string"},
                },
                "required": ["original_uid"],
            },
        ),
        Tool(
            name="save_forward_draft",
            description=(
                "Save a forwarded copy as a DRAFT (no send). Subject is "
                "prefixed with 'Fwd:' and the original headers + body are "
                "embedded as a quoted block. By default the original "
                "attachments are carried over – set forward_attachments=false "
                "to drop them." + _BODY_HINT
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "original_uid": {"type": "integer"},
                    "original_folder": {
                        "type": "string",
                        "description": "Folder containing the original (default: INBOX)",
                        "default": "INBOX",
                    },
                    "to": {"type": "array", "items": {"type": "string"}},
                    "cc": {"type": "array", "items": {"type": "string"}},
                    "bcc": {"type": "array", "items": {"type": "string"}},
                    "body_text": {
                        "type": "string",
                        "description": "Optional preface text before the forwarded block",
                    },
                    "body_html": {"type": "string"},
                    "forward_attachments": {
                        "type": "boolean",
                        "default": True,
                        "description": "Carry over the original attachments (default true)",
                    },
                    "attach_from": _ATTACH_FROM_SCHEMA,
                    "signature": _SIGNATURE_PROP,
                    "additional_attachments": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "filename": {"type": "string"},
                                "content_type": {"type": "string"},
                                "data_base64": {"type": "string"},
                            },
                        },
                    },
                    "drafts_folder": {"type": "string"},
                },
                "required": ["original_uid", "to"],
            },
        ),
    ]


def get_db_tools() -> list[Tool]:
    """Get DB-backed tool definitions (only exposed when EMAIL_DB_ENABLED=true)."""
    return [
        Tool(
            name="db_search_emails",
            description=(
                "Full-text search across all locally cached emails (subject, sender, "
                "recipient, body). Much faster than IMAP search and works across all "
                "folders simultaneously. Each hit shows at most "
                f"{_LIST_BODY_PREVIEW} characters of body_text; body_truncated and "
                "body_length tell whether more exists – read the full text with "
                "db_get_email. Requires EMAIL_DB_ENABLED=true." + _READ_ONLY_NOTE
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "FTS5 search query. Supports: plain words, "
                            '"exact phrase", field:value (subject:, from_addr:, body_text:), '
                            "AND / OR / NOT operators."
                        ),
                    },
                    "folder": {
                        "type": "string",
                        "description": "Restrict search to a specific folder (optional)",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of results (default: 20)",
                        "default": 20,
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="db_list_emails",
            description=(
                "List emails from the local cache, newest first. "
                "Faster than search_emails for browsing. Returns no body text, only "
                "body_length – read a mail with db_get_email. "
                "Requires EMAIL_DB_ENABLED=true." + _READ_ONLY_NOTE
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "folder": {
                        "type": "string",
                        "description": "Folder to list (optional – all folders if omitted)",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Number of emails to return (default: 50)",
                        "default": 50,
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Pagination offset (default: 0)",
                        "default": 0,
                    },
                    "unread_only": {
                        "type": "boolean",
                        "description": "Only return unread emails (default: false)",
                        "default": False,
                    },
                },
            },
        ),
        Tool(
            name="db_get_email",
            description=(
                "Read ONE email completely: headers, full body_text (paged for long "
                "mails) and attachment list. Served from the local cache; if the mail "
                "is not cached yet it is loaded from IMAP (source='imap'). HTML-only "
                "mails are converted to readable text. When truncated=true, call "
                "again with offset=next_offset until truncated=false. "
                "Requires EMAIL_DB_ENABLED=true." + _READ_ONLY_NOTE
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "uid": {
                        "type": "integer",
                        "description": "UID of the email (from db_list_emails / db_search_emails)",
                    },
                    "folder": {
                        "type": "string",
                        "description": "Folder containing the email (default: INBOX)",
                        "default": "INBOX",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Character offset into body_text (default: 0)",
                        "default": 0,
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "Maximum characters of body_text to return (default: 20000)",
                        "default": 20000,
                    },
                },
                "required": ["uid"],
            },
        ),
        Tool(
            name="db_sync_status",
            description=(
                "Show the status of the local email cache: total email count, "
                "per-folder breakdown, and last sync timestamps. "
                "Requires EMAIL_DB_ENABLED=true."
            ),
            input_schema={
                "type": "object",
                "properties": {},
            },
        ),
    ]


def get_all_tools() -> list[Tool]:
    """Get all tool definitions."""
    tools = get_imap_tools() + get_smtp_tools()
    if _DB_ENABLED:
        tools += get_db_tools()
    tools += get_transfer_tools()
    return tools


_REQUIRES_MSG_OR_UID = {
    "get_email",
    "mark_read",
    "mark_unread",
    "mark_flagged",
    "unmark_flagged",
    "move_email",
    "copy_email",
    "delete_email",
}


def _require_message_id_or_uid(name: str, arguments: dict) -> None:
    """Validate that either ``message_id`` or ``uid`` was supplied.

    The Anthropic Tools API rejects ``anyOf`` at the top level of an
    ``input_schema`` (see error `tools.<n>.custom.input_schema: input_schema
    does not support oneOf, allOf, or anyOf at the top level`), so the
    either-or constraint that used to live in the JSON Schema is now
    enforced here at call time.
    """
    if name not in _REQUIRES_MSG_OR_UID:
        return
    if not arguments.get("message_id") and not arguments.get("uid"):
        raise ValueError(
            f"{name}: either 'message_id' (sequence number) or 'uid' (unique id) must be provided"
        )


async def handle_imap_tool(name: str, arguments: dict) -> list[TextContent]:
    """Handle IMAP tool calls."""
    _require_message_id_or_uid(name, arguments)
    client = get_imap_client()

    if name == "list_folders":
        result = client.list_folders()
        return [TextContent(type="text", text=str(result))]

    elif name == "create_folder":
        result = client.create_folder(arguments["folder_name"])
        return [TextContent(type="text", text=str(result))]

    elif name == "delete_folder":
        result = client.delete_folder(arguments["folder_name"])
        return [TextContent(type="text", text=str(result))]

    elif name == "rename_folder":
        result = client.rename_folder(arguments["old_name"], arguments["new_name"])
        return [TextContent(type="text", text=str(result))]

    elif name == "search_emails":
        folder = arguments.get("folder", "INBOX")
        criteria = arguments.get("criteria", "ALL")
        limit = arguments.get("limit", 10)

        # DB-first: when cache is enabled, translate simple IMAP criteria to DB queries.
        # Falls back to live IMAP for criteria we can't translate.
        if _DB_ENABLED:
            store = get_email_store()
            db_result = _db_search(store, criteria, folder, limit) if store else None
            if db_result is not None:
                for r in db_result:
                    _preview_body(r)
                return [TextContent(type="text", text=str(db_result))]
            # Unsupported criteria – fall through to IMAP below

        result = client.search_emails(folder=folder, criteria=criteria, limit=limit)
        return [TextContent(type="text", text=str(result))]

    elif name == "get_email":
        result = client.get_email(
            folder=arguments.get("folder", "INBOX"),
            message_id=arguments.get("message_id"),
            uid=arguments.get("uid"),
            include_body=arguments.get("include_body", True),
        )
        return [TextContent(type="text", text=str(result))]

    elif name == "mark_read":
        result = client.mark_read(
            folder=arguments.get("folder", "INBOX"),
            message_id=arguments.get("message_id"),
            uid=arguments.get("uid"),
        )
        return [TextContent(type="text", text=str(result))]

    elif name == "mark_unread":
        result = client.mark_unread(
            folder=arguments.get("folder", "INBOX"),
            message_id=arguments.get("message_id"),
            uid=arguments.get("uid"),
        )
        return [TextContent(type="text", text=str(result))]

    elif name == "mark_flagged":
        result = client.mark_flagged(
            folder=arguments.get("folder", "INBOX"),
            message_id=arguments.get("message_id"),
            uid=arguments.get("uid"),
        )
        return [TextContent(type="text", text=str(result))]

    elif name == "unmark_flagged":
        result = client.unmark_flagged(
            folder=arguments.get("folder", "INBOX"),
            message_id=arguments.get("message_id"),
            uid=arguments.get("uid"),
        )
        return [TextContent(type="text", text=str(result))]

    elif name == "move_email":
        result = client.move_email(
            source_folder=arguments["source_folder"],
            target_folder=arguments["target_folder"],
            message_id=arguments.get("message_id"),
            uid=arguments.get("uid"),
        )
        return [TextContent(type="text", text=str(result))]

    elif name == "copy_email":
        result = client.copy_email(
            source_folder=arguments["source_folder"],
            target_folder=arguments["target_folder"],
            message_id=arguments.get("message_id"),
            uid=arguments.get("uid"),
        )
        return [TextContent(type="text", text=str(result))]

    elif name == "delete_email":
        result = client.delete_email(
            folder=arguments.get("folder", "INBOX"),
            message_id=arguments.get("message_id"),
            uid=arguments.get("uid"),
        )
        return [TextContent(type="text", text=str(result))]

    elif name == "get_current_date":
        result = client.get_current_date()
        return [TextContent(type="text", text=str(result))]

    elif name == "get_attachment":
        folder = arguments.get("folder", "INBOX")
        uid = arguments.get("uid")
        filename = arguments.get("filename")
        include_data = arguments.get("include_data", False)
        as_link = arguments.get("as_link", True)
        max_downloads = arguments.get("max_downloads", 1)

        result = None
        # DB-first: serve from local cache when available
        if _DB_ENABLED:
            store = get_email_store()
            if store and uid:
                try:
                    result = store.get_attachment_by_uid(
                        folder=folder,
                        uid=int(uid),
                        filename=filename,
                        include_data=include_data,
                        max_size_bytes=_ATTACHMENT_MAX_BYTES,
                    )
                except Exception:
                    result = None  # Fall back to live IMAP

        # Live IMAP fallback
        if result is None:
            result = client.get_attachment(
                folder=folder,
                uid=uid,
                filename=filename,
                include_data=include_data,
                max_size_bytes=_ATTACHMENT_MAX_BYTES,
            )
        if as_link:
            result.update(
                await _attachment_link(client, folder, uid, result["filename"], max_downloads)
            )
        return [TextContent(type="text", text=str(result))]

    elif name == "transfer_to_paperless":
        from ..transfer import upload_to_paperless

        folder = arguments.get("folder", "INBOX")
        uid = arguments.get("uid")
        filename = arguments.get("filename")

        # DB-first for bytes
        raw_data: bytes | None = None
        actual_filename = filename or "attachment"
        actual_content_type = "application/octet-stream"

        if _DB_ENABLED:
            store = get_email_store()
            if store and uid:
                try:
                    db_bytes = store.get_attachment_bytes_by_uid(
                        folder=folder, uid=int(uid), filename=filename
                    )
                    if db_bytes:
                        raw_data, actual_filename, actual_content_type = db_bytes
                except Exception:
                    pass

        if raw_data is None:
            raw_data, actual_filename, actual_content_type = client.get_attachment_bytes(
                folder=folder, uid=uid, filename=filename
            )

        result = await upload_to_paperless(
            data=raw_data,
            filename=actual_filename,
            content_type=actual_content_type,
            title=arguments.get("title"),
            correspondent_id=arguments.get("correspondent_id"),
            document_type_id=arguments.get("document_type_id"),
            tag_ids=arguments.get("tag_ids"),
        )
        return [TextContent(type="text", text=str(result))]

    elif name == "transfer_to_hero":
        from ..transfer import upload_to_hero

        folder = arguments.get("folder", "INBOX")
        uid = arguments.get("uid")
        filename = arguments.get("filename")

        raw_data = None
        actual_filename = filename or "attachment"
        actual_content_type = "application/octet-stream"

        if _DB_ENABLED:
            store = get_email_store()
            if store and uid:
                try:
                    db_bytes = store.get_attachment_bytes_by_uid(
                        folder=folder, uid=int(uid), filename=filename
                    )
                    if db_bytes:
                        raw_data, actual_filename, actual_content_type = db_bytes
                except Exception:
                    pass

        if raw_data is None:
            raw_data, actual_filename, actual_content_type = client.get_attachment_bytes(
                folder=folder, uid=uid, filename=filename
            )

        result = await upload_to_hero(
            data=raw_data,
            filename=actual_filename,
            content_type=actual_content_type,
            project_id=arguments["project_id"],
            category=arguments.get("category"),
        )
        return [TextContent(type="text", text=str(result))]

    # ------------------------------------------------------------------
    # DB-backed tools (only active when EMAIL_DB_ENABLED=true)
    # ------------------------------------------------------------------

    elif name == "db_search_emails":
        store = get_email_store()
        if store is None:
            return [TextContent(type="text", text="Error: EMAIL_DB_ENABLED is not set to true.")]
        query = arguments["query"]
        try:
            results = store.search_fts(
                query=query, folder=arguments.get("folder"), limit=arguments.get("limit", 20)
            )
        except sqlite3.OperationalError:
            # FTS5 syntax error, e.g. "01-Sep-2026" → "no such column: Sep".
            # Retry with every term quoted as a literal.
            literal = " ".join('"' + t.replace('"', '""') + '"' for t in query.split())
            results = store.search_fts(
                query=literal, folder=arguments.get("folder"), limit=arguments.get("limit", 20)
            )
        # Strip large body_html and shorten body_text to keep output readable;
        # the cut is visible via body_truncated / body_length.
        for r in results:
            _preview_body(r)
        return [TextContent(type="text", text=str(results))]

    elif name == "get_attachment_text":
        result = await _attachment_text(
            get_email_store() if _DB_ENABLED else None,
            client,
            folder=arguments.get("folder") or "INBOX",
            uid=int(arguments["uid"]),
            filename=arguments.get("filename"),
            offset=int(arguments.get("offset") or 0),
            max_chars=int(arguments.get("max_chars") or 15000),
            pages=arguments.get("pages"),
            query=arguments.get("query"),
        )
        return [TextContent(type="text", text=str(result))]

    elif name == "db_get_email":
        store = get_email_store()
        if store is None:
            return [TextContent(type="text", text="Error: EMAIL_DB_ENABLED is not set to true.")]
        result = _db_get_email(
            store,
            client,
            folder=arguments.get("folder") or "INBOX",
            uid=int(arguments["uid"]),
            offset=int(arguments.get("offset") or 0),
            max_chars=int(arguments.get("max_chars") or 20000),
        )
        return [TextContent(type="text", text=str(result))]

    elif name == "db_list_emails":
        store = get_email_store()
        if store is None:
            return [TextContent(type="text", text="Error: EMAIL_DB_ENABLED is not set to true.")]
        results = store.list_emails(
            folder=arguments.get("folder"),
            limit=arguments.get("limit", 50),
            offset=arguments.get("offset", 0),
            unread_only=arguments.get("unread_only", False),
        )
        return [TextContent(type="text", text=str(results))]

    elif name == "db_sync_status":
        store = get_email_store()
        if store is None:
            return [TextContent(type="text", text="Error: EMAIL_DB_ENABLED is not set to true.")]
        return [TextContent(type="text", text=str(store.get_stats()))]

    return None  # Not an IMAP tool


async def handle_smtp_tool(name: str, arguments: dict) -> list[TextContent]:
    """Handle SMTP tool calls."""
    imap_client = get_imap_client()
    smtp_client = get_smtp_client()

    from .. import compose
    from ..operations import drafts as draft_ops
    from ..transfer import resolve_attach_from

    cfg = compose.get_compose_config()
    sender = imap_client.config.user
    sender_name = cfg.from_name or None
    signature = bool(arguments.get("signature", True))

    async def _attachment_dicts(key: str = "attachments") -> list[dict] | None:
        # attach_from references (Paperless / Nextcloud / URL) are fetched
        # server-side and merged with the caller's inline base64 list.
        merged = list(arguments.get(key) or []) + await resolve_attach_from(
            arguments.get("attach_from")
        )
        return merged or None

    def _to_attachments(dicts: list[dict] | None) -> list[Attachment] | None:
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

    def _send(composed: compose.Composed) -> list[TextContent]:
        result, _message = send_prepared(
            smtp_client,
            sender=sender,
            sender_name=sender_name,
            to=composed.to,
            cc=composed.cc,
            bcc=composed.bcc,
            subject=composed.subject,
            body_text=composed.body_text,
            body_html=composed.body_html,
            attachments=_to_attachments(composed.attachments),
            headers=composed.headers,
        )
        return [TextContent(type="text", text=str(result))]

    def _original(uid_key: str, mid_key: str):
        connection = imap_client._ensure_connected()
        folder = arguments.get("original_folder") or "INBOX"
        uid = arguments.get(uid_key)
        if uid is None:
            mid = arguments.get(mid_key)
            if not mid:
                raise ValueError(f"{uid_key} or {mid_key} is required")
            uid = compose.find_uid_by_message_id(connection, folder, mid)
        return compose.fetch_original(connection, folder, int(uid))

    if name == "send_email":
        if not arguments.get("body_text") and not arguments.get("body_html"):
            raise ValueError("body_text or body_html is required")
        text, html = compose.assemble_bodies(
            arguments.get("body_text"), arguments.get("body_html"), signature=signature, cfg=cfg
        )
        return _send(
            compose.Composed(
                to=arguments["to"],
                cc=arguments.get("cc"),
                bcc=arguments.get("bcc"),
                subject=arguments["subject"],
                body_text=text,
                body_html=html,
                attachments=await _attachment_dicts(),
            )
        )

    elif name == "send_reply":
        original = _original("original_uid", "reply_to_message_id")
        return _send(
            compose.compose_reply(
                original,
                own_address=sender,
                body_text=arguments.get("body_text"),
                body_html=arguments.get("body_html"),
                reply_all=arguments.get("reply_all", False),
                include_quote=arguments.get("quote_original", True),
                signature=signature,
                to=arguments.get("to"),
                cc=arguments.get("cc"),
                attachments=await _attachment_dicts(),
                cfg=cfg,
            )
        )

    elif name == "send_forward":
        original = _original("original_uid", "original_message_id")
        return _send(
            compose.compose_forward(
                original,
                to=arguments["to"],
                cc=arguments.get("cc"),
                bcc=arguments.get("bcc"),
                body_text=arguments.get("body_text"),
                body_html=arguments.get("body_html"),
                forward_attachments=arguments.get("forward_attachments", True),
                attachments=await _attachment_dicts(),
                signature=signature,
                cfg=cfg,
            )
        )

    elif name == "send_draft":
        connection = imap_client._ensure_connected()
        uid = int(arguments["uid"])
        folder, draft = draft_ops.load_draft(connection, uid, arguments.get("drafts_folder"))
        from email.utils import formatdate, getaddresses

        rcpts = [
            addr
            for _n, addr in getaddresses(
                draft.get_all("To", []) + draft.get_all("Cc", []) + draft.get_all("Bcc", [])
            )
            if addr
        ]
        if not rcpts:
            raise ValueError(f"Draft UID {uid} has no recipients – not sent.")
        del draft["Date"]
        draft["Date"] = formatdate(localtime=True)
        # smtplib.send_message drops the Bcc header from the transmitted copy;
        # the Sent copy keeps it as the user's own record (like Spark).
        _send_message(smtp_client, draft, from_addr=sender, to_addrs=rcpts)
        sent_folder = draft_ops.append_to_sent(connection, draft.as_bytes())
        draft_ops.delete_draft(connection=connection, uid=uid, folder=folder)
        result = {
            "sent": True,
            "to": rcpts,
            "message_id": draft.get("Message-ID"),
            "sent_folder": sent_folder,
            "deleted_draft_uid": uid,
        }
        return [TextContent(type="text", text=str(result))]

    # ---------------------------------------------------------------------
    # Draft management – APPENDs to the IMAP drafts folder, no SMTP send.
    # The drafts module needs the raw imaplib connection (for APPEND /
    # UID STORE / EXPUNGE), which we get from the IMAP client wrapper.
    # ---------------------------------------------------------------------
    elif name in (
        "save_draft",
        "update_draft",
        "delete_draft",
        "save_reply_draft",
        "save_forward_draft",
    ):
        connection = imap_client._ensure_connected()

        if name in ("save_draft", "update_draft"):
            text, html = compose.assemble_bodies(
                arguments.get("body_text"),
                arguments.get("body_html"),
                signature=signature,
                cfg=cfg,
            )
            common = dict(
                connection=connection,
                sender=sender,
                sender_name=sender_name,
                to=arguments["to"],
                subject=arguments["subject"],
                body_text=text,
                body_html=html,
                cc=arguments.get("cc"),
                bcc=arguments.get("bcc"),
                attachments=await _attachment_dicts(),
            )
            if name == "save_draft":
                result = draft_ops.save_draft(
                    **common, drafts_folder=arguments.get("drafts_folder")
                )
            else:
                result = draft_ops.update_draft(
                    **common,
                    uid=int(arguments["uid"]),
                    folder=arguments.get("drafts_folder"),
                )
        elif name == "delete_draft":
            result = draft_ops.delete_draft(
                connection=connection,
                uid=int(arguments["uid"]),
                folder=arguments.get("drafts_folder"),
            )
        elif name == "save_reply_draft":
            result = draft_ops.save_reply_draft(
                connection=connection,
                sender=sender,
                sender_name=sender_name,
                original_uid=int(arguments["original_uid"]),
                original_folder=arguments.get("original_folder", "INBOX"),
                body_text=arguments.get("body_text"),
                body_html=arguments.get("body_html"),
                reply_all=arguments.get("reply_all", False),
                include_quote=arguments.get("include_quote", True),
                signature=signature,
                attachments=await _attachment_dicts(),
                drafts_folder=arguments.get("drafts_folder"),
                cfg=cfg,
            )
        else:  # save_forward_draft
            # attach_from items go alongside `additional_attachments`, the
            # carried-over originals are controlled by `forward_attachments`.
            result = draft_ops.save_forward_draft(
                connection=connection,
                sender=sender,
                sender_name=sender_name,
                original_uid=int(arguments["original_uid"]),
                original_folder=arguments.get("original_folder", "INBOX"),
                to=arguments["to"],
                cc=arguments.get("cc"),
                bcc=arguments.get("bcc"),
                body_text=arguments.get("body_text"),
                body_html=arguments.get("body_html"),
                forward_attachments=arguments.get("forward_attachments", True),
                additional_attachments=await _attachment_dicts("additional_attachments"),
                signature=signature,
                drafts_folder=arguments.get("drafts_folder"),
                cfg=cfg,
            )
        return [TextContent(type="text", text=str(result))]

    return None  # Not an SMTP tool


__all__ = [
    "get_imap_tools",
    "get_smtp_tools",
    "get_all_tools",
    "handle_imap_tool",
    "handle_smtp_tool",
]
