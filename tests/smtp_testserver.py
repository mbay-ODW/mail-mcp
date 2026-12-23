"""Tiny SMTP server that records envelopes – no external dependency."""

from __future__ import annotations

import socketserver
import threading


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        def say(line: str) -> None:
            self.wfile.write(line.encode() + b"\r\n")

        say("220 test")
        rcpts: list[str] = []
        while line := self.rfile.readline():
            text = line.decode().strip()
            cmd = text.upper()
            if cmd.startswith("EHLO"):
                self.wfile.write(b"250-test\r\n250 AUTH PLAIN\r\n")
            elif cmd.startswith("AUTH"):
                say("235 ok")
            elif cmd.startswith("RCPT TO:"):
                rcpts.append(text[8:].split(">")[0].strip("< "))
                say("250 ok")
            elif cmd == "DATA":
                say("354 go")
                data = b""
                while (part := self.rfile.readline()) != b".\r\n":
                    data += part
                self.server.sent.append((rcpts, data))
                rcpts = []
                say("250 ok")
            elif cmd == "QUIT":
                say("221 bye")
                return
            else:
                say("250 ok")


class SMTPTestServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.sent: list[tuple[list[str], bytes]] = []
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def stop(self) -> None:
        self.shutdown()
        self.server_close()
