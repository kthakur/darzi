"""The approval server of `facts approve --request` (design 2026-12-05, 5.5, 5.6).

`facts approve --request PATH ...` sends only the target paths to this
server through the control socket (`darzi.runs.approve_lock`). For each target
the server runs the same checks as `facts approve` (`prepare_run()`,
`prepare_selection()`), and computes from the files: the content hash, the
review text, the record bytes (`record_bytes()` with the date of the request)
and the WebAuthn challenge. It never takes a record, a hash or a text from the
control message. If one target fails a check, it makes no request and returns
each reason. Else it keeps a pending request in memory, with a random id (128
bits) and an expiry of 30 minutes, and returns the id.

The owner opens `https://<rp_id>/approve/<id>` on the phone. The page shows each
target: company and role from `run.yaml` (not signed), the review text, the
first 12 characters of the content hash, and a button. One tap gives one
passkey prompt for the challenge of one target. The server then checks, in
this order: the guards of `localweb` (127.0.0.1, `Host`, `Origin`, the JSON
body); the request exists and is not expired; the page token is a token of
this request; the target is open, and the server marks it used now (also a
failed attempt uses it); `rawId` is the `credential_id`; the content hash read
again from the files is the hash of the request. Then
`record_and_sign_passkey()` checks the assertion (with the UV rule), writes the
pair and runs `verify_approval()`.

The server listens on 127.0.0.1 only and writes no log. It stops when no
request is open for 30 minutes, or when its lock file or its control socket is
gone. It runs as a background process: `python -m darzi.runs.approve_server`,
which is not a `facts` command.
"""

from __future__ import annotations

import argparse
import datetime as dt
import errno
import hmac
import json
import os
import re
import secrets
import select
import selectors
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import Any

from darzi.config import Approval, load_config
from darzi.facts.repo import InputError
from darzi.paths import is_file
from darzi.runs.approve import (
    CheckFailed,
    Prepared,
    current_digest,
    passkey_blob,
    prepare_run,
    prepare_selection,
    record_and_sign_passkey,
    safe,
)
from darzi.runs.approve_lock import (
    MAX_MESSAGE,
    MAX_REPLY,
    LockInfo,
    ServerLock,
    connect_control,
    is_held,
    make_control,
    read_info,
    read_message,
    remove_control,
    send_message,
    take_lock,
)
from darzi.runs.localweb import (
    TEXT_TYPE,
    LocalServer,
    Response,
    json_response,
    new_token,
    page,
    same_token,
)
from darzi.runs.passkey import Assertion, b64url_decode, challenge
from darzi.runs.runs import RUN_YAML, load_meta
from darzi.runs.signing import (
    record_bytes,
    settings_problem,
    target_problem,
    verify_approval,
)

# The life of a request, and the idle time after which the server stops, in
# seconds. Constants, never settings.
REQUEST_TTL = 30 * 60
IDLE = 30 * 60
# The most targets in one request, and the page tokens kept for one request.
MAX_TARGETS = 50
MAX_TOKENS = 20
# The time of one control exchange on the server, in seconds.
CONTROL_TIMEOUT = 5.0
# `--request`: the wait for a server that starts or answers, and the wait for
# the reply (the checks of each target run before the reply), in seconds.
START_WAIT = 5.0
REPLY_WAIT = 60.0
RETRY = 0.1
APPROVE_PATH = "/approve/"
_ID = r"[A-Za-z0-9_-]{22}"
ID = re.compile(_ID)
GET_PATH = re.compile(rf"/approve/({_ID})")
POST_PATH = re.compile(rf"/approve/({_ID})/([0-9]{{1,3}})")
POST_KEYS = frozenset(
    ("token", "rawId", "authenticatorData", "clientDataJSON", "signature")
)
OPEN, USED, APPROVED, REFUSED = "open", "used", "approved", "refused"
NOT_FOUND = "Not found. The link is wrong or expired. Ask for a new link."
USED_TEXT = "This target was used already. Ask for a new link."
CHANGED = "the {kind} changed after the request; ask for a new link"
NOT_KNOWN = "-"


class StartError(Exception):
    """The approval server cannot start. `busy` is True when another one runs."""

    def __init__(self, message: str, busy: bool = False) -> None:
        """Keep the message and whether another server holds the lock."""
        super().__init__(message)
        self.busy = busy


