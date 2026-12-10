"""`facts passkey enroll` and `facts passkey enroll --test` (W-17.3).

A software passkey (tests/passkey_fakes.py) plays the phone. It talks to the
real server object of the command through tests/web_client.py: the test
replaces only `serve_until()` with a step that sends the phone's requests and
then runs the real loop. No test connects a socket, and no test uses a
pseudo-terminal: the command-level test checks only the terminal refusal, and
the steps below it run through `passkey_enroll_steps()`, as in the W-5 tests.
"""

from __future__ import annotations

import base64
import datetime as dt
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from darzi.cli import main, passkey_enroll_steps
from darzi.config import load_config
from darzi.facts.check import load_run
from darzi.facts.repo import InputError
from darzi.runs import enroll, localweb, signing
from darzi.runs.enroll import (
    CODE_DIGITS,
    CODE_LIMIT,
    ENROLL_FINISH,
    MAX_CODE_TRIES,
    TEST_FINISH,
    EnrollSession,
    PasskeyTestSession,
    check_creation,
    make_test_record,
    passkey_key,
)
from darzi.runs.localweb import LocalServer
from darzi.runs.passkey import (
    AT,
    KEY_TYPE,
    UP,
    UV,
    PasskeyError,
    allowed_signers_line,
    b64url,
    b64url_decode,
    pack_sshsig,
)
from darzi.runs.runs import APPROVAL, content_hash
from darzi.runs.signing import (
    SSH_KEYGEN,
    run_target,
    sig_path,
    verify_approval,
    verify_signature,
)

from .conftest import DATA
from .passkey_fakes import CREATE_FLAGS, ORIGIN, RP_ID, SoftPasskey
from .signing_root import NAMESPACE, SIGNER, setup_signing, signed_copy
from .web_client import Reply, page_values, request

DAY = dt.date(2026, 11, 17)
RUN = "2026-11-17-acme-product-designer"
Phone = Callable[[LocalServer], None]


# --- Fixtures and helpers -----------------------------------------------------


def free_port() -> int:
    """Return a port of 127.0.0.1 that is free now (bind, read, close)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
    return port


def add_passkey_table(root: Path, port: int, credential_id: str | None = None) -> None:
    """Add [approval.passkey] to facts.toml of `root`, as the owner does."""
    text = f'\n[approval.passkey]\nrp_id = "{RP_ID}"\nport = {port}\n'
    if credential_id is not None:
        text += f'credential_id = "{credential_id}"\n'
    with (root / "facts.toml").open("a", encoding="utf-8") as f:
        f.write(text)


def add_line(root: Path, pk: SoftPasskey) -> None:
    """Add the passkey line to allowed_signers of `root`, as the owner does."""
    line = allowed_signers_line(SIGNER, NAMESPACE, pk.point(), RP_ID)
    with (root / "allowed_signers").open("a", encoding="utf-8") as f:
        f.write(line + "\n")


@pytest.fixture(scope="module")
def pk() -> SoftPasskey:
    return SoftPasskey()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A copy of the data root with a test key and the passkey table (no id)."""
    root = tmp_path / "root"
    shutil.copytree(DATA, root)
    setup_signing(root, tmp_path / "keys")
    add_passkey_table(root, free_port())
    return root


@pytest.fixture
def enrolled(root: Path, pk: SoftPasskey) -> Path:
    """The data root after the owner added the line and the credential id."""
    add_line(root, pk)
    toml = root / "facts.toml"
    toml.write_text(
        toml.read_text("utf-8") + f'credential_id = "{b64url(pk.credential_id)}"\n',
        "utf-8",
    )
    return root


def files(root: Path) -> dict[str, bytes]:
    """Return each file of `root` with its bytes."""
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def clock() -> Callable[[], float]:
    """Return a fake clock: 0 for the deadline, then far past it."""
    times = iter([0.0])
    return lambda: next(times, 10.0**9)


