"""`facts approve --request` (W-17.4, design 5.5).

The command needs no terminal. It checks the settings and the targets, finds
the approval server through its lock file or starts one, sends only the target
paths and prints one link. The in-process tests replace only the start of the
background process and the connect of the control socket (with a socket
pair); one test starts the real background process and only checks that it
starts and answers. No test connects a TCP socket and no test uses a
pseudo-terminal.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from darzi.cli import approve_request_steps, main, passkey_enroll_steps
from darzi.facts.repo import InputError
from darzi.runs import approve_server
from darzi.runs.approve_lock import LockInfo, is_held, lock_path, read_info
from darzi.runs.approve_server import ApprovalServer, request_approval
from darzi.runs.runs import APPROVAL

from .approve_root import (
    RUN,
    RUN2,
    Clock,
    add_passkey,
    files,
    make_run,
    open_page,
    pair,
    run_root,
    started,
    tap,
)
from .passkey_fakes import RP_ID, SoftPasskey
from .signing_root import signed_copy

LINK = f"https://{RP_ID}/approve/"


@pytest.fixture(scope="module")
def pk() -> SoftPasskey:
    return SoftPasskey()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def root(tmp_path: Path, pk: SoftPasskey) -> Iterator[Path]:
    root = run_root(tmp_path, pk)
    yield root
    # No test leaves a lock file behind.
    lock_path(root).unlink(missing_ok=True)


class Fakes:
    """The start of the background process and the connect, in this process."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.servers: list[ApprovalServer] = []
        self.starts = 0

    def start(self, repo: Path) -> None:
        self.starts += 1
        self.servers.append(ApprovalServer.start(repo, self.clock))

    def connect(self, path: Path, _timeout: float) -> socket.socket:
        [server] = [s for s in self.servers if s.control_path == path]
        return pair(server)

    def close(self) -> None:
        for server in self.servers:
            server.close()