@dataclass
class PendingTarget:
    """One target of a pending request, with all that the server computed."""

    kind: str
    path: Path
    target: str
    record: Path
    data: bytes
    digest: str
    text: str
    company: str
    role: str
    challenge: str
    state: str = OPEN
    result: str = ""


@dataclass
class PendingRequest:
    """A pending request: its id, its expiry, its targets and page tokens.

    `expires` is on the monotonic clock and `wall_expires` on the wall clock.
    The request expires when either clock reaches its expiry: the monotonic
    clock can stop while the computer sleeps, and the wall clock can go back.
    """

    id: str
    created: float
    expires: float
    wall_expires: float
    credential_id: str
    targets: list[PendingTarget]
    tokens: list[str] = field(default_factory=lambda: [])

    def expired(self, now: float, wall_now: float) -> bool:
        """Return True when either clock reached the expiry."""
        return now >= self.expires or wall_now >= self.wall_expires

    def is_open(self, now: float, wall_now: float) -> bool:
        """Return True when the request is not expired and has an open target."""
        return not self.expired(now, wall_now) and any(
            t.state == OPEN for t in self.targets
        )


def _shown(value: Any) -> str:
    """Return a value of `run.yaml` as one line of visible text, or "-"."""
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return NOT_KNOWN
    text = " ".join(safe(str(value)).split())
    return text[:200] or NOT_KNOWN


def company_and_role(run_dir: Path) -> tuple[str, str]:
    """Return company and role from `run.yaml` of `run_dir`, for the page only.

    They are not signed. A missing or bad `run.yaml` gives "-" for each.
    """
    try:
        meta = load_meta(run_dir) if is_file(run_dir / RUN_YAML) else {}
    except (InputError, OSError):
        return NOT_KNOWN, NOT_KNOWN
    return _shown(meta.get("company")), _shown(meta.get("role"))


