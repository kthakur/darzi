"""A test client for the local passkey server, with no network connection.

Each exchange gives the server one end of a `socket.socketpair()`, as if a
client connected, and writes the raw HTTP request into the other end. So no
test connects a socket, and the autouse `no_network` fixture stays on. The
client address is a parameter, so a test can show the 127.0.0.1 guard.
"""

from __future__ import annotations

import html
import json
import re
import socket
import threading
from dataclasses import dataclass
from typing import Any

from darzi.runs.localweb import LocalServer

from .passkey_fakes import ORIGIN, RP_ID

LOOPBACK_CLIENT = ("127.0.0.1", 50000)
_ATTR = re.compile(r'data-([a-z-]+)="([^"]*)"')


@dataclass(frozen=True)
class Reply:
    """One HTTP response: the status, the headers (lower-case names), the body."""

    status: int
    headers: dict[str, list[str]]
    body: bytes

    def header(self, name: str) -> str:
        """Return the one value of the header `name`."""
        [value] = self.headers[name.lower()]
        return value

    def json(self) -> Any:
        """Return the body as JSON."""
        return json.loads(self.body)

    def text(self) -> str:
        """Return the body as text."""
        return self.body.decode("utf-8")


def raw_exchange(
    server: LocalServer, raw: bytes, client: tuple[str, int] = LOOPBACK_CLIENT
) -> bytes:
    """Give `raw` to the server as one connection; return the raw response."""
    ours, theirs = socket.socketpair()

    def handle() -> None:
        try:
            server.finish_request(theirs, client)
        finally:
            server.shutdown_request(theirs)

    def write() -> None:
        try:
            ours.sendall(raw)
            ours.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    handler = threading.Thread(target=handle)
    writer = threading.Thread(target=write)
    handler.start()
    writer.start()
    chunks: list[bytes] = []
    while chunk := ours.recv(65536):
        chunks.append(chunk)
    handler.join()
    writer.join()
    ours.close()
    return b"".join(chunks)


def parse(raw: bytes) -> Reply:
    """Return the Reply of a raw HTTP response."""
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1])
    headers: dict[str, list[str]] = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers.setdefault(name.strip().lower(), []).append(value.strip())
    return Reply(status, headers, body)


def request(
    server: LocalServer,
    method: str,
    path: str,
    *,
    body: Any = None,
    data: bytes | None = None,
    host: str | None = RP_ID,
    origin: str | None = ORIGIN,
    content_type: str | None = "application/json",
    length: str | None = None,
    extra: list[tuple[str, str]] | None = None,
    client: tuple[str, int] = LOOPBACK_CLIENT,
) -> Reply:
    """Send one request to `server`; return the reply.

    `body` is sent as JSON; `data` as raw bytes. A header with the value None
    is left out.
    """
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    headers: list[tuple[str, str]] = []
    if host is not None:
        headers.append(("Host", host))
    if method == "POST":
        if origin is not None:
            headers.append(("Origin", origin))
        if content_type is not None:
            headers.append(("Content-Type", content_type))
        if length is None and data is not None:
            length = str(len(data))
        if length is not None:
            headers.append(("Content-Length", length))
    headers += extra or []
    head = f"{method} {path} HTTP/1.1\r\n"
    head += "".join(f"{k}: {v}\r\n" for k, v in headers) + "\r\n"
    return parse(raw_exchange(server, head.encode("latin-1") + (data or b""), client))


def page_values(reply: Reply) -> dict[str, str]:
    """Return the data attributes of the page in `reply`, unescaped."""
    return {k: html.unescape(v) for k, v in _ATTR.findall(reply.text())}
