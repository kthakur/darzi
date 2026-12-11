"""The local web server of the passkey pages (design 2026-12-05, sections 5.2, 5.6).

darzi listens on 127.0.0.1 only. Tailscale Serve on the owner's desktop gives
the HTTPS name `rp_id` and forwards it to the local port, so the owner's phone
can open the pages. This module has only the guards and the page loader; each
page session (`darzi.runs.enroll`, later the approve page) gives the routes.

The guards, before a route runs:

- The client address is 127.0.0.1 (Tailscale Serve connects from loopback).
- The `Host` header is exactly `rp_id`.
- For each POST: the `Origin` header is exactly `https://<rp_id>`, the
  `Content-Type` is `application/json`, `Content-Length` is present and at
  most 64 KiB, and the body is a UTF-8 JSON object with no duplicate key.

A failed guard gives a fixed short text with no detail from the request. Each
response has a strict Content-Security-Policy with a new nonce, and no cache.
The server writes no log line. It is single-threaded: one request at a time.

One request has at most `REQUEST_LIMIT` seconds from the accept for all its
reads, and its reads also stop at the deadline of the session that
`serve_until` got. So a slow client cannot hold the server past the session
deadline. A POST whose body is complete after the session deadline gets a
fixed refusal and does not reach the route of the session. So `serve_until`
returns at most one `POLL` after the session deadline.

A refused POST gets its reply with `Connection: close`; then the server closes
its send side and reads (and drops) the rest of the body, at most `MAX_DRAIN`
bytes in at most `DRAIN_TIMEOUT` seconds. So the client sees the refusal and
not a connection reset.
"""

from __future__ import annotations

import html
import http.server
import io
import json
import re
import secrets
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from importlib import resources
from typing import Any, Protocol, cast

# The bind address is a constant, never a setting.
BIND = "127.0.0.1"
LOOPBACK = "127.0.0.1"
# The largest POST body, in bytes.
MAX_BODY = 64 * 1024
# The socket timeout of one read, in seconds.
CONNECTION_TIMEOUT = 15
# The time of all the reads of one request, from the accept, in seconds.
REQUEST_LIMIT = 30.0
# After a refused POST: the most bytes and seconds to read and drop.
MAX_DRAIN = 1024 * 1024
DRAIN_TIMEOUT = 2.0
# The wait of one `handle_request()` call, in seconds.
POLL = 1.0
JSON_TYPE = "application/json"
HTML_TYPE = "text/html; charset=utf-8"
TEXT_TYPE = "text/plain; charset=utf-8"
PAGES = "pages"
_PLACEHOLDER = re.compile(r"\{\{([a-z_]+)\}\}")
_BLOCK_MARK = re.compile(r"\{\{[#/][a-z_]+\}\}")
# A repeated block: {{#key}}...{{/key}}.
_BLOCK = re.compile(r"\{\{#([a-z_]+)\}\}(.*?)\{\{/\1\}\}", re.S)
# The fixed texts of a refused request. They hold nothing from the request.
FIXED = {
    400: "Bad request.",
    403: "Forbidden.",
    404: "Not found.",
    405: "Method not allowed.",
    408: "Request timeout.",
    413: "Request too large.",
    500: "Server error.",
    501: "Not implemented.",
}


@dataclass(frozen=True)
class Response:
    """One HTTP response: the status, the content type and the body.

    `nonce` is the nonce of the page in the Content-Security-Policy; an empty
    `nonce` gets a new random one.
    """

    status: int
    content_type: str
    body: bytes
    nonce: str = ""


class Session(Protocol):
    """The routes of one page session. Each returns None for an unknown path."""

    def get(self, path: str) -> Response | None:
        """Return the response of a GET of `path`, or None."""
        ...

    def post(self, path: str, body: dict[str, Any]) -> Response | None:
        """Return the response of a POST of the JSON object `body` to `path`."""
        ...


def new_token() -> str:
    """Return a new random page token (128 bits, base64url)."""
    return secrets.token_urlsafe(16)


def same_token(given: Any, expected: str) -> bool:
    """Return True when `given` is a text equal to `expected` (constant time)."""
    if not isinstance(given, str):
        return False
    return secrets.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def new_nonce() -> str:
    """Return a new random nonce for the Content-Security-Policy."""
    return secrets.token_urlsafe(18)