class ApprovalState:
    """The pending requests in memory, and the routes of the approve page.

    `clock` gives the monotonic time and `wall` the wall-clock time, in
    seconds (fake clocks in the tests). The expiry of a request and the idle
    stop hold against both clocks: the first clock that says the time is over
    wins. `today` gives the date of a new record. `rp_id` and `port` are the
    settings with which the server started.
    """

    def __init__(
        self,
        repo: Path,
        rp_id: str,
        port: int,
        clock: Callable[[], float] = time.monotonic,
        today: Callable[[], dt.date] = dt.date.today,
        wall: Callable[[], float] = time.time,
    ) -> None:
        """Make an empty state; the idle time starts now."""
        self.repo = repo
        self.rp_id = rp_id
        self.port = port
        self.clock = clock
        self.wall = wall
        self.today = today
        self.requests: dict[str, PendingRequest] = {}
        self.last_open = clock()
        self.wall_last_open = wall()

    # --- Time -------------------------------------------------------------

    def prune(self) -> None:
        """Remove each expired request, and note the time of the last open one."""
        now = self.clock()
        wall_now = self.wall()
        for key, req in list(self.requests.items()):
            if req.expired(now, wall_now):
                if any(t.state == OPEN for t in req.targets):
                    # The request was open until it expired. One clock can
                    # pass the expiry before the other: never note a time
                    # after now.
                    self.last_open = max(self.last_open, min(req.expires, now))
                    self.wall_last_open = max(
                        self.wall_last_open, min(req.wall_expires, wall_now)
                    )
                del self.requests[key]
            elif req.is_open(now, wall_now):
                self.last_open = now
                self.wall_last_open = wall_now

    def idle(self) -> bool:
        """Return True when either clock says no request was open for `IDLE`."""
        self.prune()
        return (
            self.clock() - self.last_open >= IDLE
            or self.wall() - self.wall_last_open >= IDLE
        )

    # --- A new request ----------------------------------------------------

    def _settings(self) -> tuple[Approval, str]:
        """Return the `[approval]` settings and the credential id, read now.

        Raise InputError when the passkey path is off, its settings differ
        from those of this server, or a check of the settings fails.
        """
        config = load_config(self.repo)
        passkey = config.passkey
        if passkey is None:
            raise InputError("the passkey path is off: facts.toml has no passkey")
        if passkey.rp_id != self.rp_id or passkey.port != self.port:
            raise InputError(
                "the [approval.passkey] settings changed after the approval server "
                f"started. Wait 30 minutes, or stop the process {os.getpid()}"
            )
        if passkey.credential_id is None:
            raise InputError(
                "[approval.passkey] has no credential_id: run facts passkey enroll"
            )
        settings = config.approval
        problem = settings_problem(self.repo, settings)
        if problem:
            raise InputError(problem)
        passkey_blob(self.repo, settings, self.rp_id)
        return settings, passkey.credential_id

    def add(self, paths: list[str]) -> dict[str, Any]:
        """Check each target and make a pending request; return the reply.

        All or nothing: if one target fails a check, no request is made and
        the reply has each reason. A target with a valid approval already is
        reported and is not in the request.
        """
        self.prune()
        try:
            settings, credential_id = self._settings()
        except InputError as exc:
            return {"ok": False, "error": str(exc), "targets": []}
        signer, namespace = settings.signer, settings.namespace
        if signer is None or namespace is None:  # settings_problem() tests this.
            error = "the settings are not complete"
            return {"ok": False, "error": error, "targets": []}
        day = self.today()
        rows: list[dict[str, Any]] = []
        pending: list[PendingTarget] = []
        failed = False
        seen: set[Path] = set()
        for text in paths:
            path = Path(text)
            kind = "selection" if is_file(path) else "run"
            row: dict[str, Any] = {"path": text, "kind": kind}
            rows.append(row)
            try:
                problem = target_problem(self.repo, kind, path)
                if problem:
                    raise InputError(problem)
                real = path.resolve()
                if real in seen:
                    raise InputError("the target is named two times")
                seen.add(real)
                prepared = self._prepare(kind, path, settings)
            except CheckFailed as exc:
                errors = exc.report.get("errors")
                row["reason"] = f"{exc} ({errors} errors; run facts check)"
                failed = True
                continue
            except InputError as exc:
                row["reason"] = str(exc)
                failed = True
                continue
            row["hash"] = prepared.digest[:12]
            row["approved_already"] = prepared.approved
            if prepared.approved:
                continue
            data = record_bytes(kind, prepared.target, day, prepared.digest, signer)
            company, role = (
                company_and_role(path) if kind == "run" else (NOT_KNOWN, NOT_KNOWN)
            )
            pending.append(
                PendingTarget(
                    kind=kind,
                    path=path,
                    target=prepared.target,
                    record=prepared.record,
                    data=data,
                    digest=prepared.digest,
                    text=prepared.text,
                    company=company,
                    role=role,
                    challenge=challenge(data, namespace),
                )
            )
        if failed:
            return {"ok": False, "error": "", "targets": rows}
        if not pending:
            return {"ok": True, "id": None, "expires_in": 0, "targets": rows}
        now = self.clock()
        wall_now = self.wall()
        req = PendingRequest(
            id=secrets.token_urlsafe(16),
            created=now,
            expires=now + REQUEST_TTL,
            wall_expires=wall_now + REQUEST_TTL,
            credential_id=credential_id,
            targets=pending,
        )
        self.requests[req.id] = req
        self.last_open = now
        self.wall_last_open = wall_now
        return {"ok": True, "id": req.id, "expires_in": REQUEST_TTL, "targets": rows}

    def _prepare(self, kind: str, path: Path, settings: Approval) -> Prepared:
        if kind == "selection":
            return prepare_selection(self.repo, settings, path)
        prepared = prepare_run(self.repo, path)
        verdict = verify_approval(
            self.repo,
            settings,
            "run",
            prepared.target,
            prepared.record,
            prepared.digest,
            target_path=path,
        )
        if verdict.approved:
            return Prepared(
                kind=prepared.kind,
                path=prepared.path,
                target=prepared.target,
                record=prepared.record,
                digest=prepared.digest,
                text="",
                warnings=prepared.warnings,
                approved=True,
            )
        return prepared

    # --- The page ---------------------------------------------------------

    def get(self, path: str) -> Response | None:
        """Return the approve page of `/approve/<id>`, else None."""
        found = GET_PATH.fullmatch(path)
        if found is None:
            return None
        self.prune()
        req = self.requests.get(found.group(1))
        if req is None:
            return Response(404, TEXT_TYPE, NOT_FOUND.encode("utf-8"))
        token = new_token()
        req.tokens = [*req.tokens, token][-MAX_TOKENS:]
        items = [
            {
                "n": str(n),
                "kind": t.kind,
                "name": t.target,
                "company": t.company,
                "role": t.role,
                "hash": t.digest[:12],
                "text": t.text,
                "challenge": t.challenge,
                "state": t.state,
                "result": t.result,
            }
            for n, t in enumerate(req.targets)
        ]
        values = {
            "rp_id": self.rp_id,
            "token": token,
            "credential_id": req.credential_id,
            "request": req.id,
        }
        return page("approve", values, {"targets": items})

    def post(self, path: str, body: dict[str, Any]) -> Response | None:
        """Check the assertion of `/approve/<id>/<n>` and sign; else None."""
        found = POST_PATH.fullmatch(path)
        if found is None:
            return None
        self.prune()
        req = self.requests.get(found.group(1))
        if req is None:
            return json_response(404, {"ok": False, "message": NOT_FOUND})
        given = body.get("token")
        if not any(same_token(given, token) for token in req.tokens):
            return json_response(403, {"ok": False, "message": "Forbidden."})
        n = int(found.group(2))
        if n >= len(req.targets):
            return json_response(404, {"ok": False, "message": NOT_FOUND})
        target = req.targets[n]
        if target.state != OPEN:
            return json_response(409, {"ok": False, "message": USED_TEXT})
        # Single use: from here, also a failed attempt uses the target.
        target.state = USED
        try:
            message = self._sign(req, target, body)
        except InputError as exc:
            return self._refuse(target, str(exc))
        except Exception:  # noqa: BLE001 - the server must keep running.
            return self._refuse(target, "an unexpected error")
        target.state = APPROVED
        target.result = message
        self.prune()
        return json_response(200, {"ok": True, "message": message})

    def _refuse(self, target: PendingTarget, reason: str) -> Response:
        target.state = REFUSED
        reason = reason.rstrip(".")
        if "ask for a new link" not in reason:
            reason += ". Ask for a new link"
        target.result = f"Not approved: {reason}."
        self.prune()
        return json_response(400, {"ok": False, "message": target.result})

    def _sign(
        self, req: PendingRequest, target: PendingTarget, body: dict[str, Any]
    ) -> str:
        """Check and sign one target; return the message, or raise InputError."""
        if frozenset(body) != POST_KEYS:
            raise InputError("the response does not have exactly the expected keys")
        parts: dict[str, bytes] = {}
        for key in ("rawId", "authenticatorData", "clientDataJSON", "signature"):
            value: Any = body[key]
            if not isinstance(value, str):
                raise InputError(f"{key} is not a text")
            try:
                parts[key] = b64url_decode(value)
            except ValueError as exc:
                raise InputError(f"{key} is not base64url") from exc
        expected = b64url_decode(req.credential_id)
        if not hmac.compare_digest(parts["rawId"], expected):
            raise InputError("the assertion is from another passkey")
        settings, credential_id = self._settings()
        if credential_id != req.credential_id:
            raise InputError("the settings changed after the request")
        problem = target_problem(self.repo, target.kind, target.path)
        if problem:
            raise InputError(problem)
        digest = current_digest(target.kind, target.path)
        if not hmac.compare_digest(digest, target.digest):
            raise InputError(CHANGED.format(kind=target.kind))
        verdict = record_and_sign_passkey(
            self.repo,
            settings,
            target.kind,
            target.target,
            target.record,
            target.data,
            digest,
            Assertion(
                parts["authenticatorData"], parts["clientDataJSON"], parts["signature"]
            ),
            self.rp_id,
            target_path=target.path,
        )
        return f"Approved. sha256 {digest[:12]}, key {verdict.fingerprint}."