def with_phone(monkeypatch: pytest.MonkeyPatch, phone: Phone) -> list[LocalServer]:
    """Run `phone` on the server of the command before the real serve loop."""
    real = LocalServer.serve_until
    servers: list[LocalServer] = []

    def serve(
        self: LocalServer,
        done: Callable[[], bool],
        deadline: float,
        clock: Callable[[], float] = lambda: 0.0,
    ) -> bool:
        servers.append(self)
        phone(self)
        return real(self, done, deadline, clock)

    monkeypatch.setattr(LocalServer, "serve_until", serve)
    return servers


def run(root: Path, test: bool = False, as_json: bool = False) -> int:
    return passkey_enroll_steps(root, test, as_json, DAY, clock=clock())


def code_of(server: LocalServer) -> str:
    """Return the one-time code of the enroll session: the owner reads it."""
    return cast(EnrollSession, server.session).code


def enroll_phone(
    pk: SoftPasskey, change: Callable[[bytes], dict[str, Any]] | None = None
) -> tuple[Phone, list[Reply]]:
    """Return a phone that makes the passkey, and the list of its replies."""
    replies: list[Reply] = []

    def phone(server: LocalServer) -> None:
        values = page_values(request(server, "GET", "/enroll"))
        challenge = b64url_decode(values["challenge"])
        body = change(challenge) if change else pk.creation(challenge)
        body = {"token": values["token"], "code": code_of(server), **body}
        replies.append(request(server, "POST", ENROLL_FINISH, body=body))

    return phone, replies


def signing_phone(pk: SoftPasskey, **kwargs: Any) -> tuple[Phone, list[Reply]]:
    """Return a phone that signs the test record, and the list of its replies."""
    replies: list[Reply] = []

    def phone(server: LocalServer) -> None:
        values = page_values(request(server, "GET", "/test"))
        options = dict(kwargs)
        raw_id = options.pop("raw_id", None)
        options.setdefault("challenge", values["challenge"])
        body = pk.get_body(b"", NAMESPACE, **options)
        if raw_id is not None:
            body["rawId"] = b64url(raw_id)
        body = {"token": values["token"], **body}
        replies.append(request(server, "POST", TEST_FINISH, body=body))

    return phone, replies


def printed_line(out: str) -> str:
    lines = out.splitlines()
    return lines[lines.index("The passkey is made. Line for allowed_signers:") + 1]


def keygen_fingerprint(tmp_path: Path, line: str) -> str:
    fields = line.split()
    pub = tmp_path / "printed.pub"
    pub.write_text(f"{fields[2]} {fields[3]} test\n", "utf-8")
    result = subprocess.run(
        [SSH_KEYGEN, "-l", "-f", str(pub)], capture_output=True, check=True
    )
    return result.stdout.decode().split()[1]


# --- The terminal test --------------------------------------------------------


