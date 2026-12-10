"""The local passkey server: the guards, the headers and the pages (W-17.3).

The server binds 127.0.0.1 on a free port; no test connects a socket (see
tests/web_client.py).
"""

from __future__ import annotations

import inspect
import io
import re
import socket
import threading
from collections.abc import Iterator
from importlib import resources
from typing import Any, cast

import pytest

from darzi.runs import localweb
from darzi.runs.enroll import EnrollSession
from darzi.runs.localweb import (
    BIND,
    CONNECTION_TIMEOUT,
    DRAIN_TIMEOUT,
    MAX_BODY,
    MAX_DRAIN,
    POLL,
    REQUEST_LIMIT,
    LocalServer,
    Response,
    json_response,
    new_token,
    page,
    same_token,
    strict_json,
)

from .passkey_fakes import ORIGIN, RP_ID
from .web_client import LOOPBACK_CLIENT, page_values, parse, raw_exchange, request


class EchoSession:
    """A session with one page and one POST route that returns the body."""

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []

    def get(self, path: str) -> Response | None:
        if path != "/page":
            return None
        return Response(200, "text/plain; charset=utf-8", b"page")

    def post(self, path: str, body: dict[str, Any]) -> Response | None:
        if path != "/post":
            return None
        self.posts.append(body)
        return json_response(200, {"ok": True})


@pytest.fixture
def echo() -> EchoSession:
    return EchoSession()


@pytest.fixture
def notes() -> list[str]:
    return []


@pytest.fixture
def server(echo: EchoSession, notes: list[str]) -> Iterator[LocalServer]:
    srv = LocalServer(0, RP_ID, echo, notes.append)
    yield srv
    srv.server_close()


# --- The bind address ---------------------------------------------------------


def test_the_server_binds_127_0_0_1_only(server: LocalServer) -> None:
    assert BIND == "127.0.0.1"
    assert server.server_address[0] == "127.0.0.1"
    params = list(inspect.signature(LocalServer.__init__).parameters)
    assert params == ["self", "port", "rp_id", "session", "notice"]


def test_a_port_in_use_raises_oserror(server: LocalServer, echo: EchoSession) -> None:
    port = server.server_address[1]
    with pytest.raises(OSError):
        LocalServer(port, RP_ID, echo)


# --- GET ----------------------------------------------------------------------


def test_a_good_get(server: LocalServer) -> None:
    reply = request(server, "GET", "/page")
    assert reply.status == 200 and reply.body == b"page"


def test_each_response_has_the_security_headers(server: LocalServer) -> None:
    for reply in (
        request(server, "GET", "/page"),
        request(server, "GET", "/nothing"),
        request(server, "GET", "/page", host="other.example.com"),
    ):
        policy = reply.header("Content-Security-Policy")
        assert re.fullmatch(
            r"default-src 'none'; script-src 'nonce-[A-Za-z0-9_-]{24}'; "
            r"style-src 'nonce-[A-Za-z0-9_-]{24}'; connect-src 'self'; "
            r"base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            policy,
        )
        assert reply.header("Cache-Control") == "no-store"
        assert reply.header("Referrer-Policy") == "no-referrer"
        assert reply.header("X-Content-Type-Options") == "nosniff"
        assert reply.header("Server") == "darzi"


def test_a_wrong_host_is_refused(server: LocalServer, notes: list[str]) -> None:
    for host in (
        "other.example.com",
        f"{RP_ID}:443",
        "127.0.0.1:8765",
        "APPROVE.example.com",
    ):
        reply = request(server, "GET", "/page", host=host)
        assert reply.status == 403
        assert reply.body == b"Forbidden."
    assert notes[-1] == f"Refused a request: Host 'APPROVE.example.com' is not {RP_ID}."


def test_no_host_or_two_hosts_are_refused(server: LocalServer) -> None:
    assert request(server, "GET", "/page", host=None).status == 403
    two = request(server, "GET", "/page", extra=[("Host", RP_ID)])
    assert two.status == 403


def test_the_host_note_shows_no_control_character(
    server: LocalServer, notes: list[str]
) -> None:
    request(server, "GET", "/page", host="a\x1b[31mb")
    assert "\x1b" not in notes[-1]


