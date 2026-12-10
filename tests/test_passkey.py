"""Passkey approval: the byte functions, the UV rule and the write step (W-17.2).

A software passkey (tests/passkey_fakes.py) makes the assertions. Each test
uses a temporary copy of the synthetic data root with an ed25519 test key and
the passkey key in `allowed_signers`.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import inspect
import os
import re
import shutil
import stat
import struct
import subprocess
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from darzi.cli import main
from darzi.config import Approval, load_config
from darzi.facts.check import load_run
from darzi.facts.repo import InputError
from darzi.facts.selection import is_approved, load_selection, selection_hash
from darzi.runs import passkey, signing
from darzi.runs.approve import passkey_blob, record_and_sign_passkey, run_is_approved
from darzi.runs.passkey import (
    ED,
    KEY_TYPE,
    P256_N,
    SIG_TYPE,
    UP,
    UV,
    Assertion,
    PasskeyError,
    allowed_signers_line,
    b64url,
    challenge,
    check_assertion,
    find_passkey_key,
    fingerprint,
    key_blob,
    pack_sshsig,
    parse_der_signature,
    parse_key_blob,
    point_from_spki,
    signature_flags,
    signed_data,
)
from darzi.runs.runs import APPROVAL, content_hash
from darzi.runs.signing import (
    SSH_KEYGEN,
    Verdict,
    record_bytes,
    run_target,
    selection_record,
    sig_path,
    verify_approval,
)

from .passkey_fakes import ORIGIN, RP_ID, SPIKE_FLAGS, SoftPasskey, no_up, no_uv
from .signing_root import (
    NAMESPACE,
    SIGNER,
    approve,
    signature_verifies,
    signed_copy,
)

SRC = Path(__file__).resolve().parents[1] / "src" / "darzi"
DAY = dt.date(2026, 11, 17)
RUN = "2026-11-17-acme-product-designer"


# --- Fixtures and helpers -----------------------------------------------------


@pytest.fixture(scope="module")
def pk() -> SoftPasskey:
    """The passkey whose key is in `allowed_signers`."""
    return SoftPasskey()


@pytest.fixture
def root(tmp_path: Path, pk: SoftPasskey) -> Path:
    """A signed copy of the data root; `allowed_signers` also has the passkey."""
    root = signed_copy(tmp_path)
    line = allowed_signers_line(SIGNER, NAMESPACE, pk.point(), RP_ID)
    with (root / "allowed_signers").open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    return root


@pytest.fixture
def run_dir(root: Path) -> Path:
    """A run folder with tailored.json = base.json and a letter, not approved."""
    run = root / "applications" / RUN
    selection = root / "selections" / "ux.yaml"
    assert main(["export", str(selection), "--run", str(run), "--repo", str(root)]) == 0
    shutil.copy(run / "base.json", run / "tailored.json")
    (run / "cover_letter.md").write_text("Dear team,\nI design forms.\n", "utf-8")
    return run


def _settings(root: Path) -> Approval:
    return load_config(root).approval


def _ux(root: Path) -> Path:
    return root / "selections" / "ux.yaml"


def _ux_hash(root: Path) -> str:
    return selection_hash(load_selection(_ux(root)))


def _ux_data(root: Path, digest: str | None = None) -> bytes:
    return record_bytes("selection", "ux", DAY, digest or _ux_hash(root), SIGNER)


def _ux_verdict(root: Path) -> Verdict:
    path = _ux(root)
    return is_approved(root, _settings(root), path, load_selection(path))


def _sign_ux(
    root: Path,
    assertion: Assertion,
    data: bytes | None = None,
    digest: str | None = None,
) -> Verdict:
    record = selection_record(_ux(root))
    return record_and_sign_passkey(
        root,
        _settings(root),
        "selection",
        "ux",
        record,
        data if data is not None else _ux_data(root),
        digest or _ux_hash(root),
        assertion,
        RP_ID,
        target_path=_ux(root),
    )


def _clear_ux(root: Path) -> None:
    record = selection_record(_ux(root))
    record.unlink()
    sig_path(record).unlink()


def _refused(root: Path, assertion: Assertion, message: str, **kwargs: Any) -> None:
    """The write step refuses, no file stays, and ux is not approved."""
    _clear_ux(root)
    with pytest.raises(InputError, match=message):
        _sign_ux(root, assertion, **kwargs)
    record = selection_record(_ux(root))
    assert not record.exists() and not sig_path(record).exists()
    assert _ux_verdict(root).approved is False


def _keygen_fingerprint(tmp_path: Path, blob: bytes) -> str:
    pub = tmp_path / "passkey.pub"
    pub.write_text(f"{KEY_TYPE} {base64.b64encode(blob).decode()} test\n", "utf-8")
    result = subprocess.run(
        [SSH_KEYGEN, "-l", "-f", str(pub)], capture_output=True, check=True
    )
    return result.stdout.decode().split()[1]


def _write_pair(root: Path, data: bytes, armored: bytes) -> Path:
    record = selection_record(_ux(root))
    record.write_bytes(data)
    sig_path(record).write_bytes(armored)
    return record


def _string(value: bytes | str) -> bytes:
    raw = value.encode() if isinstance(value, str) else value
    return struct.pack(">I", len(raw)) + raw


def _mpint(value: int) -> bytes:
    return _string(value.to_bytes((value.bit_length() + 8) // 8, "big"))


def _armor(blob: bytes) -> bytes:
    text = base64.b64encode(blob).decode()
    lines = [text[i : i + 70] for i in range(0, len(text), 70)]
    body = "\n".join(lines)
    return (
        f"-----BEGIN SSH SIGNATURE-----\n{body}\n-----END SSH SIGNATURE-----\n".encode()
    )


def _sshsig(blob: bytes, inner: bytes, version: int = 1) -> bytes:
    return (
        b"SSHSIG"
        + struct.pack(">I", version)
        + _string(blob)
        + _string(NAMESPACE)
        + _string(b"")
        + _string("sha512")
        + _string(inner)
    )


def _plain_sk_sig(pk: SoftPasskey, data: bytes, flags: int) -> bytes:
    """An SSHSIG of type sk-ecdsa-sha2-nistp256@openssh.com (no WebAuthn)."""
    app_hash = hashlib.sha256(pk.rp_id.encode()).digest()
    message_hash = hashlib.sha256(signed_data(data, NAMESPACE)).digest()
    signed = app_hash + bytes([flags]) + struct.pack(">I", 0) + message_hash
    r, s = parse_der_signature(pk.sign(signed))
    inner = (
        _string(KEY_TYPE)
        + _string(_mpint(r) + _mpint(s))
        + bytes([flags])
        + struct.pack(">I", 0)
    )
    return _armor(_sshsig(pk.blob(), inner))


# --- The good case ------------------------------------------------------------


def test_a_packed_signature_passes_ssh_keygen(root: Path, pk: SoftPasskey) -> None:
    data = _ux_data(root)
    a = pk.assertion(data, NAMESPACE)
    record = _write_pair(
        root,
        data,
        pack_sshsig(pk.blob(), NAMESPACE, a.auth_data, a.client_json, a.signature),
    )
    assert signature_verifies(root, record)


def test_a_selection_approved_with_the_passkey(
    root: Path, pk: SoftPasskey, tmp_path: Path
) -> None:
    _clear_ux(root)
    data = _ux_data(root)
    verdict = _sign_ux(root, pk.assertion(data, NAMESPACE))
    assert verdict.approved is True
    assert verdict.fingerprint == fingerprint(pk.blob())
    assert verdict.fingerprint == _keygen_fingerprint(tmp_path, pk.blob())
    record = selection_record(_ux(root))
    assert record.read_bytes() == data
    assert _ux_verdict(root) == verdict
    assert signature_flags(sig_path(record).read_bytes()) == (SIG_TYPE, SPIKE_FLAGS)


def test_a_run_approved_with_the_passkey(
    root: Path, run_dir: Path, pk: SoftPasskey
) -> None:
    run = load_run(run_dir)
    digest = content_hash(run.tailored, run.letter)
    data = record_bytes("run", run_target(run_dir), DAY, digest, SIGNER)
    verdict = record_and_sign_passkey(
        root,
        _settings(root),
        "run",
        run_target(run_dir),
        run_dir / APPROVAL,
        data,
        digest,
        pk.assertion(data, NAMESPACE),
        RP_ID,
        target_path=run_dir,
    )
    assert verdict.approved and verdict.fingerprint == fingerprint(pk.blob())
    assert run_is_approved(root, _settings(root), run_dir, run) == verdict


def test_the_old_key_and_the_passkey_both_approve(root: Path, pk: SoftPasskey) -> None:
    # corporate-tech stays signed by the ed25519 key; ux is signed by the passkey.
    path = root / "selections" / "corporate-tech.yaml"
    old = is_approved(root, _settings(root), path, load_selection(path))
    _clear_ux(root)
    new = _sign_ux(root, pk.assertion(_ux_data(root), NAMESPACE))
    assert old.approved and new.approved
    assert old.fingerprint != new.fingerprint


def test_the_spike_flags_and_37_bytes_pack_and_verify(
    root: Path, pk: SoftPasskey
) -> None:
    _clear_ux(root)
    a = pk.assertion(_ux_data(root), NAMESPACE, flags=0x1D, counter=0)
    assert len(a.auth_data) == 37
    assert _sign_ux(root, a).approved


def test_extensions_and_a_counter_pack_and_verify(root: Path, pk: SoftPasskey) -> None:
    _clear_ux(root)
    # A CBOR map {"credProtect": 2}.
    ext = b"\xa1\x6bcredProtect\x02"
    a = pk.assertion(
        _ux_data(root), NAMESPACE, flags=SPIKE_FLAGS | ED, counter=7, extensions=ext
    )
    assert _sign_ux(root, a).approved


def test_a_cross_origin_false_key_is_accepted(root: Path, pk: SoftPasskey) -> None:
    # Chrome adds "crossOrigin":false after the three keys.
    _clear_ux(root)
    a = pk.assertion(_ux_data(root), NAMESPACE, extra={"crossOrigin": False})
    assert _sign_ux(root, a).approved


def test_a_new_passkey_approval_replaces_the_old_pair(
    root: Path, pk: SoftPasskey
) -> None:
    # The ed25519 pair of ux is there; the passkey step removes it first.
    assert _ux_verdict(root).approved
    verdict = _sign_ux(root, pk.assertion(_ux_data(root), NAMESPACE))
    assert verdict.fingerprint == fingerprint(pk.blob())


# --- The write step refuses ---------------------------------------------------


def test_no_uv_is_refused_before_a_file_is_written(root: Path, pk: SoftPasskey) -> None:
    a = pk.assertion(_ux_data(root), NAMESPACE, flags=no_uv())
    # The message of check_assertion(), not the one of the UV rule.
    message = "cannot sign: the assertion has no user verification (flag UV). "
    _refused(root, a, re.escape(message + "Nothing is approved."))


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"flags": no_uv()}, "no user verification \\(flag UV\\)"),
        ({"flags": no_up()}, "no user presence"),
        ({"origin": "https://other.example.com"}, "not from the origin"),
    ],
    ids=["no-uv", "no-up", "wrong-origin"],
)
def test_a_refused_assertion_keeps_the_old_pair(
    root: Path, pk: SoftPasskey, kwargs: dict[str, Any], message: str
) -> None:
    # The ed25519 pair of ux is there. A refusal before the write keeps it.
    record = selection_record(_ux(root))
    old_record = record.read_bytes()
    old_sig = sig_path(record).read_bytes()
    before = _ux_verdict(root)
    assert before.approved
    a = pk.assertion(_ux_data(root), NAMESPACE, **kwargs)
    with pytest.raises(InputError, match=message):
        _sign_ux(root, a)
    assert record.read_bytes() == old_record
    assert sig_path(record).read_bytes() == old_sig
    assert _ux_verdict(root) == before


def test_no_up_is_refused(root: Path, pk: SoftPasskey) -> None:
    a = pk.assertion(_ux_data(root), NAMESPACE, flags=no_up())
    _refused(root, a, "no user presence")


@pytest.mark.parametrize(
    "origin",
    [
        "https://other.example.com",
        f"{ORIGIN}:8443",
        f"http://{RP_ID}",
        f"{ORIGIN}/",
    ],
)
def test_a_wrong_origin_is_refused(root: Path, pk: SoftPasskey, origin: str) -> None:
    a = pk.assertion(_ux_data(root), NAMESPACE, origin=origin)
    _refused(root, a, "not from the origin")


def test_a_wrong_rp_id_hash_is_refused(root: Path, pk: SoftPasskey) -> None:
    a = pk.assertion(_ux_data(root), NAMESPACE, rp_hash_of="other.example.com")
    _refused(root, a, "not for the host")


def test_a_challenge_of_another_record_is_refused(root: Path, pk: SoftPasskey) -> None:
    other = _ux_data(root, "0" * 64)
    a = pk.assertion(other, NAMESPACE)
    _refused(root, a, "different challenge")


def test_a_challenge_of_another_namespace_is_refused(
    root: Path, pk: SoftPasskey
) -> None:
    a = pk.assertion(_ux_data(root), "other-namespace")
    _refused(root, a, "different challenge")


def test_a_wrong_type_is_refused(root: Path, pk: SoftPasskey) -> None:
    a = pk.assertion(_ux_data(root), NAMESPACE, kind="webauthn.create")
    _refused(root, a, "not of type webauthn.get")


def test_another_credential_is_refused_and_the_pair_removed(root: Path) -> None:
    # The checks pass; ssh-keygen refuses the key, and the pair is removed.
    other = SoftPasskey()
    a = other.assertion(_ux_data(root), NAMESPACE)
    _refused(root, a, "the new signature does not verify")


def test_content_changed_after_the_request_is_refused(
    root: Path, pk: SoftPasskey
) -> None:
    # The record bytes of the request hold the old hash; the files changed.
    old = _ux_data(root)
    path = _ux(root)
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("max_pages: 2", "max_pages: 1"), encoding="utf-8")
    a = pk.assertion(old, NAMESPACE)
    _refused(root, a, "the content changed after the approval", data=old)


def test_attested_credential_data_is_refused(root: Path, pk: SoftPasskey) -> None:
    a = pk.assertion(_ux_data(root), NAMESPACE, flags=SPIKE_FLAGS | 0x40)
    _refused(root, a, "flag AT")


def test_extension_bytes_without_ed_are_refused(root: Path, pk: SoftPasskey) -> None:
    a = pk.assertion(_ux_data(root), NAMESPACE, extensions=b"\xa0")
    _refused(root, a, "flag ED")


def test_ed_without_extension_bytes_is_refused(root: Path, pk: SoftPasskey) -> None:
    a = pk.assertion(_ux_data(root), NAMESPACE, flags=SPIKE_FLAGS | ED)
    _refused(root, a, "flag ED")


def test_a_bad_der_signature_is_refused(root: Path, pk: SoftPasskey) -> None:
    a = pk.assertion(_ux_data(root), NAMESPACE)
    bad = Assertion(a.auth_data, a.client_json, a.signature + b"\x00")
    _refused(root, bad, "trailing bytes")


def test_no_passkey_key_in_allowed_signers_is_refused(
    root: Path, pk: SoftPasskey
) -> None:
    allowed = root / "allowed_signers"
    lines = allowed.read_text(encoding="utf-8").splitlines(keepends=True)
    allowed.write_text(lines[0], encoding="utf-8")
    a = pk.assertion(_ux_data(root), NAMESPACE)
    _refused(root, a, "has no passkey key")


def test_two_passkey_keys_in_allowed_signers_are_refused(
    root: Path, pk: SoftPasskey
) -> None:
    line = allowed_signers_line(SIGNER, NAMESPACE, SoftPasskey().point(), RP_ID)
    with (root / "allowed_signers").open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    a = pk.assertion(_ux_data(root), NAMESPACE)
    _refused(root, a, "more than one passkey key")


def test_bad_settings_are_refused(root: Path, pk: SoftPasskey) -> None:
    toml = root / "facts.toml"
    text = toml.read_text(encoding="utf-8")
    toml.write_text(text.replace('namespace = "', 'namespace = "-'), "utf-8")
    a = pk.assertion(_ux_data(root), NAMESPACE)
    with pytest.raises(InputError, match="cannot sign: the \\[approval\\] namespace"):
        _sign_ux(root, a)


# --- The UV rule of verify_approval() -----------------------------------------


def test_a_hand_packed_webauthn_signature_without_uv_is_not_approved(
    root: Path, pk: SoftPasskey
) -> None:
    data = _ux_data(root)
    a = pk.assertion(data, NAMESPACE, flags=no_uv())
    armored = pack_sshsig(pk.blob(), NAMESPACE, a.auth_data, a.client_json, a.signature)
    record = _write_pair(root, data, armored)
    # ssh-keygen accepts it: allowed_signers cannot require UV.
    assert signature_verifies(root, record)
    verdict = _ux_verdict(root)
    assert verdict.approved is False and verdict.fingerprint is None
    assert verdict.reason == "the security-key signature has no user verification"


@pytest.mark.parametrize("flags", [UP, UP | UV])
def test_a_plain_sk_ecdsa_signature_needs_uv(
    root: Path, pk: SoftPasskey, flags: int
) -> None:
    data = _ux_data(root)
    record = _write_pair(root, data, _plain_sk_sig(pk, data, flags))
    assert signature_verifies(root, record)
    assert signature_flags(sig_path(record).read_bytes()) == (KEY_TYPE, flags)
    verdict = _ux_verdict(root)
    if flags & UV:
        assert verdict.approved and verdict.fingerprint == fingerprint(pk.blob())
    else:
        assert verdict.approved is False
        assert verdict.reason == "the security-key signature has no user verification"


def test_an_ed25519_signature_gives_the_same_verdict(
    root: Path, tmp_path: Path
) -> None:
    # The passphrase path: the verdict and the fingerprint of the key file.
    verdict = _ux_verdict(root)
    assert verdict.approved and verdict.reason == ""
    result = subprocess.run(
        [SSH_KEYGEN, "-l", "-f", str(tmp_path / "keys" / "approval_key.pub")],
        capture_output=True,
        check=True,
    )
    assert verdict.fingerprint == result.stdout.decode().split()[1]
    sig = sig_path(selection_record(_ux(root))).read_bytes()
    assert signature_flags(sig) == ("ssh-ed25519", None)


def _good_keygen(monkeypatch: pytest.MonkeyPatch) -> None:
    text = b'Good "darzi-approval" signature for owner with ED25519 key SHA256:'
    text += b"A" * 43 + b"\n"

    def good(args: list[str], **_kwargs: Any) -> Any:
        return subprocess.CompletedProcess(args, 0, text, b"")

    monkeypatch.setattr(signing.subprocess, "run", good)


@pytest.mark.parametrize(
    "sig",
    [
        b"not a signature\n",
        b"-----BEGIN SSH SIGNATURE-----\nU1NIU0lH\n-----END SSH SIGNATURE-----\n",
        _armor(b"SSHSIG" + struct.pack(">I", 1) + struct.pack(">I", 999)),
    ],
    ids=["no-armor", "short", "past-the-end"],
)
def test_a_signature_that_does_not_parse_is_not_approved(
    root: Path, monkeypatch: pytest.MonkeyPatch, sig: bytes
) -> None:
    sig_path(selection_record(_ux(root))).write_bytes(sig)
    _good_keygen(monkeypatch)
    verdict = _ux_verdict(root)
    assert verdict.approved is False
    assert verdict.reason == "the signature cannot be read"


def test_verify_reads_the_signature_one_time(
    root: Path, pk: SoftPasskey, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ssh-keygen gets a private copy of the bytes that the UV rule parses. A
    # change of the file during the call has no effect.
    data = _ux_data(root)
    good = pk.assertion(data, NAMESPACE)
    bad = pk.assertion(data, NAMESPACE, flags=no_uv())
    pack = pack_sshsig
    good_sig = pack(
        pk.blob(), NAMESPACE, good.auth_data, good.client_json, good.signature
    )
    bad_sig = pack(pk.blob(), NAMESPACE, bad.auth_data, bad.client_json, bad.signature)
    record = _write_pair(root, data, good_sig)
    real = subprocess.run
    seen: list[tuple[Path, int, bytes]] = []

    def spy(args: list[str], **kwargs: Any) -> Any:
        copy = Path(args[args.index("-s") + 1])
        mode = stat.S_IMODE(copy.parent.stat().st_mode)
        seen.append((copy, mode, copy.read_bytes()))
        sig_path(record).write_bytes(bad_sig)
        return real(args, **kwargs)

    monkeypatch.setattr(signing.subprocess, "run", spy)
    assert _ux_verdict(root).approved is True
    [(copy, mode, sent)] = seen
    assert copy != sig_path(record).resolve()
    assert mode == 0o700 and sent == good_sig
    assert not copy.parent.exists()


def test_verify_parses_the_bytes_that_ssh_keygen_checked(
    root: Path, pk: SoftPasskey, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The reverse case: a non-UV signature on disk, a UV one written during
    # the call. The verdict follows the bytes read first.
    data = _ux_data(root)
    good = pk.assertion(data, NAMESPACE)
    bad = pk.assertion(data, NAMESPACE, flags=no_uv())
    pack = pack_sshsig
    good_sig = pack(
        pk.blob(), NAMESPACE, good.auth_data, good.client_json, good.signature
    )
    bad_sig = pack(pk.blob(), NAMESPACE, bad.auth_data, bad.client_json, bad.signature)
    record = _write_pair(root, data, bad_sig)
    real = subprocess.run

    def spy(args: list[str], **kwargs: Any) -> Any:
        sig_path(record).write_bytes(good_sig)
        return real(args, **kwargs)

    monkeypatch.setattr(signing.subprocess, "run", spy)
    verdict = _ux_verdict(root)
    assert verdict.approved is False
    assert "no user verification" in verdict.reason


def test_no_setting_or_variable_skips_the_uv_rule(
    root: Path, pk: SoftPasskey, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (
        "DARZI_SKIP_UV",
        "DARZI_UV",
        "DARZI_PASSKEY_UV",
        "DARZI_TEST",
        "DARZI_TEST_MODE",
        "DARZI_NO_VERIFY",
        "SSH_SK_PROVIDER",
    ):
        monkeypatch.setenv(name, "1")
    toml = root / "facts.toml"
    text = toml.read_text(encoding="utf-8")
    extra = (
        "uv = false\nrequire_uv = false\nskip_uv = true\nuser_verification = false\n"
        'verify_required = false\nmode = "test"\n'
    )
    toml.write_text(text.replace("[approval]\n", "[approval]\n" + extra), "utf-8")
    data = _ux_data(root)
    a = pk.assertion(data, NAMESPACE, flags=no_uv())
    _write_pair(
        root,
        data,
        pack_sshsig(pk.blob(), NAMESPACE, a.auth_data, a.client_json, a.signature),
    )
    verdict = _ux_verdict(root)
    assert verdict.approved is False
    assert verdict.reason == "the security-key signature has no user verification"


def test_the_uv_rule_reads_no_setting_and_no_environment() -> None:
    source = inspect.getsource(signing._uv_problem)  # pyright: ignore[reportPrivateUsage]
    for word in ("settings", "Approval", "environ", "getenv", "os.", "config"):
        assert word not in source, word
    assert list(inspect.signature(signing._uv_problem).parameters) == ["sig_data"]  # pyright: ignore[reportPrivateUsage]
    # The rule runs for each signature that ssh-keygen accepts, with no condition:
    # `verify_signature()` runs it, and `_verify()` calls `verify_signature()`
    # for each record, with no condition.
    check = inspect.getsource(signing.verify_signature)
    assert "    problem = _uv_problem(sig_data)\n" in check
    assert "settings" not in check and "environ" not in check
    verify = inspect.getsource(signing._verify)  # pyright: ignore[reportPrivateUsage]
    call = (
        "    checked = verify_signature(allowed, signer, namespace, sig_data, data)\n"
    )
    assert call in verify


def test_passkey_module_reads_no_environment_and_starts_no_program() -> None:
    text = (SRC / "runs" / "passkey.py").read_text(encoding="utf-8")
    for word in (
        "import os",
        "import subprocess",
        "os.environ",
        "getenv",
        "open(",
        "socket",
    ):
        assert word not in text, word


def test_src_does_not_import_cryptography() -> None:
    word = re.compile(r"^\s*(import|from)\s+cryptography\b", re.MULTILINE)
    found = [
        str(py.relative_to(SRC))
        for py in sorted(SRC.rglob("*.py"))
        if word.search(py.read_text(encoding="utf-8"))
    ]
    assert found == []


# --- The challenge and the key ------------------------------------------------


def test_signed_data_and_challenge(pk: SoftPasskey) -> None:
    data = b"record\n"
    blob = signed_data(data, NAMESPACE)
    assert blob == (
        b"SSHSIG"
        + _string(NAMESPACE)
        + _string(b"")
        + _string("sha512")
        + _string(hashlib.sha512(data).digest())
    )
    assert challenge(data, NAMESPACE) == b64url(blob)
    assert "=" not in challenge(data, NAMESPACE)


def test_the_point_and_the_blob(pk: SoftPasskey) -> None:
    numbers = pk.key.public_key().public_numbers()
    point = point_from_spki(pk.spki())
    assert point == b"\x04" + numbers.x.to_bytes(32, "big") + numbers.y.to_bytes(
        32, "big"
    )
    blob = key_blob(point, RP_ID)
    assert parse_key_blob(blob) == (point, RP_ID)
    line = allowed_signers_line(SIGNER, NAMESPACE, point, RP_ID)
    assert line == (
        f'{SIGNER} namespaces="{NAMESPACE}" {KEY_TYPE} '
        f"{base64.b64encode(blob).decode()}"
    )


def test_fingerprint_is_that_of_ssh_keygen(pk: SoftPasskey, tmp_path: Path) -> None:
    assert fingerprint(pk.blob()) == _keygen_fingerprint(tmp_path, pk.blob())


def _spki(curve: ec.EllipticCurve, fmt: serialization.PublicFormat) -> bytes:
    key = ec.generate_private_key(curve).public_key()
    if fmt is serialization.PublicFormat.CompressedPoint:
        point = key.public_bytes(serialization.Encoding.X962, fmt)
        der = bytes.fromhex("3039301306072a8648ce3d020106082a8648ce3d030107032200")
        return der + point
    return key.public_bytes(serialization.Encoding.DER, fmt)


# One key for each refusal case below: a case must not mix two keys.
_SPKI = SoftPasskey().spki()
P256_P = 2**256 - 2**224 + 2**192 + 2**96 - 1
P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B


def _on_curve(x: int, y: int) -> bool:
    return (y * y - (x**3 - 3 * x + P256_B)) % P256_P == 0


def _off_curve(spki: bytes) -> bytes:
    """Flip one bit of the y of `spki`; the result is never on the curve."""
    x = int.from_bytes(spki[27:59], "big")
    y = int.from_bytes(spki[59:91], "big")
    assert len(spki) == 91 and _on_curve(x, y)
    # A point has two y values; one bit flip can give the other y, so try more.
    for bit in range(8):
        bad = y ^ (1 << bit)
        if bad < P256_P and not _on_curve(x, bad):
            return spki[:59] + bad.to_bytes(32, "big")
    raise AssertionError("no bit flip gives a point off the curve")


@pytest.mark.parametrize(
    "spki",
    [
        _spki(ec.SECP384R1(), serialization.PublicFormat.SubjectPublicKeyInfo),
        _spki(ec.SECP256R1(), serialization.PublicFormat.CompressedPoint),
        _SPKI[:-1],
        _SPKI + b"\x00",
        _off_curve(_SPKI),
        _SPKI[:26] + b"\x05" + _SPKI[27:],
        _SPKI[:27] + b"\xff" * 32 + _SPKI[59:],
    ],
    ids=[
        "p384",
        "compressed",
        "short",
        "long",
        "not-on-curve",
        "not-uncompressed",
        "x-too-large",
    ],
)
def test_point_from_spki_refuses(spki: bytes) -> None:
    with pytest.raises(ValueError):
        point_from_spki(spki)


@pytest.mark.parametrize("rp_id", ["", "Approve.example.com", "a..b", "-a.b", "a b"])
def test_key_blob_refuses_a_bad_rp_id(pk: SoftPasskey, rp_id: str) -> None:
    with pytest.raises(ValueError):
        key_blob(pk.point(), rp_id)


# --- allowed_signers ----------------------------------------------------------


def _line(pk: SoftPasskey, principals: str = SIGNER, options: str = "") -> str:
    blob = base64.b64encode(pk.blob()).decode()
    middle = f" {options}" if options else ""
    return f"{principals}{middle} {KEY_TYPE} {blob} comment"


def test_find_passkey_key_finds_the_one_key(pk: SoftPasskey) -> None:
    other_rp = SoftPasskey(rp_id="other.example.com")
    text = "\n".join(
        [
            "# a comment",
            "",
            f"{SIGNER} ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIA== old",
            _line(SoftPasskey(), "someone-else"),
            _line(SoftPasskey(), options='namespaces="other"'),
            _line(SoftPasskey(), options="cert-authority"),
            _line(other_rp),
            _line(pk, f"other,{SIGNER}", f'namespaces="x,{NAMESPACE}",valid-after="1"'),
        ]
    )
    assert find_passkey_key(text, SIGNER, NAMESPACE, RP_ID) == pk.blob()


def test_find_passkey_key_with_no_options(pk: SoftPasskey) -> None:
    assert find_passkey_key(_line(pk), SIGNER, NAMESPACE, RP_ID) == pk.blob()


@pytest.mark.parametrize("count", [0, 2])
def test_find_passkey_key_refuses_none_or_two(pk: SoftPasskey, count: int) -> None:
    text = "\n".join(_line(SoftPasskey()) for _ in range(count))
    with pytest.raises(PasskeyError):
        find_passkey_key(text, SIGNER, NAMESPACE, RP_ID)


def test_passkey_blob_reads_allowed_signers(root: Path, pk: SoftPasskey) -> None:
    assert passkey_blob(root, _settings(root), RP_ID) == pk.blob()
    with pytest.raises(InputError, match="has no passkey key"):
        passkey_blob(root, _settings(root), "other.example.com")


# --- check_assertion() --------------------------------------------------------


def _check(a: Assertion, record: bytes = b"r\n") -> None:
    check_assertion(a.auth_data, a.client_json, record, NAMESPACE, RP_ID)


def test_check_assertion_accepts_a_good_assertion(pk: SoftPasskey) -> None:
    _check(pk.assertion(b"r\n", NAMESPACE))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"client_json": b"not json"}, "not valid JSON"),
        ({"client_json": b"[1]"}, "not a JSON object"),
        ({"client_json": b'{"type":"webauthn.get","type":"x"}'}, "not valid JSON"),
        ({"client_json": b"\xff"}, "not valid JSON"),
        ({"extra": {"crossOrigin": True}}, "cross-origin"),
        ({"extra": {"topOrigin": ORIGIN}}, "frame of another page"),
        ({"order": ("challenge", "type", "origin")}, "order that OpenSSH needs"),
        ({"order": ("type", "origin", "challenge")}, "order that OpenSSH needs"),
    ],
    ids=[
        "not-json",
        "array",
        "duplicate-key",
        "not-utf8",
        "cross-origin",
        "top-origin",
        "order-1",
        "order-2",
    ],
)
def test_check_assertion_refuses_client_data(
    pk: SoftPasskey, change: dict[str, Any], message: str
) -> None:
    with pytest.raises(PasskeyError, match=message):
        _check(pk.assertion(b"r\n", NAMESPACE, **change))


def test_check_assertion_refuses_a_spaced_client_data(pk: SoftPasskey) -> None:
    text = (
        f'{{"type": "webauthn.get", "challenge": "{challenge(b"r\n", NAMESPACE)}", '
        f'"origin": "{ORIGIN}"}}'
    )
    with pytest.raises(PasskeyError, match="order that OpenSSH needs"):
        _check(pk.assertion(b"r\n", NAMESPACE, client_json=text.encode()))


def test_check_assertion_refuses_short_auth_data(pk: SoftPasskey) -> None:
    a = pk.assertion(b"r\n", NAMESPACE)
    with pytest.raises(PasskeyError, match="too short"):
        _check(Assertion(a.auth_data[:36], a.client_json, a.signature))


def test_check_assertion_refuses_a_bad_rp_id(pk: SoftPasskey) -> None:
    a = pk.assertion(b"r\n", NAMESPACE)
    with pytest.raises(PasskeyError, match="host name"):
        check_assertion(a.auth_data, a.client_json, b"r\n", NAMESPACE, "A.example")


def test_passkey_error_is_an_input_error() -> None:
    assert issubclass(PasskeyError, InputError)


# --- parse_der_signature() ----------------------------------------------------


def _der(*parts: bytes) -> bytes:
    body = b"".join(parts)
    return b"\x30" + bytes([len(body)]) + body


def _int(body: bytes) -> bytes:
    return b"\x02" + bytes([len(body)]) + body


def test_parse_der_signature_reads_r_and_s(pk: SoftPasskey) -> None:
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    der = pk.sign(b"message")
    assert parse_der_signature(der) == decode_dss_signature(der)
    assert parse_der_signature(_der(_int(b"\x01"), _int(b"\x00\x80"))) == (1, 128)


N_BYTES = P256_N.to_bytes(32, "big")


@pytest.mark.parametrize(
    "der",
    [
        _der(_int(b"\x01"), _int(b"\x01")) + b"\x00",
        b"\x30\x81\x06" + _int(b"\x01") + _int(b"\x01"),
        _der(_int(b"\x01"), _int(b"\x01"), b"\x00"),
        _der(_int(b"\x81"), _int(b"\x01")),
        _der(_int(b"\x00\x01"), _int(b"\x01")),
        _der(_int(b""), _int(b"\x01")),
        _der(_int(b"\x00"), _int(b"\x01")),
        _der(_int(b"\x01"), _int(b"\x00" + N_BYTES)),
        _der(_int(b"\x01"), b"\x03\x01\x01"),
        b"\x31\x06" + _int(b"\x01") + _int(b"\x01"),
        _der(_int(b"\x01")),
        b"",
        b"\x30\x10" + _int(b"\x01"),
    ],
    ids=[
        "trailing",
        "long-form",
        "trailing-inside",
        "negative",
        "non-minimal",
        "empty-integer",
        "zero",
        "s-equals-n",
        "not-integer",
        "not-sequence",
        "one-integer",
        "empty",
        "length-past-end",
    ],
)
def test_parse_der_signature_refuses(der: bytes) -> None:
    with pytest.raises(ValueError):
        parse_der_signature(der)


# --- signature_flags() --------------------------------------------------------


def test_signature_flags_of_a_passkey_signature(pk: SoftPasskey) -> None:
    a = pk.assertion(b"r\n", NAMESPACE, flags=UP | UV)
    armored = pack_sshsig(pk.blob(), NAMESPACE, a.auth_data, a.client_json, a.signature)
    assert signature_flags(armored) == (SIG_TYPE, UP | UV)
    lines = armored.decode().splitlines()
    assert lines[0] == "-----BEGIN SSH SIGNATURE-----"
    assert lines[-1] == "-----END SSH SIGNATURE-----"
    assert all(len(line) <= 70 for line in lines[1:-1])


def _inner_ed25519(trailing: bytes = b"") -> bytes:
    return _string("ssh-ed25519") + _string(b"\x00" * 64) + trailing


@pytest.mark.parametrize(
    "armored",
    [
        b"",
        b"\xff\xfe",
        _armor(_sshsig(b"key", _inner_ed25519()))[:-30],
        _armor(_sshsig(b"key", _inner_ed25519())).replace(
            b"-----BEGIN", b"-----BEGINX"
        ),
        b"junk\n" + _armor(_sshsig(b"key", _inner_ed25519())),
        _armor(b"SSHSIX" + _sshsig(b"key", _inner_ed25519())[6:]),
        _armor(_sshsig(b"key", _inner_ed25519(), version=2)),
        _armor(_sshsig(b"key", _inner_ed25519()) + b"\x00"),
        _armor(_sshsig(b"key", _inner_ed25519(b"\x00"))),
        _armor(_sshsig(b"key", _string(KEY_TYPE) + _string(b"sig"))),
        _armor(
            _sshsig(b"key", _string(SIG_TYPE) + _string(b"sig") + b"\x05" + b"\x00" * 4)
        ),
        b"-----BEGIN SSH SIGNATURE-----\n!!!!\n-----END SSH SIGNATURE-----\n",
        b" " + _armor(_sshsig(b"key", _inner_ed25519())),
        _armor(_sshsig(b"key", _inner_ed25519())).replace(b"-----\n", b"-----\r", 1),
        _armor(_sshsig(b"key", _inner_ed25519())).replace(b"-----\n", b"----- \n", 1),
        _armor(_sshsig(b"key", _inner_ed25519())).replace(b"\n-----END", b"-----END"),
        _armor(_sshsig(b"key", _inner_ed25519())).replace(b"\n-----END", b"\r-----END"),
        _armor(_sshsig(b"key", _inner_ed25519())).replace(b"\n", b"\n\0\n", 1),
        _armor(b"SSHSIG\x00\x00\x00\x01\x01"),
        _armor(b"SSHSIG\x00\x00\x00\x01").replace(b"AAE=", b"AAF="),
        _armor(b"SSHSIG\x00\x00\x00\x01").replace(b"AAE=", b"AAE"),
    ],
    ids=[
        "empty",
        "not-ascii",
        "cut",
        "bad-begin",
        "text-before",
        "bad-magic",
        "version-2",
        "trailing-outer",
        "trailing-inner",
        "sk-no-flags",
        "webauthn-no-origin",
        "bad-base64",
        "space-before",
        "cr-after-begin",
        "space-after-begin",
        "no-lf-before-end",
        "cr-not-lf-before-end",
        "nul-inside",
        "short",
        "nonzero-pad-bits",
        "no-padding",
    ],
)
def test_signature_flags_refuses(armored: bytes) -> None:
    with pytest.raises(ValueError):
        signature_flags(armored)


def _reshape(armored: bytes, how: str) -> bytes:
    """Change the armor of `armored` in a way that ssh-keygen accepts."""
    if how == "crlf":
        return armored.replace(b"\n", b"\r\n")
    if how == "extra-newline":
        return armored + b"\n"
    if how == "text-after":
        return armored + b"a comment\n\xff\n"
    if how == "one-line":
        lines = armored.split(b"\n")
        return b"\n".join([lines[0], b"".join(lines[1:-2]), *lines[-2:]])
    if how == "spaces":
        lines = armored.split(b"\n")
        body = [b" \t" + line + b"\x0b\x0c " for line in lines[1:-2]]
        return b"\n".join([lines[0], *body, *lines[-2:]])
    assert how == "nul-at-end"
    return armored.replace(b"\n-----END", b"\0\n-----END")


RESHAPES = ["crlf", "extra-newline", "text-after", "one-line", "spaces", "nul-at-end"]


@pytest.mark.parametrize("how", RESHAPES)
def test_signature_flags_reads_the_armor_that_ssh_keygen_reads(how: str) -> None:
    armored = _armor(_sshsig(b"key", _inner_ed25519()))
    assert signature_flags(_reshape(armored, how)) == ("ssh-ed25519", None)


@pytest.mark.parametrize("how", RESHAPES)
def test_a_reshaped_ed25519_signature_gives_the_same_verdict(
    root: Path, how: str
) -> None:
    # The passphrase path: ssh-keygen accepts each shape, so the pair approves.
    record = selection_record(_ux(root))
    sig = sig_path(record)
    sig.write_bytes(_reshape(sig.read_bytes(), how))
    assert signature_verifies(root, record)
    verdict = _ux_verdict(root)
    assert verdict.approved and verdict.reason == ""


def _with_high_space(armored: bytes, byte: bytes) -> bytes:
    """Put `byte` (0x85 or 0xA0) inside the first body line of `armored`."""
    lines = armored.split(b"\n")
    first = lines[1]
    lines[1] = first[:10] + byte + first[10:]
    return b"\n".join(lines)


@pytest.mark.parametrize("byte", [b"\xa0", b"\x85"], ids=["a0", "85"])
def test_dearmor_skips_the_high_space_bytes(byte: bytes) -> None:
    # In a UTF-8 locale the macOS isspace() is true for 0xA0, so ssh-keygen on
    # macOS skips it. 0x85 is skipped as a margin. The decoder reads the same
    # blob as for the canonical armor.
    armored = _armor(_sshsig(b"key", _inner_ed25519()))
    shaped = _with_high_space(armored, byte)
    assert passkey._dearmor(shaped) == passkey._dearmor(armored)  # pyright: ignore[reportPrivateUsage]
    assert signature_flags(shaped) == signature_flags(armored)


@pytest.mark.parametrize("byte", [b"\xa0", b"\x85"], ids=["a0", "85"])
def test_a_high_space_in_an_ed25519_signature_follows_ssh_keygen(
    root: Path, byte: bytes
) -> None:
    # ssh-keygen is the gate. Whether it skips the byte depends on the C
    # library and the locale (macOS in a UTF-8 locale skips 0xA0 and refuses
    # 0x85). The verdict must follow what ssh-keygen does with the file here.
    record = selection_record(_ux(root))
    sig = sig_path(record)
    canonical = sig.read_bytes()
    sig.write_bytes(_with_high_space(canonical, byte))
    assert signature_flags(sig.read_bytes()) == signature_flags(canonical)
    keygen_accepts = signature_verifies(root, record)
    verdict = _ux_verdict(root)
    assert verdict.approved is keygen_accepts
    if keygen_accepts:
        assert verdict.reason == ""


def test_two_signatures_in_one_file_give_the_first(root: Path, pk: SoftPasskey) -> None:
    # ssh-keygen reads only up to the first END line, and so does the UV rule.
    data = _ux_data(root)
    record = selection_record(_ux(root))
    good = sig_path(record).read_bytes()
    a = pk.assertion(data, NAMESPACE, flags=no_uv())
    no_uv_sig = pack_sshsig(
        pk.blob(), NAMESPACE, a.auth_data, a.client_json, a.signature
    )
    _write_pair(root, data, no_uv_sig + good)
    assert signature_verifies(root, record)
    assert signature_flags(no_uv_sig + good) == (SIG_TYPE, no_uv())
    verdict = _ux_verdict(root)
    assert verdict.approved is False
    assert verdict.reason == "the security-key signature has no user verification"
    _write_pair(root, data, good + no_uv_sig)
    assert _ux_verdict(root).approved


def test_signature_flags_of_other_types() -> None:
    armored = _armor(_sshsig(b"key", _inner_ed25519()))
    assert signature_flags(armored) == ("ssh-ed25519", None)
    sk = _string("sk-ssh-ed25519@openssh.com") + _string(b"s") + b"\x05" + b"\x00" * 4
    assert signature_flags(_armor(_sshsig(b"key", sk))) == (
        "sk-ssh-ed25519@openssh.com",
        5,
    )


def test_passkey_module_names() -> None:
    assert passkey.KEY_TYPE == "sk-ecdsa-sha2-nistp256@openssh.com"
    assert passkey.SIG_TYPE == "webauthn-sk-ecdsa-sha2-nistp256@openssh.com"
    assert (passkey.UP, passkey.UV, passkey.AT, passkey.ED) == (1, 4, 0x40, 0x80)


def test_a_run_approved_by_the_passkey_survives_a_new_record_check(
    root: Path, run_dir: Path, pk: SoftPasskey
) -> None:
    # The passphrase approval of the same run still works after a passkey one.
    run = load_run(run_dir)
    digest = content_hash(run.tailored, run.letter)
    data = record_bytes("run", run_target(run_dir), DAY, digest, SIGNER)
    record_and_sign_passkey(
        root,
        _settings(root),
        "run",
        run_target(run_dir),
        run_dir / APPROVAL,
        data,
        digest,
        pk.assertion(data, NAMESPACE),
        RP_ID,
        target_path=run_dir,
    )
    assert approve(root, run_dir) == 0
    verdict = run_is_approved(root, _settings(root), run_dir, run)
    assert verdict.approved and verdict.fingerprint != fingerprint(pk.blob())


def test_verify_approval_of_an_unknown_kind_stays_not_approved(root: Path) -> None:
    verdict = verify_approval(
        root,
        _settings(root),
        "other",
        "ux",
        selection_record(_ux(root)),
        _ux_hash(root),
        target_path=_ux(root),
    )
    assert verdict.approved is False


def test_the_temporary_folder_is_removed_after_a_failed_call(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folders: list[Path] = []

    def fail(args: list[str], **_kwargs: Any) -> Any:
        folders.append(Path(args[args.index("-s") + 1]).parent)
        raise OSError("no")

    monkeypatch.setattr(signing.subprocess, "run", fail)
    assert _ux_verdict(root).approved is False
    [folder] = folders
    assert not folder.exists()
    assert os.path.basename(folder).startswith("darzi-verify-")