def csp(nonce: str) -> str:
    """Return the Content-Security-Policy of a response with `nonce`."""
    return (
        f"default-src 'none'; script-src 'nonce-{nonce}'; "
        f"style-src 'nonce-{nonce}'; connect-src 'self'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    )


def _check_keys(name: str, templates: list[str], values: dict[str, str]) -> None:
    used: set[str] = set()
    for template in templates:
        used.update(_PLACEHOLDER.findall(template))
    if used != set(values):
        raise ValueError(f"the page {name} and its values do not agree")


def _fill(template: str, values: dict[str, str]) -> str:
    """Return `template` with each `{{key}}` replaced by the escaped value."""
    return _PLACEHOLDER.sub(
        lambda m: html.escape(values[m.group(1)], quote=True), template
    )


def page(
    name: str,
    values: dict[str, str],
    blocks: dict[str, list[dict[str, str]]] | None = None,
) -> Response:
    """Return the static page `pages/<name>.html` with each value in its place.

    Each `{{key}}` of the page gets `values[key]`, escaped with
    `html.escape(quote=True)`; `{{nonce}}` gets a new nonce. A block
    `{{#key}}...{{/key}}` is repeated once for each item of `blocks[key]`, and
    each `{{field}}` inside it gets the escaped value of that field of the
    item. A placeholder or a block with no value, or a value with no
    placeholder or block, raises ValueError.
    """
    nonce = new_nonce()
    filled = {**values, "nonce": nonce}
    text = resources.files("darzi.runs").joinpath(PAGES, f"{name}.html")
    template = text.read_text(encoding="utf-8")
    blocks = blocks or {}
    # re.split gives: text, key, inner, text, key, inner, ..., text.
    pieces = _BLOCK.split(template)
    outer, keys, inners = pieces[::3], pieces[1::3], pieces[2::3]
    if len(set(keys)) != len(keys) or set(keys) != set(blocks):
        raise ValueError(f"the page {name} and its blocks do not agree")
    if any(_BLOCK_MARK.search(piece) for piece in outer + inners):
        raise ValueError(f"the page {name} has a block that is not closed")
    _check_keys(name, outer, filled)
    body = _fill(outer[0], filled)
    for key, inner, after in zip(keys, inners, outer[1:], strict=True):
        for item in blocks[key]:
            _check_keys(name, [inner], item)
            body += _fill(inner, item)
        body += _fill(after, filled)
    return Response(200, HTML_TYPE, body.encode("utf-8"), nonce)


def json_response(status: int, data: dict[str, Any]) -> Response:
    """Return a JSON response with `data`."""
    return Response(status, JSON_TYPE, json.dumps(data).encode("utf-8"))


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("a key is in the JSON two times")
    return dict(pairs)


def strict_json(data: bytes) -> dict[str, Any]:
    """Return the JSON object of the UTF-8 bytes `data`.

    Raise ValueError when `data` is not UTF-8, not JSON, not an object, or has
    a key two times in one object.
    """
    try:
        parsed: Any = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys)
    except (UnicodeDecodeError, RecursionError) as exc:
        raise ValueError("the data is not a UTF-8 JSON object") from exc
    if not isinstance(parsed, dict):
        raise ValueError("the data is not a JSON object")
    result: dict[str, Any] = parsed  # pyright: ignore[reportUnknownVariableType]
    return result


class _DeadlineReader(io.RawIOBase):
    """The reads of one connection, each cut at the deadline of the request.

    Before each `recv`, the socket timeout becomes the time that is left (at
    most `CONNECTION_TIMEOUT`). At the deadline, a read raises TimeoutError.
    """

    def __init__(
        self, sock: socket.socket, deadline: float, clock: Callable[[], float]
    ) -> None:
        super().__init__()
        self.sock = sock
        self.deadline = deadline
        self.clock = clock

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        left = self.deadline - self.clock()
        if left <= 0:
            raise TimeoutError("the request took too long")
        self.sock.settimeout(min(CONNECTION_TIMEOUT, left))
        return self.sock.recv_into(buffer)