@pytest.mark.parametrize("address", ["10.0.0.5", "192.0.2.1", "::1", "127.0.0.2"])
def test_a_client_other_than_127_0_0_1_is_refused(
    server: LocalServer, address: str
) -> None:
    reply = request(server, "GET", "/page", client=(address, 50000))
    assert reply.status == 403


def test_an_unknown_route_is_404(server: LocalServer) -> None:
    assert request(server, "GET", "/").status == 404
    assert request(server, "GET", "/page?x=1").status == 404
    assert request(server, "GET", f"https://{RP_ID}/page").status == 404
    assert request(server, "POST", "/nothing", body={"a": 1}).status == 404


def test_a_refusal_has_no_detail_from_the_request(server: LocalServer) -> None:
    reply = request(server, "GET", "/<script>alert(1)</script>")
    assert reply.status == 404 and reply.body == b"Not found."
    # A request line that does not parse gets only the fixed text (no headers:
    # the request has no HTTP version to answer in).
    raw = raw_exchange(server, b"GET /<b>x</b> HTTP/9.9 extra\r\n\r\n")
    assert raw == b"Bad request."
    raw = raw_exchange(server, b"GET /<b>x</b> HTTP/9.9\r\n\r\n")
    assert raw == b"Error."
    put = request(server, "PUT", "/<i>x</i>")
    assert put.status == 501 and b"<i>" not in put.body


# --- POST ---------------------------------------------------------------------


def test_a_good_post(server: LocalServer, echo: EchoSession) -> None:
    reply = request(server, "POST", "/post", body={"a": 1})
    assert reply.status == 200 and reply.json() == {"ok": True}
    assert echo.posts == [{"a": 1}]


@pytest.mark.parametrize(
    "origin",
    [
        None,
        "null",
        "https://other.example.com",
        f"https://{RP_ID}:443",
        f"http://{RP_ID}",
        f"https://{RP_ID}/",
        "HTTPS://APPROVE.EXAMPLE.COM",
    ],
)
def test_a_post_without_the_origin_is_refused(
    server: LocalServer, echo: EchoSession, origin: str | None
) -> None:
    reply = request(server, "POST", "/post", body={"a": 1}, origin=origin)
    assert reply.status == 403
    assert echo.posts == []


def test_two_origins_are_refused(server: LocalServer, echo: EchoSession) -> None:
    reply = request(server, "POST", "/post", body={"a": 1}, extra=[("Origin", ORIGIN)])
    assert reply.status == 403 and echo.posts == []


def test_a_post_with_a_wrong_host_is_refused(
    server: LocalServer, echo: EchoSession
) -> None:
    reply = request(server, "POST", "/post", body={"a": 1}, host="other.example.com")
    assert reply.status == 403 and echo.posts == []


@pytest.mark.parametrize(
    ("kwargs"),
    [
        {"content_type": None},
        {"content_type": "text/plain"},
        {"content_type": "application/x-www-form-urlencoded"},
        {"content_type": "multipart/form-data"},
        {"length": "abc"},
        {"length": "-1"},
        {"length": "+5"},
        {"length": str(MAX_BODY + 1)},
        {"data": b'{"a": 1, "a": 2}', "body": None},
        {"data": b"[1, 2]", "body": None},
        {"data": b"not json", "body": None},
        {"data": b'{"a": "\xff"}', "body": None},
        {"data": b"", "body": None},
        {"extra": [("Transfer-Encoding", "chunked")]},
        {"extra": [("Content-Length", "8")]},
    ],
)
def test_a_bad_body_is_refused(
    server: LocalServer, echo: EchoSession, kwargs: dict[str, Any]
) -> None:
    args: dict[str, Any] = {"body": {"a": 1}, **kwargs}
    reply = request(server, "POST", "/post", **args)
    assert reply.status == 400
    assert reply.body == b"Bad request."
    assert echo.posts == []