@pytest.mark.parametrize("args", [[], ["--test"]])
def test_enroll_refuses_without_a_terminal(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))

    def no_server(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a server started")

    monkeypatch.setattr(LocalServer, "__init__", no_server)
    before = files(root)
    assert main(["passkey", "enroll", *args, "--repo", str(root)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "stdin is not a terminal" in captured.err
    assert files(root) == before


def test_the_terminal_test_comes_before_each_file_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    missing = tmp_path / "missing"
    assert main(["passkey", "enroll", "--repo", str(missing)]) == 1
    assert "stdin is not a terminal" in capsys.readouterr().err


def test_enroll_needs_a_subcommand(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["passkey"])
    assert exc.value.code == 2


# --- Enrollment ---------------------------------------------------------------


def test_enroll_prints_the_line_the_fingerprint_and_the_id(
    root: Path,
    pk: SoftPasskey,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    phone, replies = enroll_phone(pk)
    servers = with_phone(monkeypatch, phone)
    before = files(root)
    assert run(root) == 0
    out = capsys.readouterr().out
    [server] = servers
    code = code_of(server)
    assert out.startswith(f"Open https://{RP_ID}/enroll on the phone and make")
    assert out.splitlines()[0].endswith(f"Code: {code} (type it on the phone).")
    line = printed_line(out)
    assert line == allowed_signers_line(SIGNER, NAMESPACE, pk.point(), RP_ID)
    assert line.startswith(f'{SIGNER} namespaces="{NAMESPACE}" {KEY_TYPE} ')
    fp = keygen_fingerprint(tmp_path, line)
    assert f"Fingerprint: {fp}\n" in out
    assert f"Credential id: {b64url(pk.credential_id)}\n" in out
    assert f'credential_id = "{b64url(pk.credential_id)}"' in out
    assert "facts passkey enroll --test" in out
    assert [r.status for r in replies] == [200]
    assert replies[0].json()["ok"] is True
    # Nothing was written, and the server is closed.
    assert files(root) == before
    assert server.socket.fileno() == -1


def test_enroll_json(
    root: Path,
    pk: SoftPasskey,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    phone, _ = enroll_phone(pk)
    with_phone(monkeypatch, phone)
    assert passkey_enroll_steps(root, False, True, DAY, clock=clock()) == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data == {
        "schema_version": 1,
        "allowed_signers_line": allowed_signers_line(
            SIGNER, NAMESPACE, pk.point(), RP_ID
        ),
        "fingerprint": data["fingerprint"],
        "credential_id": b64url(pk.credential_id),
    }
    assert data["fingerprint"].startswith("SHA256:")
    assert f"https://{RP_ID}/enroll" in captured.err


def _other_curve_spki() -> bytes:
    key = ec.generate_private_key(ec.SECP384R1())
    return key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def _compressed_spki(pk: SoftPasskey) -> bytes:
    point = pk.key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.CompressedPoint
    )
    return bytes.fromhex("3039301306072a8648ce3d020106082a8648ce3d030107032200") + point


BAD_CREATIONS: dict[str, Callable[[SoftPasskey, bytes], dict[str, Any]]] = {
    "wrong-challenge": lambda pk, c: pk.creation(os.urandom(32)),
    "other-host": lambda pk, c: pk.creation(c, origin="https://other.example.com"),
    "origin-port": lambda pk, c: pk.creation(c, origin=f"{ORIGIN}:8765"),
    "origin-http": lambda pk, c: pk.creation(c, origin=f"http://{RP_ID}"),
    "type-get": lambda pk, c: pk.creation(c, kind="webauthn.get"),
    "cross-origin": lambda pk, c: pk.creation(c, extra={"crossOrigin": True}),
    "top-origin": lambda pk, c: pk.creation(c, extra={"topOrigin": ORIGIN}),
    "rp-id-hash": lambda pk, c: pk.creation(c, rp_hash_of="other.example.com"),
    "no-uv": lambda pk, c: pk.creation(c, flags=CREATE_FLAGS & ~UV),
    "no-up": lambda pk, c: pk.creation(c, flags=CREATE_FLAGS & ~UP),
    "no-at": lambda pk, c: pk.creation(c, flags=CREATE_FLAGS & ~AT),
    "attested-id": lambda pk, c: pk.creation(c, attested_id=os.urandom(32)),
    "short-id": lambda pk, c: pk.creation(c, attested_id=b"x" * 8, raw_id=b"x" * 8),
    "eddsa": lambda pk, c: pk.creation(c, algorithm=-8),
    "rs256": lambda pk, c: pk.creation(c, algorithm=-257),
    "alg-text": lambda pk, c: pk.creation(c, algorithm="-7"),
    "other-curve": lambda pk, c: pk.creation(c, spki=_other_curve_spki()),
    "compressed": lambda pk, c: pk.creation(c, spki=_compressed_spki(pk)),
    "extra-key": lambda pk, c: {**pk.creation(c), "attestationObject": "AA"},
    "padded": lambda pk, c: {**pk.creation(c), "rawId": b64url(pk.credential_id) + "="},
    "duplicate-in-client-data": lambda pk, c: {
        **pk.creation(c),
        "clientDataJSON": b64url(
            b'{"type":"webauthn.create","challenge":"'
            + b64url(c).encode()
            + b'","origin":"'
            + ORIGIN.encode()
            + b'","type":"webauthn.create"}'
        ),
    },
}


@pytest.mark.parametrize("case", sorted(BAD_CREATIONS))
def test_a_bad_creation_response_prints_no_line(
    root: Path,
    pk: SoftPasskey,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    phone, replies = enroll_phone(pk, lambda c: BAD_CREATIONS[case](pk, c))
    with_phone(monkeypatch, phone)
    before = files(root)
    assert run(root) == 1
    captured = capsys.readouterr()
    assert "Line for allowed_signers" not in captured.out
    assert KEY_TYPE not in captured.out + captured.err
    assert "no passkey was made: " in captured.err
    assert captured.err.rstrip().endswith("Nothing was written.")
    assert [r.status for r in replies] == [400]
    assert files(root) == before


Send = Callable[[LocalServer, dict[str, Any]], Reply]
REFUSED_POSTS: dict[str, Send] = {
    "wrong-token": lambda s, body: request(
        s, "POST", ENROLL_FINISH, body={**body, "token": "x"}
    ),
    "duplicate-key": lambda s, body: request(
        s,
        "POST",
        ENROLL_FINISH,
        data=json.dumps(body).encode()[:-1] + b', "token": "x"}',
    ),
    "over-64-kib": lambda s, body: request(
        s, "POST", ENROLL_FINISH, body={**body, "pad": "x" * 70000}
    ),
    "no-origin": lambda s, body: request(
        s, "POST", ENROLL_FINISH, body=body, origin=None
    ),
    "wrong-host": lambda s, body: request(
        s, "POST", ENROLL_FINISH, body=body, host="127.0.0.1:8765"
    ),
}


@pytest.mark.parametrize("case", sorted(REFUSED_POSTS))
def test_a_refused_post_does_not_end_the_session_and_the_time_limit_does(
    root: Path,
    pk: SoftPasskey,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    send = REFUSED_POSTS[case]
    replies: list[Reply] = []

    def phone(server: LocalServer) -> None:
        values = page_values(request(server, "GET", "/enroll"))
        body = pk.creation(b64url_decode(values["challenge"]))
        body["token"] = values["token"]
        body["code"] = code_of(server)
        replies.append(send(server, body))

    servers = with_phone(monkeypatch, phone)
    before = files(root)
    assert run(root) == 1
    captured = capsys.readouterr()
    assert [r.status for r in replies] in ([400], [403])
    assert "Line for allowed_signers" not in captured.out
    assert captured.err.rstrip().endswith(
        "facts passkey enroll: no passkey was made. Nothing was written."
    )
    assert files(root) == before
    [server] = servers
    assert server.socket.fileno() == -1


def test_the_time_limit_closes_the_server(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    servers = with_phone(monkeypatch, lambda _server: None)
    assert run(root) == 1
    assert "no passkey was made. Nothing was written." in capsys.readouterr().err
    [server] = servers
    assert server.socket.fileno() == -1
    passkey = load_config(root).passkey
    assert passkey is not None
    # The port is free again.
    LocalServer(
        passkey.port, RP_ID, EnrollSession(RP_ID, SIGNER, NAMESPACE)
    ).server_close()


def test_ctrl_c_stops_with_nothing_written(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def stop(_server: LocalServer) -> None:
        raise KeyboardInterrupt

    servers = with_phone(monkeypatch, stop)
    before = files(root)
    assert run(root) == 1
    assert "no passkey was made. Nothing was written." in capsys.readouterr().err
    assert files(root) == before
    assert servers[0].socket.fileno() == -1


def test_a_second_post_after_a_success_is_refused(pk: SoftPasskey) -> None:
    session = EnrollSession(RP_ID, SIGNER, NAMESPACE)
    body = {
        "token": session.token,
        "code": session.code,
        **pk.creation(session.challenge),
    }
    first = session.post(ENROLL_FINISH, body)
    assert first is not None and first.status == 200
    result = session.result
    second = session.post(ENROLL_FINISH, body)
    assert second is not None and second.status == 409
    assert session.result == result and session.error is None


def test_a_failed_post_ends_the_session(pk: SoftPasskey) -> None:
    session = EnrollSession(RP_ID, SIGNER, NAMESPACE)
    bad = {"token": session.token, "code": session.code}
    bad.update(pk.creation(os.urandom(32)))
    good = {"token": session.token, "code": session.code}
    good.update(pk.creation(session.challenge))
    first = session.post(ENROLL_FINISH, bad)
    assert first is not None and first.status == 400
    assert session.done() and session.result is None
    second = session.post(ENROLL_FINISH, good)
    assert second is not None and second.status == 409
    assert session.result is None


def test_each_session_has_a_new_challenge_and_token() -> None:
    a = EnrollSession(RP_ID, SIGNER, NAMESPACE)
    b = EnrollSession(RP_ID, SIGNER, NAMESPACE)
    assert len(a.challenge) == 32
    assert a.challenge != b.challenge and a.token != b.token


# --- The one-time code --------------------------------------------------------


def _with_code(session: EnrollSession, pk: SoftPasskey, code: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"token": session.token, **pk.creation(session.challenge)}
    if code is not None:
        body["code"] = code
    return body


def test_each_session_has_a_new_code_of_six_digits() -> None:
    codes = {EnrollSession(RP_ID, SIGNER, NAMESPACE).code for _ in range(20)}
    assert len(codes) > 1
    assert all(len(c) == CODE_DIGITS and c.isascii() and c.isdigit() for c in codes)


def test_the_code_is_never_in_the_page() -> None:
    session = EnrollSession(RP_ID, SIGNER, NAMESPACE)
    srv = LocalServer(0, RP_ID, session)
    try:
        reply = request(srv, "GET", "/enroll")
    finally:
        srv.server_close()
    assert reply.status == 200
    assert session.code not in reply.text()
    assert "code" not in page_values(reply)


@pytest.mark.parametrize("code", ["wrong", "missing", "number", "padded"])
def test_a_wrong_or_missing_code_is_refused_and_the_session_stays_open(
    pk: SoftPasskey, code: str
) -> None:
    session = EnrollSession(RP_ID, SIGNER, NAMESPACE)
    given = {
        "wrong": f"{(int(session.code) + 1) % 10**CODE_DIGITS:0{CODE_DIGITS}d}",
        "missing": None,
        "number": int(session.code),
        "padded": session.code + " ",
    }[code]
    reply = session.post(ENROLL_FINISH, _with_code(session, pk, given))
    assert reply is not None and reply.status == 403
    data = json.loads(reply.body)
    assert data["ok"] is False and data["retry"] is True
    assert not session.done() and session.wrong_codes == 1
    # The same passkey, now with the right code, is accepted.
    good = session.post(ENROLL_FINISH, _with_code(session, pk, session.code))
    assert good is not None and good.status == 200
    assert session.result is not None


def test_the_right_code_is_accepted(pk: SoftPasskey) -> None:
    session = EnrollSession(RP_ID, SIGNER, NAMESPACE)
    reply = session.post(ENROLL_FINISH, _with_code(session, pk, session.code))
    assert reply is not None and reply.status == 200
    assert session.result is not None and session.wrong_codes == 0


def test_the_code_comes_after_the_token(pk: SoftPasskey) -> None:
    session = EnrollSession(RP_ID, SIGNER, NAMESPACE)
    body = {**_with_code(session, pk, "000000"), "token": "x"}
    reply = session.post(ENROLL_FINISH, body)
    assert reply is not None and reply.status == 403
    assert session.wrong_codes == 0


def test_five_wrong_codes_end_the_session(pk: SoftPasskey) -> None:
    session = EnrollSession(RP_ID, SIGNER, NAMESPACE)
    wrong = f"{(int(session.code) + 1) % 10**CODE_DIGITS:0{CODE_DIGITS}d}"
    for n in range(1, MAX_CODE_TRIES):
        reply = session.post(ENROLL_FINISH, _with_code(session, pk, wrong))
        assert reply is not None and reply.status == 403
        assert not session.done() and session.wrong_codes == n
    last = session.post(ENROLL_FINISH, _with_code(session, pk, wrong))
    assert last is not None and last.status == 403
    assert "retry" not in json.loads(last.body)
    assert session.done() and session.result is None
    assert session.error == CODE_LIMIT
    after = session.post(ENROLL_FINISH, _with_code(session, pk, session.code))
    assert after is not None and after.status == 409
    assert session.result is None


def test_five_wrong_codes_print_no_line(
    root: Path,
    pk: SoftPasskey,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    replies: list[Reply] = []

    def phone(server: LocalServer) -> None:
        values = page_values(request(server, "GET", "/enroll"))
        body = pk.creation(b64url_decode(values["challenge"]))
        code = code_of(server)
        wrong = f"{(int(code) + 1) % 10**CODE_DIGITS:0{CODE_DIGITS}d}"
        for _ in range(MAX_CODE_TRIES):
            body = {**body, "token": values["token"], "code": wrong}
            replies.append(request(server, "POST", ENROLL_FINISH, body=body))

    with_phone(monkeypatch, phone)
    before = files(root)
    assert run(root) == 1
    captured = capsys.readouterr()
    assert [r.status for r in replies] == [403] * MAX_CODE_TRIES
    assert "Line for allowed_signers" not in captured.out
    assert KEY_TYPE not in captured.out + captured.err
    assert captured.err.rstrip().endswith(
        f"no passkey was made: {CODE_LIMIT}. Nothing was written."
    )
    assert files(root) == before


def test_check_creation_returns_the_point_and_the_id(pk: SoftPasskey) -> None:
    challenge = os.urandom(32)
    point, raw_id = check_creation(pk.creation(challenge), challenge, RP_ID)
    assert point == pk.point() and raw_id == pk.credential_id
    long_pk = SoftPasskey(credential_id=os.urandom(1023))
    assert check_creation(long_pk.creation(challenge), challenge, RP_ID)[1] == (
        long_pk.credential_id
    )
    with pytest.raises(PasskeyError, match="credential id"):
        long = os.urandom(1024)
        check_creation(
            pk.creation(challenge, attested_id=long, raw_id=long), challenge, RP_ID
        )


def test_the_passkey_user_name_has_no_personal_data() -> None:
    text = (Path(enroll.__file__).parent / "pages" / "enroll.html").read_text("utf-8")
    assert 'name: "darzi-approval"' in text
    assert 'displayName: "darzi approval"' in text
    assert "alg: -7" in text and "alg: -257" not in text and "alg: -8" not in text
    assert 'userVerification: "required"' in text
    assert 'residentKey: "required"' in text


# --- Refusals before the server -----------------------------------------------


def test_no_passkey_table_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "root"
    shutil.copytree(DATA, root)
    setup_signing(root, tmp_path / "keys")
    assert run(root) == 1
    assert (
        "the passkey path is off: add [approval.passkey] to facts.toml"
        in capsys.readouterr().err
    )


def test_a_bad_passkey_table_is_invalid_input(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with (root / "facts.toml").open("a", encoding="utf-8") as f:
        f.write('bind = "0.0.0.0"\n')
    assert run(root) == 2
    assert "unknown key bind" in capsys.readouterr().err


def test_bad_approval_settings_are_refused(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (root / "allowed_signers").unlink()
    assert run(root) == 1
    assert "allowed_signers" in capsys.readouterr().err


def test_a_port_in_use_is_refused(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    passkey = load_config(root).passkey
    assert passkey is not None
    port = passkey.port
    with_phone(monkeypatch, lambda _server: pytest.fail("the server ran"))
    with socket.socket() as other:
        other.bind(("127.0.0.1", port))
        other.listen()
        assert run(root) == 1
    err = capsys.readouterr().err
    assert f"port {port} is in use. Stop the other program, or set another port" in err


# --- The passkey test ---------------------------------------------------------


@pytest.fixture
def made_folders(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Path]]:
    folders: list[Path] = []
    real = tempfile.mkdtemp

    def spy(*args: Any, **kwargs: Any) -> str:
        folder = real(*args, **kwargs)
        folders.append(Path(folder))
        return folder

    monkeypatch.setattr(signing.tempfile, "mkdtemp", spy)
    yield folders


def test_the_passkey_test_passes(
    enrolled: Path,
    pk: SoftPasskey,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    made_folders: list[Path],
) -> None:
    phone, replies = signing_phone(pk)
    servers = with_phone(monkeypatch, phone)
    before = files(enrolled)
    assert run(enrolled, test=True) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"Open https://{RP_ID}/test on the phone and sign")
    line = allowed_signers_line(SIGNER, NAMESPACE, pk.point(), RP_ID)
    fp = keygen_fingerprint(tmp_path, line)
    assert (
        f"The passkey signed the test record. ssh-keygen accepted it for the "
        f"signer {SIGNER}. Key: {fp}." in out
    )
    assert [r.status for r in replies] == [200]
    assert files(enrolled) == before
    assert made_folders and all(not f.exists() for f in made_folders)
    assert all(not f.is_relative_to(enrolled) for f in made_folders)
    assert servers[0].socket.fileno() == -1


def test_the_passkey_test_json(
    enrolled: Path,
    pk: SoftPasskey,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    phone, _ = signing_phone(pk)
    with_phone(monkeypatch, phone)
    assert passkey_enroll_steps(enrolled, True, True, DAY, clock=clock()) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["schema_version"] == 1 and data["test"] == "passed"
    assert data["signer"] == SIGNER and data["fingerprint"].startswith("SHA256:")


def test_the_test_page_states_the_device_rule(enrolled: Path, pk: SoftPasskey) -> None:
    session = _test_session(enrolled, pk)
    server = LocalServer(0, RP_ID, session)
    try:
        reply = request(server, "GET", "/test")
    finally:
        server.server_close()
    assert (
        "Approve on the phone only. Cancel each passkey prompt for this site on "
        "the desktop." in reply.text()
    )
    values = page_values(reply)
    assert values["credential-id"] == b64url(pk.credential_id)
    assert values["rp-id"] == RP_ID


def test_the_test_needs_a_credential_id(
    root: Path, pk: SoftPasskey, capsys: pytest.CaptureFixture[str]
) -> None:
    add_line(root, pk)
    assert run(root, test=True) == 1
    err = capsys.readouterr().err
    assert "[approval.passkey] has no credential_id" in err


def test_the_test_needs_the_passkey_line(
    root: Path, pk: SoftPasskey, capsys: pytest.CaptureFixture[str]
) -> None:
    with (root / "facts.toml").open("a", encoding="utf-8") as f:
        f.write(f'credential_id = "{b64url(pk.credential_id)}"\n')
    assert run(root, test=True) == 1
    err = capsys.readouterr().err
    assert "has no passkey key" in err and "Add the line" in err


def test_the_test_refuses_two_passkey_lines(
    enrolled: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_line(enrolled, SoftPasskey())
    assert run(enrolled, test=True) == 1
    assert "more than one passkey key" in capsys.readouterr().err


Make = Callable[[SoftPasskey], tuple[Phone, list[Reply]]]
BAD_ASSERTIONS: dict[str, tuple[Make, str]] = {
    "no-uv": (lambda pk: signing_phone(pk, flags=0x1D & ~UV), "no user verification"),
    "no-up": (lambda pk: signing_phone(pk, flags=0x1D & ~UP), "no user presence"),
    "key-not-listed": (
        lambda pk: signing_phone(SoftPasskey(credential_id=pk.credential_id)),
        "ssh-keygen does not accept it",
    ),
    "other-credential": (
        lambda pk: signing_phone(pk, raw_id=os.urandom(32)),
        "the assertion is from another passkey",
    ),
    "origin": (
        lambda pk: signing_phone(pk, origin="https://other.example.com"),
        "not from the origin",
    ),
    "challenge": (
        lambda pk: signing_phone(pk, challenge=b64url(os.urandom(64))),
        "different challenge",
    ),
}


@pytest.mark.parametrize("case", sorted(BAD_ASSERTIONS))
def test_a_bad_test_assertion_fails(
    enrolled: Path,
    pk: SoftPasskey,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    made_folders: list[Path],
    case: str,
) -> None:
    make, reason = BAD_ASSERTIONS[case]
    phone, replies = make(pk)
    with_phone(monkeypatch, phone)
    before = files(enrolled)
    assert run(enrolled, test=True) == 1
    captured = capsys.readouterr()
    assert "The passkey signed" not in captured.out
    assert "the test record was not signed: " in captured.err
    assert reason in captured.err
    assert [r.status for r in replies] == [400]
    assert files(enrolled) == before
    assert all(not f.exists() for f in made_folders)


def _test_session(root: Path, pk: SoftPasskey) -> PasskeyTestSession:
    config = load_config(root)
    assert config.passkey is not None and config.passkey.credential_id is not None
    blob = passkey_key(root, config.approval, RP_ID)
    assert blob == pk.blob()
    return PasskeyTestSession(
        root, config.approval, RP_ID, config.passkey.credential_id, blob, DAY
    )


def test_the_test_record_is_never_an_approval(tmp_path: Path, pk: SoftPasskey) -> None:
    root = signed_copy(tmp_path)
    add_line(root, pk)
    add_passkey_table(root, free_port(), b64url(pk.credential_id))
    session = _test_session(root, pk)
    record = session.record
    parsed = json.loads(record)
    assert parsed["kind"] == "passkey-test" and parsed["target"] == ""
    assert parsed["date"] == DAY.isoformat() and parsed["signer"] == SIGNER
    a = pk.assertion(record, NAMESPACE)
    armored = pack_sshsig(pk.blob(), NAMESPACE, a.auth_data, a.client_json, a.signature)
    allowed = root / "allowed_signers"
    # The signature itself is good: only the record keeps it from approving.
    assert verify_signature(allowed, SIGNER, NAMESPACE, armored, record).approved
    run_dir = root / "applications" / RUN
    selection = root / "selections" / "ux.yaml"
    assert (
        main(["export", str(selection), "--run", str(run_dir), "--repo", str(root)])
        == 0
    )
    shutil.copy(run_dir / "base.json", run_dir / "tailored.json")
    (run_dir / "cover_letter.md").write_text("Dear team,\nI design forms.\n", "utf-8")
    (run_dir / APPROVAL).write_bytes(record)
    sig_path(run_dir / APPROVAL).write_bytes(armored)
    loaded = load_run(run_dir)
    digest = content_hash(loaded.tailored, loaded.letter)
    settings = load_config(root).approval
    reasons = {
        "run": "the approval record is not for a run",
        "passkey-test": "'passkey-test' is not a kind of approval",
    }
    for kind, reason in reasons.items():
        verdict = verify_approval(
            root,
            settings,
            kind,
            run_target(run_dir),
            run_dir / APPROVAL,
            digest,
            target_path=run_dir,
        )
        assert verdict.approved is False
        assert verdict.reason == reason
    # Not even with the hash of the record in place of the content hash.
    verdict = verify_approval(
        root,
        settings,
        "run",
        run_target(run_dir),
        run_dir / APPROVAL,
        parsed["content_hash"],
        target_path=run_dir,
    )
    assert verdict.approved is False
    assert verdict.reason == reasons["run"]


def test_each_test_record_has_a_new_nonce() -> None:
    a = json.loads(make_test_record(DAY, SIGNER))
    b = json.loads(make_test_record(DAY, SIGNER))
    assert a["content_hash"] != b["content_hash"]
    assert len(a["content_hash"]) == 64
    assert set(a) == {
        "schema_version",
        "kind",
        "target",
        "date",
        "content_hash",
        "signer",
    }


def test_passkey_key_refuses_bad_settings(root: Path) -> None:
    settings = load_config(root).approval
    with pytest.raises(InputError, match="has no passkey key"):
        passkey_key(root, settings, RP_ID)


# --- Modules ------------------------------------------------------------------


def test_enroll_writes_no_file_and_reads_no_environment() -> None:
    for module in (enroll, localweb):
        text = Path(module.__file__ or "").read_text("utf-8")
        for word in (
            "os.environ",
            "getenv",
            "write_text",
            "write_bytes",
            ".open(",
            "allowed_signers_path(repo, settings).write",
        ):
            assert word not in text, (module.__name__, word)


def test_the_line_is_base64_of_the_key_blob(pk: SoftPasskey) -> None:
    line = allowed_signers_line(SIGNER, NAMESPACE, pk.point(), RP_ID)
    assert base64.b64decode(line.split()[3]) == pk.blob()
