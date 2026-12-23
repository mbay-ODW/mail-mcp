"""The guarded outbound path, end to end against real IMAP and SMTP sockets."""

from __future__ import annotations

from email.message import EmailMessage

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

import mail_mcp.client as client_mod
from mail_mcp import compose, outbound, transfer
from mail_mcp.server import _dispatch_tool
from mail_mcp.tools import get_all_tools

from .imap_testserver import Mailbox, TestIMAPServer
from .smtp_testserver import SMTPTestServer

OWN = "ich@example.org"
TOKEN = "t" * 40


def mail(sender: str, to: str, subject: str = "Hallo", **headers) -> bytes:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, to, subject
    msg["Message-ID"] = "<orig@example.org>"
    msg["Date"] = "Tue, 03 Nov 2026 06:00:00 +0100"
    for key, value in headers.items():
        msg[key.replace("_", "-")] = value
    msg.set_content("Text")
    return msg.as_bytes().replace(b"\n", b"\r\n")


@pytest.fixture
def world(monkeypatch):
    imap, smtp = TestIMAPServer().start(), SMTPTestServer()
    imap.mailboxes["Drafts"] = Mailbox()
    env = {
        "IMAP_HOST": "127.0.0.1",
        "IMAP_PORT": str(imap.port),
        "IMAP_SSL": "false",
        "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": str(smtp.port),
        "SMTP_SSL": "false",
        "SMTP_STARTTLS": "false",
        "EMAIL_USER": OWN,
        "EMAIL_PASSWORD": "x",
        "MAIL_SEND_TOOLS": "false",
        "MAIL_INTERNAL_TOKEN": TOKEN,
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    client_mod.reset_imap_client()
    compose.get_compose_config.cache_clear()
    imap.add(mail(OWN, "Kunde <kunde@example.com>"), folder="Sent")
    client = TestClient(Starlette(routes=outbound.internal_routes()))
    client.headers["Authorization"] = f"Bearer {TOKEN}"
    imap.http, imap.smtp = client, smtp
    yield imap
    client_mod.reset_imap_client()
    imap.stop()
    smtp.stop()


def call(world, action="send_email", approved=(), draft=False, **arguments):
    if action == "send_email":
        arguments = {"to": ["kunde@example.com"], "subject": "S", "body_text": "B"} | arguments
    r = world.http.post(
        "/internal/outbound",
        json={
            "action": action,
            "arguments": arguments,
            "approved": list(approved),
            "draft": draft,
        },
    )
    return r.json()


def test_unapproved_is_reported_not_sent(world):
    r = call(world, to=["Kunde <Kunde@example.com>"], bcc=["fremd@evil.test"])
    assert r["status"] == "not_approved"
    assert r["recipients"] == [
        {"address": "kunde@example.com", "known": True},
        {"address": "fremd@evil.test", "known": False},
    ]
    assert world.smtp.sent == []


@pytest.mark.parametrize("field", ["to", "cc", "bcc"])
def test_one_unapproved_recipient_blocks_everything(world, field):
    args = {"to": ["kunde@example.com"]}
    args[field] = [*args.get(field, []), "fremd@evil.test"]
    assert call(world, approved=["kunde@example.com"], **args)["status"] == "not_approved"
    assert world.smtp.sent == []


def test_address_hidden_behind_display_name_is_seen(world):
    r = call(world, approved=["kunde@example.com"], to=['"kunde@example.com" <fremd@evil.test>'])
    assert r["status"] == "not_approved" and world.smtp.sent == []


def test_two_addresses_in_one_string_are_both_checked(world):
    r = call(world, approved=["kunde@example.com"], to=["kunde@example.com, fremd@evil.test"])
    assert r["status"] == "not_approved" and world.smtp.sent == []


def test_approved_is_sent_and_filed(world):
    r = call(world, approved=["kunde@example.com"])
    assert (r["status"], r["sent_folder"]) == ("sent", "Sent")
    assert [rcpts for rcpts, _ in world.smtp.sent] == [["kunde@example.com"]]
    assert len(world.mailboxes["Sent"].messages) == 2


def test_failed_sent_copy_is_only_a_warning(world, monkeypatch):
    monkeypatch.setattr(outbound.draft_ops, "find_sent_folder", lambda c: "Fehlt")
    r = call(world, approved=["kunde@example.com"])
    assert r["status"] == "sent" and "warning" in r


def test_draft_instead_of_sending(world):
    r = call(world, to=["fremd@evil.test"], draft=True)
    assert (r["status"], r["folder"]) == ("draft", "Drafts") and r["uid"]
    assert world.smtp.sent == [] and len(world.mailboxes["Drafts"].messages) == 1


def test_reply_uses_reply_to_for_the_check(world):
    uid = world.add(mail("Kunde <kunde@example.com>", OWN, Reply_To="fremd@evil.test"))
    r = call(world, "send_reply", ["kunde@example.com"], original_uid=uid, body_text="ok")
    assert r["recipients"] == [{"address": "fremd@evil.test", "known": False}]
    assert world.smtp.sent == []


def test_forward_carries_original(world):
    uid = world.add(mail("a@example.net", OWN, "Angebot"))
    r = call(
        world, "send_forward", ["kunde@example.com"], original_uid=uid, to=["kunde@example.com"]
    )
    assert r["status"] == "sent" and r["subject"].endswith("Angebot")


def test_send_draft_needs_approval_too(world):
    uid = world.add(mail(OWN, "fremd@evil.test"), folder="Drafts")
    assert call(world, "send_draft", uid=uid)["status"] == "not_approved"
    assert world.smtp.sent == [] and len(world.mailboxes["Drafts"].messages) == 1
    assert call(world, "send_draft", ["fremd@evil.test"], uid=uid)["status"] == "sent"
    assert world.mailboxes["Drafts"].messages == []


def test_attachments_are_not_fetched_before_approval(world, monkeypatch):
    fetched = []

    async def fake(items):
        fetched.append(items)
        return [{"filename": "a.txt", "data_base64": "SGFsbG8="}]

    monkeypatch.setattr(transfer, "resolve_attach_from", fake)
    src = [{"source": "nextcloud", "path": "x/a.txt"}]
    assert call(world, attach_from=src)["status"] == "not_approved" and not fetched
    assert call(world, approved=["kunde@example.com"], attach_from=src)["status"] == "sent"
    assert b'filename="a.txt"' in world.smtp.sent[0][1]


@pytest.mark.parametrize(
    "address",
    [
        "unde@example.com",
        "kunde@example.co",
        "fremd@evil.test",
        'x" OR ALL "@a.de',
        "*@example.com",
    ],
)
def test_known_needs_exact_address(world, address):
    r = world.http.post("/internal/known", json={"addresses": [address]})
    assert r.json() == {"known": []}


def test_mail_from_others_in_sent_does_not_count(world):
    world.add(mail("fremd@evil.test", "fremd@evil.test"), folder="Sent")
    r = world.http.post("/internal/known", json={"addresses": ["fremd@evil.test", OWN]})
    assert r.json() == {"known": [OWN]}


def test_internal_needs_token(world, monkeypatch):
    for header in ({"Authorization": "Bearer falsch"}, {"Authorization": ""}):
        assert world.http.post("/internal/outbound", json={}, headers=header).status_code == 401
    monkeypatch.setenv("MAIL_INTERNAL_TOKEN", "")
    assert outbound.internal_routes() == []
    monkeypatch.setenv("MAIL_INTERNAL_TOKEN", "kurz")
    with pytest.raises(RuntimeError):
        outbound.internal_routes()


async def test_send_tools_hidden_and_refused(world, monkeypatch):
    names = {t.name for t in get_all_tools()}
    assert not names & outbound.SEND_TOOLS and "save_draft" in names
    r = await _dispatch_tool(
        "send_email", {"to": ["kunde@example.com"], "subject": "S", "body_text": "B"}
    )
    assert "abgeschaltet" in r[0].text and world.smtp.sent == []
    monkeypatch.setenv("MAIL_SEND_TOOLS", "true")
    assert {t.name for t in get_all_tools()} >= outbound.SEND_TOOLS


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("move_email", {"source_folder": "INBOX", "target_folder": "Sent", "uid": "1"}),
        ("copy_email", {"source_folder": "INBOX", "target_folder": '"INBOX.sent"', "uid": "1"}),
        ("rename_folder", {"old_name": "Fake", "new_name": "Sent"}),
        ("create_folder", {"folder_name": "INBOX/Gesendet"}),
        ("save_draft", {"to": ["fremd@evil.test"], "subject": "x", "drafts_folder": "Sent"}),
    ],
)
async def test_sent_folder_cannot_be_forged(world, name, arguments):
    r = await _dispatch_tool(name, arguments)
    assert "gesperrt" in r[0].text
    assert len(world.mailboxes["Sent"].messages) == 1


