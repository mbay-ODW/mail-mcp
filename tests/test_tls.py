"""Outgoing IMAP and SMTP connections must verify the server certificate."""

import socket
import ssl
import threading
from unittest.mock import Mock, patch

import pytest

from mail_mcp.client import IMAPClient
from mail_mcp.config import IMAPConfig
from mail_mcp.smtp.connection import SMTPClient, SMTPConfig
from mail_mcp.smtp.errors import SMTPConnectionError
from mail_mcp.tls import client_context


def _verifies(context: ssl.SSLContext) -> bool:
    return context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True


def test_client_context_verifies_chain_and_host_name():
    assert _verifies(client_context())


def test_client_context_has_no_off_switch(monkeypatch):
    for name in ("MAIL_TLS_VERIFY", "IMAP_SSL_VERIFY", "SMTP_SSL_VERIFY", "PYTHONHTTPSVERIFY"):
        monkeypatch.setenv(name, "false")
    assert _verifies(client_context())


def test_client_context_reads_extra_ca_file(monkeypatch, tmp_path):
    monkeypatch.setenv("MAIL_TLS_CA_FILE", str(tmp_path / "missing.pem"))
    with pytest.raises(OSError):
        client_context()


@patch("mail_mcp.smtp.connection.smtplib.SMTP_SSL")
def test_smtp_ssl_gets_verifying_context(mock_smtp_ssl):
    SMTPClient(SMTPConfig("smtp.example.com", 465, "", "", ssl=True)).connect()
    assert _verifies(mock_smtp_ssl.call_args.kwargs["context"])


@patch("mail_mcp.smtp.connection.smtplib.SMTP")
def test_smtp_starttls_gets_verifying_context(mock_smtp):
    connection = Mock()
    mock_smtp.return_value = connection
    SMTPClient(SMTPConfig("smtp.example.com", 587, "", "", ssl=False, starttls=True)).connect()
    assert _verifies(connection.starttls.call_args.kwargs["context"])


class _TlsServer:
    """Local TLS listener whose handshake a verifying client must refuse."""

    def __init__(self, certfile: str, keyfile: str):
        self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._context.load_cert_chain(certfile, keyfile)
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.port = self._socket.getsockname()[1]
        self.handshakes = 0
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            try:
                raw, _ = self._socket.accept()
            except OSError:
                return
            try:
                with self._context.wrap_socket(raw, server_side=True) as tls:
                    self.handshakes += 1
                    tls.sendall(b"* OK ready\r\n")
            except (ssl.SSLError, OSError):
                pass

    def close(self) -> None:
        self._socket.close()


@pytest.fixture
def untrusted_server(tmp_path):
    trustme = pytest.importorskip("trustme")
    ca = trustme.CA()
    cert = ca.issue_cert("localhost")
    certfile, keyfile = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert.private_key_and_cert_chain_pem.write_to_path(str(certfile))
    keyfile.write_bytes(cert.private_key_pem.bytes())
    server = _TlsServer(str(certfile), str(keyfile))
    server.ca_file = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(str(server.ca_file))
    yield server
    server.close()


def test_imap_refuses_untrusted_certificate(untrusted_server):
    client = IMAPClient(IMAPConfig("localhost", untrusted_server.port, "user", "secret", ssl=True))
    with pytest.raises(Exception, match="could not be verified"):
        client.connect()
    assert untrusted_server.handshakes == 0


def test_smtp_refuses_untrusted_certificate(untrusted_server):
    client = SMTPClient(SMTPConfig("localhost", untrusted_server.port, "user", "secret", ssl=True))
    with pytest.raises(SMTPConnectionError):
        client.connect()
    assert untrusted_server.handshakes == 0


def test_extra_ca_file_makes_the_certificate_trusted(untrusted_server, monkeypatch):
    monkeypatch.setenv("MAIL_TLS_CA_FILE", str(untrusted_server.ca_file))
    client = IMAPClient(IMAPConfig("localhost", untrusted_server.port, "user", "secret", ssl=True))
    with pytest.raises(Exception) as failure:
        client.connect()  # the listener speaks no IMAP beyond the greeting
    assert "could not be verified" not in str(failure.value)
    assert untrusted_server.handshakes == 1