# --- The server ---------------------------------------------------------------


def _targets_of(message: dict[str, Any]) -> list[str]:
    """Return the target paths of a control message; raise ValueError if bad."""
    if set(message) != {"targets"}:
        raise ValueError("the message must have only the key targets")
    targets: Any = message["targets"]
    if not isinstance(targets, list) or not 1 <= len(targets) <= MAX_TARGETS:
        raise ValueError(f"targets must be a list of 1 to {MAX_TARGETS} paths")
    paths: list[str] = []
    for item in targets:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(item, str) or "\x00" in item or not os.path.isabs(item):
            raise ValueError("each target must be an absolute path")
        paths.append(item)
    return paths


class ApprovalServer:
    """A running approval server: the lock, the control socket, the web server."""

    def __init__(
        self,
        state: ApprovalState,
        lock: ServerLock,
        control: socket.socket,
        control_path: Path,
        web: LocalServer,
    ) -> None:
        """Keep the parts of a server that `start()` made."""
        self.state = state
        self.lock = lock
        self.control = control
        self.control_path = control_path
        self.web = web
        info = os.lstat(control_path)
        self.control_identity = (info.st_dev, info.st_ino)

    @classmethod
    def start(
        cls,
        repo: Path,
        clock: Callable[[], float] = time.monotonic,
        today: Callable[[], dt.date] = dt.date.today,
        wall: Callable[[], float] = time.time,
    ) -> ApprovalServer:
        """Take the lock, make the control socket, listen, and write the lock file.

        The settings come only from `facts.toml` of `repo`. Raise StartError
        when the passkey path is off, another server holds the lock, or a
        socket cannot be made.
        """
        try:
            config = load_config(repo)
        except InputError as exc:
            raise StartError(str(exc)) from exc
        passkey = config.passkey
        if passkey is None:
            raise StartError("the passkey path is off: facts.toml has no passkey")
        try:
            lock = take_lock(repo)
        except InputError as exc:
            raise StartError(str(exc)) from exc
        if lock is None:
            raise StartError("another approval server runs", busy=True)
        state = ApprovalState(repo, passkey.rp_id, passkey.port, clock, today, wall)
        control: socket.socket | None = None
        control_path: Path | None = None
        try:
            control, control_path = make_control()
            web = LocalServer(passkey.port, passkey.rp_id, state)
        except (OSError, InputError) as exc:
            if control is not None and control_path is not None:
                control.close()
                remove_control(control_path)
            lock.release()
            if isinstance(exc, OSError) and exc.errno == errno.EADDRINUSE:
                raise StartError(
                    f"port {passkey.port} is in use. Stop the other program, or set "
                    "another port in [approval.passkey]"
                ) from exc
            raise StartError(f"cannot listen: {exc}") from exc
        lock.write_info(LockInfo(os.getpid(), passkey.port, control_path))
        return cls(state, lock, control, control_path, web)

    def _control_is_ours(self) -> bool:
        try:
            info = os.lstat(self.control_path)
        except OSError:
            return False
        return (info.st_dev, info.st_ino) == self.control_identity

    def still_ours(self) -> bool:
        """Return True when the lock file and the control socket are still ours."""
        return self._control_is_ours() and self.lock.still_ours()

    def should_stop(self) -> bool:
        """Return True when the server is idle or its files are gone."""
        return self.state.idle() or not self.still_ours()

    def handle_control(self, conn: socket.socket) -> None:
        """Answer one control message on the connected socket `conn`, then close it."""
        try:
            try:
                deadline = self.state.clock() + CONTROL_TIMEOUT
                message = read_message(conn, MAX_MESSAGE, deadline, self.state.clock)
                reply = self.state.add(_targets_of(message))
            except (OSError, ValueError) as exc:
                reply = {"ok": False, "error": f"bad control message: {exc}"}
            except Exception:  # noqa: BLE001 - the server must keep running.
                reply = {"ok": False, "error": "the approval server failed"}
            try:
                conn.settimeout(CONTROL_TIMEOUT)
                send_message(conn, reply)
            except OSError:
                pass
        finally:
            conn.close()

    def serve(self) -> None:
        """Answer web and control requests until `should_stop()`."""
        self.web.timeout = 0
        with selectors.DefaultSelector() as selector:
            selector.register(self.web.socket, selectors.EVENT_READ, "web")
            selector.register(self.control, selectors.EVENT_READ, "control")
            while not self.should_stop():
                for key, _ in selector.select(timeout=1.0):
                    if key.data == "web":
                        self.web.handle_request()
                    else:
                        try:
                            conn, _ = self.control.accept()
                        except OSError:
                            continue
                        self.handle_control(conn)

    def close(self) -> None:
        """Close the sockets, remove the control socket, and release the lock."""
        self.web.server_close()
        self.control.close()
        if self._control_is_ours():
            remove_control(self.control_path)
        else:
            # Another program has the path now: remove only our empty folder.
            try:
                self.control_path.parent.rmdir()
            except OSError:
                pass
        self.lock.release()


