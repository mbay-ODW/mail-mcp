"""TLS context for outgoing IMAP and SMTP connections.

``imaplib`` and ``smtplib`` do not verify the server certificate unless they are given a
context: without one, anyone on the network path can read the mailbox password and the mail.
Every TLS connection of this server therefore uses :func:`client_context`.
"""

import os
import ssl


def client_context() -> ssl.SSLContext:
    """Return a context that verifies the certificate chain and the host name.

    ``MAIL_TLS_CA_FILE`` may name a PEM file with additional trusted certificates, for a mail
    server with a private CA. There is deliberately no switch to turn verification off.
    """
    context = ssl.create_default_context()
    ca_file = os.getenv("MAIL_TLS_CA_FILE", "").strip()
    if ca_file:
        context.load_verify_locations(cafile=ca_file)
    return context
