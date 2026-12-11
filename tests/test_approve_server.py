"""The approval server of `facts approve --request` (W-17.4, design 5.5, 5.6).

The server runs in this process with a fake clock. The phone is the software
passkey of tests/passkey_fakes.py; it talks to the real web server object
through tests/web_client.py, and each control message goes through a
`socket.socketpair()`. No test connects a socket and no test uses a
pseudo-terminal.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from darzi.config import load_config
from darzi.facts.check import load_run
from darzi.facts.repo import InputError
from darzi.facts.selection import is_approved, load_selection
from darzi.runs import approve_server
from darzi.runs.approve_lock import (
    is_held,
    lock_path,
    read_info,
    take_lock,
)
from darzi.runs.approve_server import (
    CHANGED,
    IDLE,
    NOT_FOUND,
    REQUEST_TTL,
    ApprovalServer,
)
from darzi.runs.localweb import BIND, page
from darzi.runs.passkey import fingerprint
from darzi.runs.runs import APPROVAL, content_hash
from darzi.runs.signing import run_target, sig_path, verify_approval

from .approve_root import (
    RUN,
    RUN2,
    Clock,
    ask,
    control,
    files,
    make_run,
    open_page,
    run_root,
    selection_root,
    started,
    tap,
)
from .passkey_fakes import RP_ID, SoftPasskey, no_uv
from .web_client import request


@pytest.fixture(scope="module")
def pk() -> SoftPasskey:
    return SoftPasskey()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def root(tmp_path: Path, pk: SoftPasskey) -> Path:
    return run_root(tmp_path, pk)


@pytest.fixture
def server(root: Path, clock: Clock) -> Iterator[ApprovalServer]:
    with started(root, clock) as running:
        yield running


def run_dir(root: Path, name: str = RUN) -> Path:
    return root / "applications" / name


def verdict_of(root: Path, run: Path) -> Any:
    files_ = load_run(run)
    return verify_approval(
        root,
        load_config(root).approval,
        "run",
        run_target(run),
        run / APPROVAL,
        content_hash(files_.tailored, files_.letter),
        target_path=run,
    )


def new_request(server: ApprovalServer, *targets: Path) -> str:
    reply = ask(server, *targets)
    assert reply["ok"] is True, reply
    request_id: str = reply["id"]
    return request_id


# --- Positive -----------------------------------------------------------------


def test_a_run_is_approved_through_the_server(
    server: ApprovalServer, root: Path, pk: SoftPasskey
) -> None:
    run = run_dir(root)
    reply = ask(server, run)
    assert reply["ok"] is True
    assert reply["expires_in"] == REQUEST_TTL
    [row] = reply["targets"]
    assert row["kind"] == "run"
    assert row["approved_already"] is False
    page = open_page(server, reply["id"])
    assert page.reply.status == 200
    answer = tap(server, pk, reply["id"], 0, page)
    assert answer.status == 200, answer.json()
    assert answer.json()["ok"] is True
    verdict = verdict_of(root, run)
    assert verdict.approved
    assert verdict.fingerprint == fingerprint(pk.blob())
    assert f"key {verdict.fingerprint}" in answer.json()["message"]
    assert row["hash"] in answer.json()["message"]
    record = json.loads((run / APPROVAL).read_text("utf-8"))
    assert record["date"] == "2026-11-17"
    assert record["kind"] == "run"
    # The page now shows the result, and the button is off.
    again = open_page(server, reply["id"])
    assert again.targets[0][1] == "approved"
    assert "Approved. sha256" in again.reply.text()


def test_a_selection_is_approved_through_the_server(
    tmp_path: Path, pk: SoftPasskey, clock: Clock
) -> None:
    root = selection_root(tmp_path, pk)
    path = root / "selections" / "ux.yaml"
    with started(root, clock) as server:
        request_id = new_request(server, path)
        page = open_page(server, request_id)
        assert "Selection: ux (tier 1)" in page.reply.text()
        assert tap(server, pk, request_id, 0, page).status == 200
    settings = load_config(root).approval
    verdict = is_approved(root, settings, path, load_selection(path))
    assert verdict.approved
    assert verdict.fingerprint == fingerprint(pk.blob())


def test_one_request_with_two_runs_needs_two_taps(
    server: ApprovalServer, root: Path, pk: SoftPasskey
) -> None:
    first, second = run_dir(root), make_run(root, RUN2)
    request_id = new_request(server, first, second)
    page = open_page(server, request_id)
    assert len(page.targets) == 2
    assert page.targets[0][0] != page.targets[1][0]
    assert tap(server, pk, request_id, 0, page).status == 200
    assert verdict_of(root, first).approved
    assert not (second / APPROVAL).exists()
    assert tap(server, pk, request_id, 1, page).status == 200
    assert verdict_of(root, second).approved


def test_a_target_with_a_valid_approval_is_not_in_the_request(
    server: ApprovalServer, root: Path
) -> None:
    ux = root / "selections" / "ux.yaml"  # approved by signed_copy()
    reply = ask(server, ux)
    assert reply == {
        "ok": True,
        "id": None,
        "expires_in": 0,
        "targets": [
            {
                "path": str(ux),
                "kind": "selection",
                "hash": reply["targets"][0]["hash"],
                "approved_already": True,
            }
        ],
    }
    assert server.state.requests == {}
    reply = ask(server, ux, run_dir(root))
    [req] = server.state.requests.values()
    assert [t.kind for t in req.targets] == ["run"]
    assert [r["approved_already"] for r in reply["targets"]] == [True, False]


def test_the_page_shows_the_rule_the_run_and_the_hash(
    server: ApprovalServer, root: Path
) -> None:
    reply = ask(server, run_dir(root))
    page = open_page(server, reply["id"])
    text = page.reply.text()
    assert (
        "Approve on the phone only. Cancel each passkey prompt for this site on "
        "the desktop." in text
    )
    assert "Company: Acme<br>Role: Product Designer" in text
    assert "not signed" in text
    assert f"<code>{reply['targets'][0]['hash']}</code>" in text
    assert len(reply["targets"][0]["hash"]) == 12
    assert "COVER LETTER" in text
    assert "I design forms." in text
    assert page.values["rp-id"] == RP_ID
    assert page.values["request"] == reply["id"]
    # One static page that loads nothing from the network, with a strict policy.
    for loads in (" src=", " href=", "<link", "@import", " url("):
        assert loads not in text
    policy = page.reply.header("Content-Security-Policy")
    assert policy.startswith("default-src 'none'; script-src 'nonce-")
    assert page.reply.header("Cache-Control") == "no-store"


def test_each_page_load_gets_a_new_token(server: ApprovalServer, root: Path) -> None:
    request_id = new_request(server, run_dir(root))
    first = open_page(server, request_id).values["token"]
    second = open_page(server, request_id).values["token"]
    assert first != second
    assert server.state.requests[request_id].tokens == [first, second]


# --- Negative: time, use and tokens -------------------------------------------


def test_an_expired_request_is_refused(
    server: ApprovalServer, root: Path, pk: SoftPasskey, clock: Clock
) -> None:
    request_id = new_request(server, run_dir(root))
    page = open_page(server, request_id)
    before = files(root)
    clock.now += REQUEST_TTL + 1
    assert open_page(server, request_id).reply.status == 404
    answer = tap(server, pk, request_id, 0, page)
    assert answer.status == 404
    assert "expired" in answer.json()["message"]
    assert files(root) == before


def test_a_request_expires_when_the_wall_clock_passes_its_life(
    root: Path, pk: SoftPasskey, clock: Clock
) -> None:
    # The monotonic clock stops while the computer sleeps; the wall clock
    # does not. Two hours of sleep expire the request and stop the server.
    wall = Clock()
    with started(root, clock, wall) as server:
        request_id = new_request(server, run_dir(root))
        page = open_page(server, request_id)
        before = files(root)
        wall.now += 2 * 60 * 60
        reply = open_page(server, request_id).reply
        assert (reply.status, reply.text()) == (404, NOT_FOUND)
        answer = tap(server, pk, request_id, 0, page)
        assert answer.status == 404
        assert answer.json()["message"] == NOT_FOUND
        assert files(root) == before
        assert server.should_stop()


def test_a_wall_clock_that_goes_back_does_not_extend_a_request(
    root: Path, pk: SoftPasskey, clock: Clock
) -> None:
    wall = Clock()
    with started(root, clock, wall) as server:
        request_id = new_request(server, run_dir(root))
        page = open_page(server, request_id)
        wall.now -= 2 * 60 * 60
        clock.now += REQUEST_TTL - 1
        assert open_page(server, request_id).reply.status == 200
        clock.now += 2
        assert open_page(server, request_id).reply.status == 404
        answer = tap(server, pk, request_id, 0, page)
        assert answer.json()["message"] == NOT_FOUND
        # The idle time also holds on the monotonic clock alone.
        clock.now += IDLE - 2
        assert not server.should_stop()
        clock.now += 2
        assert server.should_stop()


def test_the_server_stops_idle_when_the_wall_clock_jumps(
    root: Path, clock: Clock
) -> None:
    wall = Clock()
    with started(root, clock, wall) as server:
        assert not server.should_stop()
        wall.now += IDLE - 1
        assert not server.should_stop()
        wall.now += 1
        assert server.should_stop()


def test_the_wall_clock_idle_time_stays_current_while_a_request_is_open(
    root: Path, clock: Clock
) -> None:
    # The monotonic clock stops (the computer sleeps); only the wall clock
    # moves. An open request keeps the server up on the wall clock too.
    wall = Clock()
    with started(root, clock, wall) as server:
        wall.now += IDLE - 1
        request_id = new_request(server, run_dir(root))
        wall.now += 2
        assert not server.should_stop()
        assert open_page(server, request_id).reply.status == 200


def test_prune_never_notes_a_last_open_time_after_now(root: Path, clock: Clock) -> None:
    # The wall clock jumps to the end of the request, so the request expires
    # while the monotonic clock is still at its start. The monotonic last-open
    # time must be "now", not the monotonic expiry (which is in the future).
    wall = Clock()
    with started(root, clock, wall) as server:
        request_id = new_request(server, run_dir(root))
        wall.now += REQUEST_TTL
        assert not server.should_stop()
        assert request_id not in server.state.requests
        # The wall clock goes back, so only the monotonic clock can stop it.
        wall.now -= 2 * 60 * 60
        clock.now += IDLE - 1
        assert not server.should_stop()
        clock.now += 1
        assert server.should_stop()


def test_a_second_use_of_a_target_is_refused(
    server: ApprovalServer, root: Path, pk: SoftPasskey
) -> None:
    run = run_dir(root)
    request_id = new_request(server, run)
    page = open_page(server, request_id)
    assert tap(server, pk, request_id, 0, page).status == 200
    pair = (run / APPROVAL).read_bytes(), sig_path(run / APPROVAL).read_bytes()
    answer = tap(server, pk, request_id, 0, page)
    assert answer.status == 409
    assert answer.json()["ok"] is False
    assert pair == (
        (run / APPROVAL).read_bytes(),
        sig_path(run / APPROVAL).read_bytes(),
    )
    assert verdict_of(root, run).approved


@pytest.mark.parametrize("token", ["wrong", None, "other-request"])
def test_a_wrong_or_missing_token_is_refused(
    server: ApprovalServer, root: Path, pk: SoftPasskey, token: str | None
) -> None:
    run = run_dir(root)
    request_id = new_request(server, run)
    page = open_page(server, request_id)
    if token == "other-request":
        other = new_request(server, make_run(root, RUN2))
        token = open_page(server, other).values["token"]
    answer = tap(server, pk, request_id, 0, page, token=token)
    assert answer.status == 403
    assert not (run / APPROVAL).exists()
    # A refused token does not use the target.
    assert server.state.requests[request_id].targets[0].state == "open"
    assert tap(server, pk, request_id, 0, page).status == 200


def test_an_unknown_request_or_target_is_refused(
    server: ApprovalServer, root: Path, pk: SoftPasskey
) -> None:
    request_id = new_request(server, run_dir(root))
    page = open_page(server, request_id)
    unknown = "A" * 22
    assert open_page(server, unknown).reply.status == 404
    assert tap(server, pk, unknown, 0, page).status == 404
    assert tap(server, pk, request_id, 1, page, challenge="x").status == 404
    for path in ("/approve/short", f"/approve/{request_id}/x", "/approve/"):
        assert request(server.web, "GET", path).status == 404
    assert not (run_dir(root) / APPROVAL).exists()


def test_a_page_token_of_another_request_is_refused(
    server: ApprovalServer, root: Path, pk: SoftPasskey
) -> None:
    first = new_request(server, run_dir(root))
    second = new_request(server, make_run(root, RUN2))
    page_one, page_two = open_page(server, first), open_page(server, second)
    answer = tap(server, pk, first, 0, page_one, token=page_two.values["token"])
    assert answer.status == 403


# --- Negative: the assertion and the content ----------------------------------


def test_another_credential_is_refused_and_uses_the_target(
    server: ApprovalServer, root: Path, pk: SoftPasskey
) -> None:
    run = run_dir(root)
    request_id = new_request(server, run)
    page = open_page(server, request_id)
    answer = tap(server, pk, request_id, 0, page, raw_id=os.urandom(32))
    assert answer.status == 400
    assert "another passkey" in answer.json()["message"]
    assert not (run / APPROVAL).exists()
    assert tap(server, pk, request_id, 0, page).status == 409


def test_an_assertion_with_no_uv_is_refused(
    server: ApprovalServer, root: Path, pk: SoftPasskey
) -> None:
    run = run_dir(root)
    request_id = new_request(server, run)
    page = open_page(server, request_id)
    answer = tap(server, pk, request_id, 0, page, flags=no_uv())
    assert answer.status == 400
    assert "user verification" in answer.json()["message"]
    assert not (run / APPROVAL).exists()
    assert not sig_path(run / APPROVAL).exists()
    assert server.state.requests[request_id].targets[0].state == "refused"


def test_an_assertion_for_another_challenge_is_refused(
    server: ApprovalServer, root: Path, pk: SoftPasskey
) -> None:
    first, second = run_dir(root), make_run(root, RUN2)
    request_id = new_request(server, first, second)
    page = open_page(server, request_id)
    # The challenge of target 1, posted for target 0.
    answer = tap(server, pk, request_id, 0, page, challenge=page.targets[1][0])
    assert answer.status == 400
    assert not (first / APPROVAL).exists()


def test_content_changed_after_the_request_is_refused(
    server: ApprovalServer, root: Path, pk: SoftPasskey
) -> None:
    run = run_dir(root)
    request_id = new_request(server, run)
    page = open_page(server, request_id)
    letter = run / "cover_letter.md"
    letter.write_text(letter.read_text("utf-8") + "One more line.\n", "utf-8")
    answer = tap(server, pk, request_id, 0, page)
    assert answer.status == 400
    assert CHANGED.format(kind="run") in answer.json()["message"]
    assert not (run / APPROVAL).exists()


@pytest.mark.parametrize(
    "change",
    [
        {"extra": "x"},
        {"signature": 5},
        {"clientDataJSON": "not base64url!"},
    ],
)
def test_a_body_of_the_wrong_shape_is_refused(
    server: ApprovalServer, root: Path, pk: SoftPasskey, change: dict[str, Any]
) -> None:
    run = run_dir(root)
    request_id = new_request(server, run)
    page = open_page(server, request_id)
    token = page.values["token"]
    body: dict[str, Any] = {"token": token, **pk.get_body(b"", "darzi-approval")}
    body.update(change)
    answer = request(server.web, "POST", f"/approve/{request_id}/0", body=body)
    assert answer.status == 400
    assert not (run / APPROVAL).exists()


# --- Negative: the guards -----------------------------------------------------


@pytest.mark.parametrize(
    "host", ["other.example.com", "127.0.0.1:{port}", f"{RP_ID}:443"]
)
def test_another_host_header_is_refused(
    server: ApprovalServer, root: Path, host: str
) -> None:
    request_id = new_request(server, run_dir(root))
    port = server.web.socket.getsockname()[1]
    reply = request(
        server.web, "GET", f"/approve/{request_id}", host=host.format(port=port)
    )
    assert reply.status == 403
    assert reply.text() == "Forbidden."


@pytest.mark.parametrize(
    "origin", [None, "https://other.example.com", f"http://{RP_ID}"]
)
def test_a_post_with_no_or_another_origin_is_refused(
    server: ApprovalServer, root: Path, pk: SoftPasskey, origin: str | None
) -> None:
    run = run_dir(root)
    request_id = new_request(server, run)
    page = open_page(server, request_id)
    body = {"token": page.values["token"], **pk.get_body(b"", "darzi-approval")}
    reply = request(
        server.web, "POST", f"/approve/{request_id}/0", body=body, origin=origin
    )
    assert reply.status == 403
    assert server.state.requests[request_id].targets[0].state == "open"


def test_a_client_other_than_loopback_is_refused(
    server: ApprovalServer, root: Path
) -> None:
    request_id = new_request(server, run_dir(root))
    reply = request(
        server.web, "GET", f"/approve/{request_id}", client=("100.64.0.7", 4000)
    )
    assert reply.status == 403


def test_the_server_binds_loopback_only(server: ApprovalServer) -> None:
    assert server.web.socket.getsockname()[0] == BIND == "127.0.0.1"


# --- The page escapes the text of the run -------------------------------------


def test_the_page_escapes_html(server: ApprovalServer, root: Path) -> None:
    run = run_dir(root)
    meta = (run / "run.yaml").read_text("utf-8")
    meta = meta.replace("company: Acme", "company: '<script>alert(1)</script>'")
    (run / "run.yaml").write_text(meta, "utf-8")
    (run / "cover_letter.md").write_text(
        'Dear team,\n<img src=x onerror="alert(document.cookie)">\n', "utf-8"
    )
    reply = ask(server, run)
    assert reply["ok"] is True, reply
    text = open_page(server, reply["id"]).reply.text()
    assert "<script>alert(1)</script>" not in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text
    assert "<img" not in text
    assert "&lt;img src=x onerror=&quot;alert(document.cookie)&quot;&gt;" in text
    # Only the one script element of the page itself.
    assert text.count("<script") == 1


# --- The control message ------------------------------------------------------


@pytest.mark.parametrize("key", ["content_hash", "text", "record", "challenge"])
def test_a_control_message_with_another_key_is_refused(
    server: ApprovalServer, root: Path, key: str
) -> None:
    reply = control(server, {"targets": [str(run_dir(root))], key: "x"})
    assert reply["ok"] is False
    assert "only the key targets" in reply["error"]
    assert server.state.requests == {}


@pytest.mark.parametrize(
    "message",
    [
        {"targets": []},
        {"targets": "applications/x"},
        {"targets": ["applications/relative"]},
        {"targets": [5]},
        [],
    ],
)
def test_a_bad_control_message_is_refused(server: ApprovalServer, message: Any) -> None:
    reply = control(server, message)
    assert reply["ok"] is False
    assert server.state.requests == {}


def test_a_run_with_check_errors_makes_no_request(
    server: ApprovalServer, root: Path
) -> None:
    run = run_dir(root)
    second = make_run(root, RUN2)
    data = json.loads((run / "tailored.json").read_text("utf-8"))
    data["personalInfo"]["email"] = "someone.else@example.com"
    (run / "tailored.json").write_text(json.dumps(data), "utf-8")
    reply = ask(server, second, run)
    assert reply["ok"] is False
    rows = reply["targets"]
    assert "reason" not in rows[0]
    assert "facts check found errors" in rows[1]["reason"]
    assert server.state.requests == {}
    # The server writes check.json, as facts approve does.
    assert (run / "check.json").is_file()


def test_a_run_with_parts_the_review_cannot_show_makes_no_request(
    server: ApprovalServer, root: Path
) -> None:
    run = run_dir(root)
    data = json.loads((run / "tailored.json").read_text("utf-8"))
    data["hidden"] = "text"
    (run / "tailored.json").write_text(json.dumps(data), "utf-8")
    reply = ask(server, run)
    assert reply["ok"] is False
    assert "review cannot show" in reply["targets"][0]["reason"]
    assert server.state.requests == {}


def test_a_target_outside_the_data_root_makes_no_request(
    server: ApprovalServer, root: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside" / "applications" / RUN
    outside.mkdir(parents=True)
    reply = ask(server, outside)
    assert reply["ok"] is False
    assert "is not a run of the data root" in reply["targets"][0]["reason"]
    assert server.state.requests == {}


def test_the_same_target_two_times_makes_no_request(
    server: ApprovalServer, root: Path
) -> None:
    reply = ask(server, run_dir(root), run_dir(root))
    assert reply["ok"] is False
    assert server.state.requests == {}


def test_a_settings_change_after_the_start_is_refused(
    server: ApprovalServer, root: Path
) -> None:
    toml = root / "facts.toml"
    toml.write_text(
        toml.read_text("utf-8").replace(
            f'rp_id = "{RP_ID}"', 'rp_id = "x.example.com"'
        ),
        "utf-8",
    )
    reply = ask(server, run_dir(root))
    assert reply["ok"] is False
    assert "changed after the approval server started" in reply["error"]


# --- The lock file, the idle time and the log ---------------------------------


def test_the_lock_file_names_the_server(server: ApprovalServer, root: Path) -> None:
    assert is_held(root)
    info = read_info(root)
    assert info is not None
    assert info.pid == os.getpid()
    assert info.port == server.web.socket.getsockname()[1]
    assert info.socket == server.control_path
    mode = os.stat(server.control_path.parent).st_mode & 0o777
    assert mode == 0o700
    assert take_lock(root) is None


def test_a_second_server_does_not_start(server: ApprovalServer, root: Path) -> None:
    with pytest.raises(approve_server.StartError) as exc:
        ApprovalServer.start(root)
    assert exc.value.busy


def test_close_releases_the_lock_and_removes_the_socket(
    root: Path, clock: Clock
) -> None:
    server = ApprovalServer.start(root, clock)
    folder = server.control_path.parent
    server.close()
    assert not is_held(root)
    assert read_info(root) is None
    assert not folder.exists()
    lock_path(root).unlink()


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_a_lock_file_that_is_not_a_regular_file_is_refused(
    root: Path, tmp_path: Path, kind: str
) -> None:
    path = lock_path(root)
    if kind == "symlink":
        path.symlink_to(tmp_path / "target")
    else:
        os.mkfifo(path)
    try:
        with pytest.raises(InputError, match="lock file"):
            take_lock(root)
        with pytest.raises(InputError):
            is_held(root)
        with pytest.raises(approve_server.StartError):
            ApprovalServer.start(root)
        assert not (tmp_path / "target").exists()
    finally:
        path.unlink()


def test_a_lock_file_with_a_hard_link_is_refused(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "tmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    other = folder / "other"
    other.write_bytes(b"keep")
    path = lock_path(root)
    os.link(other, path)
    with pytest.raises(InputError, match="hard links"):
        take_lock(root)
    with pytest.raises(InputError, match="hard links"):
        is_held(root)
    with pytest.raises(approve_server.StartError, match="hard links"):
        ApprovalServer.start(root)
    assert other.read_bytes() == b"keep"


def test_the_server_stops_when_no_request_is_open(
    server: ApprovalServer, root: Path, clock: Clock, pk: SoftPasskey
) -> None:
    assert not server.should_stop()
    clock.now += IDLE - 1
    assert not server.should_stop()
    request_id = new_request(server, run_dir(root))
    # The request is open for its life; the idle time starts at its end.
    clock.now += REQUEST_TTL - 1
    assert not server.should_stop()
    clock.now += IDLE
    assert not server.should_stop()
    clock.now += 2
    assert server.should_stop()
    # serve() returns at once when the server should stop.
    server.serve()
    assert request_id not in server.state.requests


def test_the_idle_time_starts_when_the_last_target_is_used(
    server: ApprovalServer, root: Path, clock: Clock, pk: SoftPasskey
) -> None:
    request_id = new_request(server, run_dir(root))
    clock.now += 60
    page = open_page(server, request_id)
    assert tap(server, pk, request_id, 0, page).status == 200
    clock.now += IDLE - 1
    assert not server.should_stop()
    clock.now += 1
    assert server.should_stop()


@pytest.mark.parametrize("gone", ["lock", "socket"])
def test_the_server_stops_when_its_files_are_gone(
    server: ApprovalServer, gone: str
) -> None:
    assert not server.should_stop()
    if gone == "lock":
        server.lock.path.unlink()
    else:
        server.control_path.unlink()
    assert server.should_stop()


def test_no_variable_changes_the_settings_or_the_times(
    root: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (
        "DARZI_RP_ID",
        "DARZI_PORT",
        "DARZI_PASSKEY",
        "DARZI_APPROVAL_TTL",
        "DARZI_IDLE",
        "RP_ID",
        "PORT",
    ):
        monkeypatch.setenv(name, "1")
    passkey = load_config(root).passkey
    assert passkey is not None
    with started(root, clock) as server:
        assert server.state.rp_id == RP_ID
        assert server.web.rp_id == RP_ID
        assert server.state.port == passkey.port
        assert server.web.socket.getsockname()[1] == passkey.port
    assert (approve_server.REQUEST_TTL, approve_server.IDLE) == (1800, 1800)


def test_the_server_writes_no_log(
    server: ApprovalServer,
    root: Path,
    pk: SoftPasskey,
    capsys: pytest.CaptureFixture[str],
) -> None:
    request_id = new_request(server, run_dir(root))
    page = open_page(server, request_id)
    request(server.web, "GET", f"/approve/{request_id}", host="other.example.com")
    tap(server, pk, request_id, 0, page, flags=no_uv())
    ask(server, run_dir(root))
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


# --- The repeated block of the page loader ------------------------------------


def _page_values() -> dict[str, str]:
    return {"rp_id": RP_ID, "token": "t", "credential_id": "c", "request": "r"}


ITEM_KEYS = (
    "n",
    "kind",
    "name",
    "company",
    "role",
    "hash",
    "text",
    "challenge",
    "state",
    "result",
)


def _item(**change: str) -> dict[str, str]:
    item: dict[str, str] = {key: "x" for key in ITEM_KEYS}
    item.update(change)
    return item


def test_the_page_loader_repeats_and_escapes_the_block() -> None:
    items = [_item(text="<b>one</b>"), _item(text="two & three")]
    text = page("approve", _page_values(), {"targets": items}).body.decode()
    assert text.count('<section class="target"') == 2
    assert "&lt;b&gt;one&lt;/b&gt;" in text
    assert "two &amp; three" in text
    assert "{{" not in text


def test_the_page_loader_refuses_a_block_that_does_not_agree() -> None:
    with pytest.raises(ValueError):
        page("approve", _page_values())
    with pytest.raises(ValueError):
        page("approve", _page_values(), {"targets": [{"n": "0"}]})
    with pytest.raises(ValueError):
        page("approve", _page_values(), {"targets": [_item(extra="x")]})
    with pytest.raises(ValueError):
        page(
            "test",
            {"rp_id": RP_ID, "challenge": "c", "token": "t", "credential_id": "c"},
            {"targets": []},
        )