def _stop(_signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(0)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the approval server of a data root as a background process.

    `--ready-fd` is the write end of a pipe: the server writes one JSON line
    into it when it is ready or cannot start, then closes it. This is the
    entry point of `python -m darzi.runs.approve_server`; it is not a `facts`
    command. stdout and stderr go to /dev/null; the server writes no log.
    """
    parser = argparse.ArgumentParser(prog="darzi.runs.approve_server")
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--ready-fd", type=int, required=True)
    args = parser.parse_args(argv)
    # The first fork returns at once, so the caller can wait for it; the
    # second process runs on, with no parent that must wait for it.
    if os.fork() > 0:
        os._exit(0)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        server = ApprovalServer.start(args.repo)
    except StartError as exc:
        _ready(args.ready_fd, {"ok": False, "busy": exc.busy, "error": str(exc)})
        return 1
    try:
        _ready(args.ready_fd, {"ok": True})
        server.serve()
    finally:
        server.close()
    return 0


def _ready(fd: int, data: dict[str, Any]) -> None:
    """Write the ready line into `fd` and close it. A closed pipe is no error."""
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as ready:
            ready.write(json.dumps(data) + "\n")
    except OSError:
        pass


# --- The client: `facts approve --request` -------------------------------------


Connect = Callable[[Path, float], socket.socket]
Start = Callable[[Path], None]


def start_background(repo: Path) -> None:
    """Start the approval server of `repo` as a background process.

    Wait at most `START_WAIT` seconds for its ready line. Return when it is
    ready, or when another server took the lock first. Raise InputError when
    it does not start.
    """
    read_end, write_end = os.pipe()
    try:
        try:
            # The process forks at once and its first part exits, so this
            # call returns when the server part runs on in the background.
            subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-m",
                    "darzi.runs.approve_server",
                    "--repo",
                    os.fspath(repo),
                    "--ready-fd",
                    str(write_end),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                pass_fds=(write_end,),
                cwd="/",
                timeout=START_WAIT,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise InputError("the approval server did not start in time") from exc
        finally:
            os.close(write_end)
        line = _read_ready(read_end)
    finally:
        os.close(read_end)
    try:
        ready: Any = json.loads(line)
    except ValueError:
        ready = None
    if not isinstance(ready, dict):
        raise InputError("the approval server did not start")
    result: dict[str, Any] = ready  # pyright: ignore[reportUnknownVariableType]
    if result.get("ok") is True or result.get("busy") is True:
        return
    raise InputError(f"the approval server did not start: {result.get('error')}")


def _read_ready(fd: int) -> bytes:
    """Read the ready line from `fd`, at most `START_WAIT` seconds."""
    deadline = time.monotonic() + START_WAIT
    data = b""
    while len(data) <= MAX_MESSAGE:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        readable, _, _ = select.select([fd], [], [], left)
        if not readable:
            break
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        data += chunk
    return data


def request_approval(
    repo: Path,
    paths: list[str],
    *,
    connect: Connect | None = None,
    start: Start | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Send `paths` to the approval server of `repo`; return its reply.

    Find the running server through its lock file, or start one. Raise
    InputError when no server answers in time.
    """
    connect = connect or connect_control
    start = start or start_background
    deadline = clock() + START_WAIT
    started = False
    info: LockInfo | None = None
    while True:
        if is_held(repo):
            info = read_info(repo)
            if info is not None:
                try:
                    conn = connect(info.socket, START_WAIT)
                except OSError:
                    pass
                else:
                    return _exchange(conn, paths, info, clock)
        elif not started:
            started = True
            start(repo)
            continue
        if clock() >= deadline:
            if info is None:
                raise InputError("the approval server did not start")
            raise InputError(_no_answer(info))
        sleep(RETRY)


def _no_answer(info: LockInfo) -> str:
    return (
        "the approval server does not answer. Wait 30 minutes, or stop the "
        f"process {info.pid}"
    )


def _exchange(
    conn: socket.socket,
    paths: list[str],
    info: LockInfo,
    clock: Callable[[], float],
) -> dict[str, Any]:
    try:
        conn.settimeout(START_WAIT)
        send_message(conn, {"targets": paths})
        return read_message(conn, MAX_REPLY, clock() + REPLY_WAIT, clock)
    except (OSError, ValueError) as exc:
        raise InputError(_no_answer(info)) from exc
    finally:
        conn.close()


def server_problem(repo: Path) -> str:
    """Return a refusal when an approval server of `repo` runs, else "".

    `facts passkey enroll` uses the same port, so it refuses while the
    approval server holds its lock.
    """
    if not is_held(repo):
        return ""
    info = read_info(repo)
    who = f"the process {info.pid}" if info else "its process"
    return (
        "an approval server runs for this data root. Wait until it stops (30 "
        f"minutes after the last open request), or stop {who}"
    )


if __name__ == "__main__":
    raise SystemExit(main())
