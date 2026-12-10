"""Test helpers for the approval server: a data root, a fake clock, a phone.

The data root is a temporary copy of tests/data with a test key, the
`[approval.passkey]` table, the passkey line in `allowed_signers` and the
credential id of a software passkey (tests/passkey_fakes.py). No test reads a
file in the home folder of the user, and no test connects a socket: the web
requests go through tests/web_client.py, and each control exchange goes
through a `socket.socketpair()`.
"""

from __future__ import annotations

import datetime as dt
import html
import re
import shutil
import socket
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from darzi.cli import main
from darzi.runs.approve_lock import MAX_REPLY, lock_path, read_message, send_message
from darzi.runs.approve_server import ApprovalServer
from darzi.runs.passkey import allowed_signers_line, b64url

from .conftest import DATA
from .passkey_fakes import RP_ID, SoftPasskey
from .signing_root import NAMESPACE, SIGNER, setup_signing, signed_copy
from .web_client import Reply, page_values, request

DAY = dt.date(2026, 11, 17)
RUN = "2026-11-17-acme-product-designer"
RUN2 = "2026-11-17-acme-design-technologist"
_SECTION = re.compile(
    r'<section class="target" data-n="([0-9]+)" data-challenge="([^"]*)" '
    r'data-state="([^"]*)">'
)


class Clock:
    """A fake clock: it moves only when the test moves it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def free_port() -> int:
    """Return a port of 127.0.0.1 that is free now (bind, read, close)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
    return port


def add_passkey(
    root: Path, pk: SoftPasskey, *, line: bool = True, credential: bool = True
) -> None:
    """Add [approval.passkey], the passkey line and the credential id to `root`."""
    text = f'\n[approval.passkey]\nrp_id = "{RP_ID}"\nport = {free_port()}\n'
    if credential:
        text += f'credential_id = "{b64url(pk.credential_id)}"\n'
    with (root / "facts.toml").open("a", encoding="utf-8") as f:
        f.write(text)
    if line:
        entry = allowed_signers_line(SIGNER, NAMESPACE, pk.point(), RP_ID)
        with (root / "allowed_signers").open("a", encoding="utf-8") as f:
            f.write(entry + "\n")


def make_run(root: Path, name: str = RUN) -> Path:
    """Make a run folder whose `facts check` has no error; return it."""
    run = root / "applications" / name
    selection = root / "selections" / "ux.yaml"
    assert main(["export", str(selection), "--run", str(run), "--repo", str(root)]) == 0
    shutil.copy(run / "base.json", run / "tailored.json")
    (run / "cover_letter.md").write_text("Dear team,\nI design forms.\n", "utf-8")
    (run / "run.yaml").write_text(
        "schema_version: 1\ncompany: Acme\nrole: Product Designer\n"
        "created: '2026-11-17'\ntype: ux\nstatus: new\n",
        "utf-8",
    )
    return run


def run_root(tmp_path: Path, pk: SoftPasskey) -> Path:
    """A signed data root with one run and the passkey of `pk`."""
    root = signed_copy(tmp_path)
    make_run(root)
    add_passkey(root, pk)
    return root


def selection_root(tmp_path: Path, pk: SoftPasskey) -> Path:
    """A data root with no approval yet and the passkey of `pk`."""
    root = tmp_path / "root"
    shutil.copytree(DATA, root)
    setup_signing(root, tmp_path / "keys")
    add_passkey(root, pk)
    return root


def files(root: Path) -> dict[str, bytes]:
    """Return each file of `root` with its bytes."""
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


@contextmanager
def started(
    root: Path, clock: Clock, wall: Clock | None = None
) -> Generator[ApprovalServer]:
    """Start an approval server in this process; close it at the end.

    `clock` is the fake monotonic clock and `wall` the fake wall clock (a
    frozen one when the test gives none).
    """
    server = ApprovalServer.start(
        root, clock, lambda: DAY, Clock() if wall is None else wall
    )
    try:
        yield server
    finally:
        server.close()
        lock_path(root).unlink(missing_ok=True)


def pair(server: ApprovalServer) -> socket.socket:
    """Return our end of a socket pair whose other end the server answers."""
    ours, theirs = socket.socketpair()
    thread = threading.Thread(target=server.handle_control, args=(theirs,))
    thread.daemon = True
    thread.start()
    return ours


def control(server: ApprovalServer, message: Any) -> dict[str, Any]:
    """Send one control message to `server`; return its reply."""
    ours = pair(server)
    try:
        send_message(ours, message)
        ours.shutdown(socket.SHUT_WR)
        return read_message(ours, MAX_REPLY, 30.0, lambda: 0.0)
    finally:
        ours.close()


def ask(server: ApprovalServer, *targets: Path) -> dict[str, Any]:
    """Ask `server` for a request for `targets`; return its reply."""
    return control(server, {"targets": [str(t) for t in targets]})


@dataclass(frozen=True)
class Page:
    """The approve page: its reply, its values and the data of each target."""

    reply: Reply
    values: dict[str, str]
    targets: list[tuple[str, str]]  # (challenge, state) of each target


def open_page(server: ApprovalServer, request_id: str) -> Page:
    """GET the approve page of `request_id`."""
    reply = request(server.web, "GET", f"/approve/{request_id}")
    targets = [
        (html.unescape(c), html.unescape(s))
        for _, c, s in _SECTION.findall(reply.text())
    ]
    return Page(reply, page_values(reply), targets)


def tap(
    server: ApprovalServer,
    pk: SoftPasskey,
    request_id: str,
    n: int,
    page: Page,
    **kwargs: Any,
) -> Reply:
    """Sign target `n` of the page with `pk` and POST it, as the phone does."""
    options = dict(kwargs)
    token = options.pop("token", page.values["token"])
    raw_id = options.pop("raw_id", None)
    if "challenge" not in options:
        options["challenge"] = page.targets[n][0]
    body: dict[str, Any] = {"token": token, **pk.get_body(b"", NAMESPACE, **options)}
    if raw_id is not None:
        body["rawId"] = b64url(raw_id)
    if token is None:
        del body["token"]
    return request(server.web, "POST", f"/approve/{request_id}/{n}", body=body)