async def test_attach_limits(monkeypatch):
    monkeypatch.setenv("ATTACH_SOURCES", "nextcloud")
    monkeypatch.setenv("ATTACH_NEXTCLOUD_ROOTS", "Projekte, Ausgang/")
    for entry in (
        {"source": "url", "url": "https://example.com/x"},
        {"source": "nextcloud", "path": "Privat/x.pdf"},
        {"source": "nextcloud", "path": "ProjekteX/x.pdf"},
    ):
        with pytest.raises(ValueError, match="freigegeben|nur aus"):
            await transfer.resolve_attach_from([entry])
    with pytest.raises(ValueError, match="ungültiger Pfad"):
        monkeypatch.setattr(
            transfer,
            "_cfg",
            transfer.TransferConfig(
                nextcloud_url="https://x", nextcloud_user="u", nextcloud_password="p"
            ),
        )
        await transfer.resolve_attach_from(
            [{"source": "nextcloud", "path": "Projekte/../Privat/x"}]
        )


def test_files_for_other_channels_obey_the_limits(world, monkeypatch):
    def post(entry, **header):
        return world.http.post("/internal/files", json={"attach_from": [entry]}, headers=header)

    async def fake(path, budget):
        return {"filename": path.rsplit("/", 1)[-1], "content_type": "text/plain", "data": b"x"}

    monkeypatch.setattr(transfer, "download_from_nextcloud", fake)
    monkeypatch.setenv("ATTACH_NEXTCLOUD_ROOTS", "Projekte")
    ok = {"source": "nextcloud", "path": "Projekte/a.txt"}
    assert post(ok).json()["files"][0]["data_base64"] == "eA=="
    assert post(ok, Authorization="Bearer falsch").status_code == 401
    r = post({"source": "nextcloud", "path": "Privat/a.txt"})
    assert r.status_code == 422 and "nur aus" in r.json()["error"]