@pytest.fixture
def fakes(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> Iterator[Fakes]:
    fakes = Fakes(clock)
    monkeypatch.setattr(approve_server, "start_background", fakes.start)
    monkeypatch.setattr(approve_server, "connect_control", fakes.connect)
    yield fakes
    fakes.close()


def run_dir(root: Path, name: str = RUN) -> Path:
    return root / "applications" / name


def request_main(root: Path, *targets: Path, as_json: bool = False) -> int:
    args = ["approve", "--request", *map(str, targets), "--repo", str(root)]
    return main([*args, "--json"] if as_json else args)


def link_id(out: str) -> str:
    [line] = out.splitlines()
    assert line.startswith(LINK)
    return line.removeprefix(LINK)


# --- Positive -----------------------------------------------------------------


def test_request_needs_no_terminal_and_prints_one_link(
    root: Path,
    fakes: Fakes,
    pk: SoftPasskey,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    before = files(root)
    assert request_main(root, run_dir(root)) == 0
    captured = capsys.readouterr()
    request_id = link_id(captured.out)
    assert captured.err == ""
    assert fakes.starts == 1
    # Only check.json changed: the server ran the checks of facts approve.
    changed = {k for k, v in files(root).items() if before.get(k) != v}
    assert changed == {f"applications/{RUN}/check.json"}
    # The owner's phone approves the run with the link.
    [server] = fakes.servers
    page = open_page(server, request_id)
    assert tap(server, pk, request_id, 0, page).status == 200
    assert (run_dir(root) / APPROVAL).is_file()


def test_request_with_two_runs_and_a_selection(
    root: Path, fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    make_run(root, RUN2)
    ux = root / "selections" / "ux.yaml"
    targets = (run_dir(root), run_dir(root, RUN2), ux)
    capsys.readouterr()
    assert request_main(root, *targets) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"{ux}: this content has a valid approval already."
    request_id = link_id(out[1])
    [server] = fakes.servers
    assert len(server.state.requests[request_id].targets) == 2


def test_a_second_request_finds_the_running_server(
    root: Path, fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    assert request_main(root, run_dir(root)) == 0
    first = link_id(capsys.readouterr().out)
    assert request_main(root, run_dir(root)) == 0
    second = link_id(capsys.readouterr().out)
    assert first != second
    assert fakes.starts == 1
    [server] = fakes.servers
    assert set(server.state.requests) == {first, second}


def test_a_stale_lock_file_starts_a_new_server(
    root: Path, fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    # The lock file of a server that stopped: a good line, but no lock.
    path = lock_path(root)
    path.write_text(
        json.dumps({"pid": 99999, "port": 1, "socket": "/nonexistent/control"}) + "\n"
    )
    assert not is_held(root)
    assert request_main(root, run_dir(root)) == 0
    link_id(capsys.readouterr().out)
    assert fakes.starts == 1


def test_request_json(
    root: Path, fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    assert request_main(root, run_dir(root), as_json=True) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["schema_version"] == 1
    assert data["link"] == LINK + data["request_id"]
    assert data["expires"].endswith("+00:00")
    [target] = data["targets"]
    assert target["path"] == str(run_dir(root))
    assert target["kind"] == "run"
    assert len(target["hash"]) == 12
    assert target["approved_already"] is False


def test_a_request_waits_for_the_line_of_a_server_that_starts(
    root: Path, clock: Clock
) -> None:
    """Another command started the server: the lock is held, the line is not there.

    The command does not start a second server; it waits for the line.
    """
    with started(root, clock) as server:
        line = read_info(root)
        assert line is not None
        info: LockInfo = line
        os.truncate(lock_path(root), 0)
        assert read_info(root) is None
        waits: list[float] = []

        def wait(seconds: float) -> None:
            waits.append(seconds)
            server.lock.write_info(info)

        reply = request_approval(
            root,
            [str(run_dir(root))],
            connect=lambda _path, _timeout: pair(server),
            start=lambda _repo: pytest.fail("a second server started"),
            clock=lambda: 0.0,
            sleep=wait,
        )
        assert reply["ok"] is True
        assert waits == [approve_server.RETRY]


def test_a_held_lock_with_no_answer_is_refused(root: Path, clock: Clock) -> None:
    with started(root, clock) as server:
        times = iter([0.0, 1.0, 10.0])

        def refuse(_path: Path, _timeout: float) -> socket.socket:
            raise ConnectionRefusedError("no answer")

        with pytest.raises(InputError) as exc:
            request_approval(
                root,
                [str(run_dir(root))],
                connect=refuse,
                start=lambda _repo: pytest.fail("a second server started"),
                clock=lambda: next(times, 10.0),
                sleep=lambda _s: None,
            )
        assert str(exc.value) == (
            "the approval server does not answer. Wait 30 minutes, or stop the "
            f"process {os.getpid()}"
        )
        assert server.state.requests == {}


# --- Negative: no server starts -----------------------------------------------


def no_server(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: Any) -> Any:
        raise AssertionError("the approval server was asked")

    monkeypatch.setattr(approve_server, "start_background", fail)
    monkeypatch.setattr(approve_server, "connect_control", fail)


def test_request_refuses_when_the_passkey_path_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = signed_copy(tmp_path)
    make_run(root)
    no_server(monkeypatch)
    before = files(root)
    capsys.readouterr()
    assert request_main(root, run_dir(root)) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "facts approve --request: the passkey path is off. The owner adds "
        "[approval.passkey] to facts.toml, or approves with facts approve at a "
        "terminal.\n"
    )
    assert not lock_path(root).exists()
    assert files(root) == before


def test_request_refuses_without_a_credential_id(
    tmp_path: Path,
    pk: SoftPasskey,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = signed_copy(tmp_path)
    make_run(root)
    add_passkey(root, pk, credential=False)
    no_server(monkeypatch)
    assert request_main(root, run_dir(root)) == 1
    assert "facts passkey enroll first" in capsys.readouterr().err
    assert not lock_path(root).exists()


def test_request_refuses_without_a_passkey_key(
    tmp_path: Path,
    pk: SoftPasskey,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = signed_copy(tmp_path)
    make_run(root)
    add_passkey(root, pk, line=False)
    no_server(monkeypatch)
    assert request_main(root, run_dir(root)) == 1
    err = capsys.readouterr().err
    assert err.startswith("facts approve --request: cannot sign: ")
    assert not lock_path(root).exists()


def test_request_refuses_a_target_outside_the_data_root(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    no_server(monkeypatch)
    outside = tmp_path / "other" / "applications" / RUN
    outside.mkdir(parents=True)
    assert request_main(root, outside) == 1
    assert "is not a run of the data root" in capsys.readouterr().err
    assert not lock_path(root).exists()


def test_request_with_check_errors_prints_no_link(
    root: Path, fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    run = run_dir(root)
    data = json.loads((run / "tailored.json").read_text("utf-8"))
    data["personalInfo"]["email"] = "someone.else@example.com"
    (run / "tailored.json").write_text(json.dumps(data), "utf-8")
    assert request_main(root, run) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "facts check found errors" in captured.err
    assert "no request was made" in captured.err
    [server] = fakes.servers
    assert server.state.requests == {}


def test_request_with_check_errors_json(
    root: Path, fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    run = run_dir(root)
    data = json.loads((run / "tailored.json").read_text("utf-8"))
    data["extra"] = 1
    (run / "tailored.json").write_text(json.dumps(data), "utf-8")
    assert request_main(root, run, as_json=True) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["link"] is None
    assert "review cannot show" in out["targets"][0]["reason"]


def test_approve_without_request_takes_one_target(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["approve", str(run_dir(root)), str(run_dir(root)), "--repo", str(root)])
    assert exc.value.code == 2
    assert "one target" in capsys.readouterr().err


def test_approve_without_request_still_needs_a_terminal(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    no_server(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    assert main(["approve", str(run_dir(root)), "--repo", str(root)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("facts approve: stdin is not a terminal.")


def test_steps_take_the_client_as_a_parameter(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sent: list[tuple[Path, list[str]]] = []

    def client(repo: Path, paths: list[str]) -> dict[str, Any]:
        sent.append((repo, paths))
        return {"ok": True, "id": "B" * 22, "expires_in": 1800, "targets": []}

    assert approve_request_steps([run_dir(root)], root, False, client) == 0
    assert capsys.readouterr().out == f"{LINK}{'B' * 22}\n"
    assert sent == [(root.resolve(), [str(run_dir(root))])]


@pytest.mark.parametrize("bad_id", ["../x", "a" * 21, 5])
def test_a_bad_reply_prints_no_link(
    root: Path, capsys: pytest.CaptureFixture[str], bad_id: Any
) -> None:
    def client(_repo: Path, _paths: list[str]) -> dict[str, Any]:
        return {"ok": True, "id": bad_id, "expires_in": 1800, "targets": []}

    assert approve_request_steps([run_dir(root)], root, False, client) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "bad reply" in captured.err


# --- Enrollment refuses while an approval server runs -------------------------


def test_enroll_refuses_while_an_approval_server_runs(
    root: Path, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    with started(root, clock) as _server:
        assert passkey_enroll_steps(root, False, False, dt.date(2026, 11, 17)) == 1
        err = capsys.readouterr().err
        assert "an approval server runs for this data root" in err
        assert f"stop the process {os.getpid()}" in err


# --- The real background process ----------------------------------------------


def test_the_background_process_starts_and_answers(root: Path) -> None:
    """Run the real command in a new process: it starts the server and returns.

    Only the start and the ready line are checked here; the in-process tests
    check the rest. The test stops the server at the end.
    """
    run = run_dir(root)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "darzi.cli",
            "approve",
            "--request",
            str(run),
            "--repo",
            str(root),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=120,
        check=False,
    )
    info = read_info(root)
    try:
        assert result.returncode == 0, result.stderr
        assert result.stderr == b""
        link_id(result.stdout.decode())
        assert info is not None
        assert is_held(root)
        assert info.pid != os.getpid()
    finally:
        if info is not None:
            os.kill(info.pid, signal.SIGTERM)
    deadline = time.monotonic() + 20
    while is_held(root) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not is_held(root)
    assert info is not None
    assert not info.socket.parent.exists()