def test_no_content_length_is_refused(server: LocalServer, echo: EchoSession) -> None:
    raw = (
        f"POST /post HTTP/1.1\r\nHost: {RP_ID}\r\nOrigin: {ORIGIN}\r\n"
        "Content-Type: application/json\r\n\r\n{}"
    ).encode()
    assert parse(raw_exchange(server, raw)).status == 400
    assert echo.posts == []


def test_a_body_over_64_kib_is_refused(server: LocalServer, echo: EchoSession) -> None:
    big = {"a": "x" * MAX_BODY}
    assert request(server, "POST", "/post", body=big).status == 400
    assert echo.posts == []
    near = {"a": "x" * (MAX_BODY - 20)}
    assert request(server, "POST", "/post", body=near).status == 200


@pytest.mark.parametrize(
    ("origin", "status"), [(ORIGIN, 400), (None, 403), ("https://evil.example", 403)]
)
def test_a_refused_large_body_gets_its_reply_not_a_reset(
    server: LocalServer, echo: EchoSession, origin: str | None, status: int
) -> None:
    # The server refuses before it reads the body, then reads and drops the
    # rest, so the client gets the reply with Connection: close.
    big = {"a": "x" * (4 * MAX_BODY)}
    reply = request(server, "POST", "/post", body=big, origin=origin)
    assert reply.status == status
    assert reply.header("Connection") == "close"
    assert echo.posts == []


def test_the_drain_limits() -> None:
    assert MAX_DRAIN >= 4 * MAX_BODY + 1024
    assert 0 < DRAIN_TIMEOUT < REQUEST_LIMIT


def test_a_short_body_is_refused(server: LocalServer, echo: EchoSession) -> None:
    reply = request(server, "POST", "/post", data=b"{}", length="10", body=None)
    assert reply.status == 400 and echo.posts == []


# --- The request deadline -----------------------------------------------------


class FakeClock:
    """A clock that gives each value of `times` once, then the last one."""

    def __init__(self, *times: float) -> None:
        self.times = list(times)

    def __call__(self) -> float:
        return self.times.pop(0) if len(self.times) > 1 else self.times[0]


class FakeSocket:
    """A socket that records each timeout and gives `data` to each read."""

    def __init__(self, data: bytes = b"x") -> None:
        self.data = data
        self.timeouts: list[float] = []

    def settimeout(self, value: float) -> None:
        self.timeouts.append(value)

    def recv_into(self, buffer: Any) -> int:
        buffer[: len(self.data)] = self.data
        return len(self.data)


def test_each_read_waits_at_most_the_time_left() -> None:
    sock = FakeSocket()
    reader = localweb._DeadlineReader(  # pyright: ignore[reportPrivateUsage]
        cast(socket.socket, sock), 30.0, FakeClock(0.0, 25.0, 29.5, 30.0)
    )
    buffer = bytearray(8)
    assert reader.readinto(buffer) == 1
    assert reader.readinto(buffer) == 1
    assert reader.readinto(buffer) == 1
    assert sock.timeouts == [CONNECTION_TIMEOUT, 5.0, 0.5]
    with pytest.raises(TimeoutError):
        reader.readinto(buffer)
    assert len(sock.timeouts) == 3


def test_a_slow_request_ends_at_the_request_deadline(
    server: LocalServer, echo: EchoSession
) -> None:
    # The client sends a part of the request and then nothing. The first read
    # is at 0 s, the next one after the limit: the server closes the
    # connection with no reply and no route runs. No real wait.
    clock = FakeClock(0.0, 0.0, REQUEST_LIMIT + 1)
    server.request_clock = clock
    ours, theirs = socket.socketpair()
    ours.sendall(f"POST /post HTTP/1.1\r\nHost: {RP_ID}\r\nOrig".encode())

    def handle() -> None:
        try:
            server.finish_request(theirs, LOOPBACK_CLIENT)
        finally:
            server.shutdown_request(theirs)

    handler = threading.Thread(target=handle)
    handler.start()
    ours.settimeout(10)
    received = ours.recv(65536)
    handler.join(10)
    ours.close()
    assert not handler.is_alive()
    assert received == b""
    assert echo.posts == []
    assert clock.times == [REQUEST_LIMIT + 1]