class LocalServer(http.server.HTTPServer):
    """An HTTP server on 127.0.0.1:`port` for one page session.

    `rp_id` is the host name that the pages have. `notice` gets a short note
    for each request that the `Host` guard refuses, for the terminal.
    `request_clock` measures the `REQUEST_LIMIT` of each request.
    `serve_until` sets `session_deadline` and `session_clock` (its own
    deadline and clock); before that, no session deadline applies.
    """

    request_clock: Callable[[], float] = staticmethod(time.monotonic)

    def __init__(
        self,
        port: int,
        rp_id: str,
        session: Session,
        notice: Callable[[str], None] = lambda _note: None,
    ) -> None:
        """Bind 127.0.0.1:`port` and listen. Raise OSError when the port is in use."""
        self.rp_id = rp_id
        self.session = session
        self.notice = notice
        self.session_deadline: float | None = None
        self.session_clock: Callable[[], float] = time.monotonic
        super().__init__((BIND, port), GuardedHandler)

    def serve_until(
        self,
        done: Callable[[], bool],
        deadline: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> bool:
        """Handle requests until `done()` is True or `clock()` reaches `deadline`.

        Return True when `done()` became True, and False at the deadline.
        Each request also stops at `deadline` (see `GuardedHandler.setup`), so
        the return is at most one `POLL` after `deadline`.
        """
        self.session_deadline = deadline
        self.session_clock = clock
        self.timeout = POLL
        while not done():
            if clock() >= deadline:
                return False
            self.handle_request()
        return True

    def session_left(self) -> float | None:
        """Return the seconds to the session deadline, or None with no deadline."""
        if self.session_deadline is None:
            return None
        return self.session_deadline - self.session_clock()


class GuardedHandler(http.server.BaseHTTPRequestHandler):
    """The request handler: the guards, then the route of the session."""

    timeout = CONNECTION_TIMEOUT
    server_version = "darzi"
    sys_version = ""
    protocol_version = "HTTP/1.0"
    # The end of the time of this request, set in setup(): `REQUEST_LIMIT`
    # after the accept, or the session deadline when that is sooner.
    deadline: float = 0.0

    @property
    def local(self) -> LocalServer:
        """Return the server of this handler."""
        return cast(LocalServer, self.server)

    def setup(self) -> None:
        """Set up the connection; each read stops at the request deadline.

        The request deadline is `REQUEST_LIMIT` after the accept, or the
        session deadline when that is sooner. The time left in the session is
        measured with the session clock and added to the request clock, so
        the two clocks can differ.
        """
        super().setup()
        clock = self.local.request_clock
        limit = REQUEST_LIMIT
        left = self.local.session_left()
        if left is not None:
            limit = min(limit, left)
        self.deadline = clock() + limit
        raw = _DeadlineReader(self.connection, self.deadline, clock)
        self.rfile = io.BufferedReader(raw)

    def log_message(self, format: str, *args: Any) -> None:
        """Write nothing: no request data goes to a log (design 5.6)."""

    def send_error(
        self, code: int, message: str | None = None, explain: str | None = None
    ) -> None:
        """Send a fixed short text for `code`, with no detail from the request."""
        self.close_connection = True
        self._send(Response(code, TEXT_TYPE, FIXED.get(code, "Error.").encode()))

    def _send(self, response: Response) -> None:
        nonce = response.nonce or new_nonce()
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        self.send_header("Content-Security-Policy", csp(nonce))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(response.body)

    def _one(self, name: str) -> str | None:
        values = self.headers.get_all(name) or []
        return values[0] if len(values) == 1 else None

    def _guard(self) -> int:
        """Return 0 when the client and the `Host` header pass, else the status."""
        if self.client_address[0] != LOOPBACK:
            return 403
        host = self._one("Host")
        if host != self.local.rp_id:
            shown = "".join(c if c.isprintable() else "?" for c in (host or ""))[:100]
            self.local.notice(
                f"Refused a request: Host {shown!r} is not {self.local.rp_id}."
            )
            return 403
        return 0

    def do_GET(self) -> None:
        """Answer a GET after the guards."""
        status = self._guard()
        if status:
            self.send_error(status)
            return
        response = self.local.session.get(self.path)
        if response is None:
            self.send_error(404)
            return
        self._send(response)

    def do_POST(self) -> None:
        """Answer a POST after the guards and the checks of the body."""
        status = self._guard()
        if not status and self._one("Origin") != f"https://{self.local.rp_id}":
            status = 403
        body: dict[str, Any] | None = None
        if not status:
            body = self._body()
            status = 400 if body is None else 0
        if status or body is None:
            self.send_error(status or 400)
            self._drain()
            return
        left = self.local.session_left()
        if left is not None and left <= 0:
            # The body was complete after the session deadline: no route runs.
            self.send_error(408)
            return
        response = self.local.session.post(self.path, body)
        if response is None:
            self.send_error(404)
            return
        self._send(response)

    def _drain(self) -> None:
        """Close the send side, then read and drop the rest of the request.

        A close with unread data gives the client a reset (RST) in place of
        the reply. The drain stops at the end of the data, after `MAX_DRAIN`
        bytes, after `DRAIN_TIMEOUT` seconds, or at the request deadline.
        """
        sock = self.connection
        try:
            self.wfile.flush()
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            return
        clock = self.local.request_clock
        end = min(clock() + DRAIN_TIMEOUT, self.deadline)
        total = 0
        try:
            while total < MAX_DRAIN:
                left = end - clock()
                if left <= 0:
                    return
                sock.settimeout(left)
                chunk = sock.recv(65536)
                if not chunk:
                    return
                total += len(chunk)
        except OSError:
            return

    def _body(self) -> dict[str, Any] | None:
        """Return the JSON object of the body, or None when a check fails."""
        if self._one("Content-Type") != JSON_TYPE:
            return None
        if self.headers.get_all("Transfer-Encoding"):
            return None
        length = self._one("Content-Length")
        if length is None or not length.isascii() or not length.isdigit():
            return None
        size = int(length)
        if size > MAX_BODY:
            return None
        try:
            data = self.rfile.read(size)
        except OSError:
            return None
        if len(data) != size:
            return None
        try:
            return strict_json(data)
        except ValueError:
            return None