def test_the_request_deadline_starts_at_the_accept(
    server: LocalServer, echo: EchoSession
) -> None:
    # A request that is complete before the limit is answered.
    server.request_clock = FakeClock(100.0, 100.0 + REQUEST_LIMIT - 1)
    assert request(server, "POST", "/post", body={"a": 1}).status == 200
    assert echo.posts == [{"a": 1}]


# --- The session deadline -----------------------------------------------------


def _partial_request(server: LocalServer) -> tuple[bytes, bool]:
    """Send a part of a POST and then nothing; return (the reply, alive)."""
    ours, theirs = socket.socketpair()
    ours.sendall(f"POST /post HTTP/1.1\r\nHost: {RP_ID}\r\nOrig".encode())

    def handle() -> None:
        try:
            server.finish_request(theirs, LOOPBACK_CLIENT)
        finally:
            server.shutdown_request(theirs)

    handler = threading.Thread(target=handle)
    handler.start()
    ours.settimeout(10)
    received = ours.recv(65536)
    handler.join(5)
    ours.close()
    return received, handler.is_alive()


def test_a_request_near_the_session_deadline_is_cut_at_it(
    server: LocalServer, echo: EchoSession
) -> None:
    # The session clock and the request clock differ by 1000 s. The request
    # starts 1 s before the session deadline: its reads stop at the session
    # deadline, not `REQUEST_LIMIT` later. No real wait.
    server.session_deadline = 1003.0
    server.session_clock = FakeClock(1002.0)
    clock = FakeClock(2.0, 2.0, 3.0)
    server.request_clock = clock
    received, alive = _partial_request(server)
    assert not alive
    assert received == b""
    assert echo.posts == []
    assert clock.times == [3.0]


def test_a_post_complete_after_the_session_deadline_is_not_routed(
    server: LocalServer, echo: EchoSession
) -> None:
    # At the accept 1 s is left; when the body is complete, the time is over.
    server.session_deadline = 10.0
    server.session_clock = FakeClock(9.0, 10.5)
    server.request_clock = FakeClock(0.0)
    reply = request(server, "POST", "/post", body={"a": 1})
    assert reply.status == 408
    assert reply.body == b"Request timeout."
    assert reply.header("Connection") == "close"
    assert echo.posts == []


def test_a_post_complete_before_the_session_deadline_is_routed(
    server: LocalServer, echo: EchoSession
) -> None:
    server.session_deadline = 10.0
    server.session_clock = FakeClock(9.0, 9.5)
    server.request_clock = FakeClock(0.0)
    assert request(server, "POST", "/post", body={"a": 1}).status == 200
    assert echo.posts == [{"a": 1}]


class DripSocket:
    """A client that sends the start of a POST, then one byte for each read."""

    def __init__(self) -> None:
        self.data = bytearray(
            f"POST /post HTTP/1.1\r\nHost: {RP_ID}\r\nX-Slow: ".encode()
        )

    def settimeout(self, value: float) -> None:
        pass

    def makefile(self, mode: str, size: int = -1) -> io.BytesIO:
        return io.BytesIO()

    def recv_into(self, buffer: Any) -> int:
        chunk = bytes(self.data[:1]) or b"a"
        del self.data[:1]
        buffer[:1] = chunk
        return 1

    def sendall(self, data: bytes) -> None:
        pass


def test_serve_until_returns_by_the_session_deadline_plus_one_poll(
    server: LocalServer, echo: EchoSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A slow client connects 1 s before the session deadline and sends one
    # byte for each read; each clock call is 0.1 s. Without the session
    # deadline the request would run to `REQUEST_LIMIT`.
    now = [1.9]

    def clock() -> float:
        now[0] += 0.1
        return now[0]

    accepted: list[float] = []

    def handle_request() -> None:
        if not accepted:
            accepted.append(now[0])
            server.finish_request(cast(socket.socket, DripSocket()), LOOPBACK_CLIENT)
        else:
            now[0] += POLL

    server.request_clock = clock
    monkeypatch.setattr(server, "handle_request", handle_request)
    assert server.serve_until(lambda: False, 3.0, clock) is False
    assert accepted == [pytest.approx(2.0)]
    assert now[0] <= 3.0 + POLL
    assert echo.posts == []


# --- The serve loop -----------------------------------------------------------


def test_serve_until_stops_at_the_deadline(server: LocalServer) -> None:
    times = iter([5.0, 10.0])
    assert server.serve_until(lambda: False, 10.0, lambda: next(times)) is False


def test_serve_until_stops_when_done(server: LocalServer) -> None:
    assert server.serve_until(lambda: True, 0.0, lambda: 99.0) is True


def test_serve_until_handles_a_request_each_turn(
    server: LocalServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[float] = []
    monkeypatch.setattr(
        server, "handle_request", lambda: calls.append(server.timeout or 0)
    )
    times = iter([0.0, 1.0, 2.0, 3.0])
    assert server.serve_until(lambda: False, 3.0, lambda: next(times)) is False
    assert calls == [1.0, 1.0, 1.0]


def test_the_server_writes_no_log(
    server: LocalServer, capsys: pytest.CaptureFixture[str]
) -> None:
    request(server, "GET", "/page")
    request(server, "GET", "/nothing")
    request(server, "POST", "/post", body={"a": "private text"})
    raw_exchange(server, b"garbage\r\n\r\n")
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


# --- The helpers --------------------------------------------------------------


def test_tokens() -> None:
    token = new_token()
    assert len(token) == 22 and token != new_token()
    assert same_token(token, token)
    assert not same_token(token + "x", token)
    assert not same_token(None, token)
    assert not same_token(1, token)


def test_strict_json() -> None:
    assert strict_json(b'{"a": {"b": 1}}') == {"a": {"b": 1}}
    for data in (b'{"a": {"b": 1, "b": 2}}', b"1", b"\xff", b"{"):
        with pytest.raises(ValueError):
            strict_json(data)


def test_page_escapes_each_value() -> None:
    response = page(
        "enroll",
        {"rp_id": '"><script>x</script>', "challenge": "a&b", "token": "t'"},
    )
    text = response.body.decode()
    assert "<script>x" not in text
    assert "&quot;&gt;&lt;script&gt;x&lt;/script&gt;" in text
    assert "a&amp;b" in text and "t&#x27;" in text


def test_page_refuses_a_missing_or_an_extra_value() -> None:
    with pytest.raises(ValueError):
        page("enroll", {"rp_id": RP_ID, "challenge": "c"})
    with pytest.raises(ValueError):
        page("enroll", {"rp_id": RP_ID, "challenge": "c", "token": "t", "x": "y"})


# --- The pages ----------------------------------------------------------------

PAGE_NAMES = ("enroll", "test")


@pytest.mark.parametrize("name", PAGE_NAMES)
def test_each_page_is_static_and_has_no_external_url(name: str) -> None:
    text = (
        resources.files("darzi.runs")
        .joinpath("pages", f"{name}.html")
        .read_text(encoding="utf-8")
    )
    assert not re.search(r"""(src|href|action)\s*=""", text)
    assert "http://" not in text and "https://" not in text
    for word in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
    ):
        assert word not in text, word
    # Each value of the server goes into an attribute, never into the script.
    script = text.split("<script", 1)[1]
    assert "{{" not in script.split(">", 1)[1]


def test_the_enroll_page_has_the_nonce_of_its_header() -> None:
    srv = LocalServer(0, RP_ID, EnrollSession(RP_ID, "owner", "darzi-approval"))
    try:
        reply = request(srv, "GET", "/enroll")
    finally:
        srv.server_close()
    assert reply.status == 200
    nonce = re.search(r"'nonce-([^']+)'", reply.header("Content-Security-Policy"))
    assert nonce is not None
    text = reply.text()
    assert text.count(f'nonce="{nonce.group(1)}"') == 2
    assert page_values(reply)["rp-id"] == RP_ID
    # A new page gets a new nonce.
    assert page("enroll", {"rp_id": RP_ID, "challenge": "c", "token": "t"}).nonce != (
        nonce.group(1)
    )


def test_the_module_reads_no_environment() -> None:
    text = inspect.getsource(localweb)
    for word in ("os.environ", "getenv", "0.0.0.0", "SO_REUSEPORT"):
        assert word not in text, word
