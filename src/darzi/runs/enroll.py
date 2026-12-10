"""Passkey enrollment and the passkey test (design 2026-12-05, section 5.3).

`facts passkey enroll` serves one page that makes the approval passkey. darzi
checks the creation response and prints the `allowed_signers` line, the
fingerprint and the credential id. It never writes `allowed_signers` or
`facts.toml`: the owner adds the line in a reviewed change of the data root.

`facts passkey enroll --test` serves one page that signs a synthetic test
record with the passkey. darzi checks the assertion, packs the SSHSIG and
verifies it with the real `allowed_signers` and the same `ssh-keygen` call and
UV rule as `verify_approval()`. The test record has the kind "passkey-test",
so `verify_approval()` never accepts it as the approval of a run or a
selection. darzi writes no file in the data root.

Each session has one random challenge and one page token, and ends at the
first POST with the good token: with a result or with the reason of the
failure. A second POST is refused.

The enroll session also has a one-time code of `CODE_DIGITS` digits. The
terminal shows it next to the address; the page never has it. The owner types
it on the phone, and the POST must carry it, so only the person at the
terminal can enroll a passkey. A wrong or missing code gets 403 and the
session stays open; after `MAX_CODE_TRIES` wrong codes the session ends with
nothing made.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from darzi.config import CREDENTIAL_ID_MAX, CREDENTIAL_ID_MIN, Approval
from darzi.facts.repo import InputError
from darzi.runs.localweb import (
    Response,
    json_response,
    new_token,
    page,
    same_token,
    strict_json,
)
from darzi.runs.passkey import (
    AT,
    AUTH_DATA_MIN,
    UP,
    UV,
    PasskeyError,
    allowed_signers_line,
    b64url,
    b64url_decode,
    challenge,
    check_assertion,
    find_passkey_key,
    fingerprint,
    key_blob,
    pack_sshsig,
    point_from_spki,
)
from darzi.runs.signing import (
    MAX_SIG,
    allowed_signers_path,
    record_bytes,
    settings_problem,
    verify_signature,
)

WEBAUTHN_CREATE = "webauthn.create"
# COSE algorithm ES256: ECDSA with P-256 and SHA-256.
ES256 = -7
# aaguid (16) and the length of the credential id (2) follow the 37 bytes.
AAGUID_SIZE = 16
TEST_KIND = "passkey-test"
ENROLL_PATH = "/enroll"
ENROLL_FINISH = "/enroll/finish"
TEST_PATH = "/test"
TEST_FINISH = "/test/finish"
ENROLL_KEYS = frozenset(
    (
        "token",
        "code",
        "rawId",
        "clientDataJSON",
        "authenticatorData",
        "publicKey",
        "publicKeyAlgorithm",
    )
)
TEST_KEYS = frozenset(
    ("token", "rawId", "authenticatorData", "clientDataJSON", "signature")
)
# The one-time code of an enroll session, and the wrong codes that end it.
CODE_DIGITS = 6
MAX_CODE_TRIES = 5
DONE_ENROLL = "The passkey is made. Go back to the terminal."
WRONG_CODE = "Wrong code. Type the code that the terminal shows, then send again."
CODE_LIMIT = f"the code was wrong {MAX_CODE_TRIES} times"
DONE_TEST = "The passkey signed the test record. Go back to the terminal."
FAILED = "Not accepted. Go back to the terminal and run the command again."


@dataclass(frozen=True)
class Enrolled:
    """The result of an enrollment: the line, the fingerprint, the credential id."""

    line: str
    fingerprint: str
    credential_id: str


@dataclass(frozen=True)
class Tested:
    """The result of a passkey test: the signer and the key that signed."""

    signer: str
    fingerprint: str


def _decode(body: dict[str, Any], key: str) -> bytes:
    value: Any = body.get(key)
    if not isinstance(value, str):
        raise PasskeyError(f"{key} is not a text")
    try:
        return b64url_decode(value)
    except ValueError as exc:
        raise PasskeyError(f"{key} is not base64url") from exc


def _shape(body: dict[str, Any], keys: frozenset[str]) -> None:
    if frozenset(body) != keys:
        raise PasskeyError("the response does not have exactly the expected keys")


def _credential_id(raw_id: bytes) -> None:
    if not CREDENTIAL_ID_MIN <= len(raw_id) <= CREDENTIAL_ID_MAX:
        raise PasskeyError(
            f"the credential id is not {CREDENTIAL_ID_MIN} to "
            f"{CREDENTIAL_ID_MAX} bytes long"
        )


def check_creation(
    body: dict[str, Any], expected_challenge: bytes, rp_id: str
) -> tuple[bytes, bytes]:
    """Check a WebAuthn creation response; return (the P-256 point, the credential id).

    The checks: `clientDataJSON` is a JSON object with no duplicate key, of
    type "webauthn.create", with the challenge `expected_challenge` (constant
    time), the origin `https://<rp_id>`, `crossOrigin` absent or false and no
    `topOrigin`. `authenticatorData` has the rpIdHash of `rp_id` and the flags
    UP, UV and AT, and its credential id is `rawId` (16 to 1023 bytes). The
    algorithm is ES256 (-7), and `publicKey` is an SPKI P-256 key. The
    attestation statement and the COSE key are not parsed: the passkey test
    proves the key. The page token is not checked here. Raise PasskeyError for
    the first failed check.
    """
    raw_id = _decode(body, "rawId")
    client_json = _decode(body, "clientDataJSON")
    auth_data = _decode(body, "authenticatorData")
    spki = _decode(body, "publicKey")
    try:
        client = strict_json(client_json)
    except ValueError as exc:
        raise PasskeyError("clientDataJSON is not a JSON object") from exc
    if client.get("type") != WEBAUTHN_CREATE:
        raise PasskeyError("the response is not of type webauthn.create")
    got: Any = client.get("challenge")
    if not isinstance(got, str) or not hmac.compare_digest(
        got.encode("utf-8"), b64url(expected_challenge).encode("ascii")
    ):
        raise PasskeyError("the response is for a different challenge")
    origin = f"https://{rp_id}"
    if client.get("origin") != origin:
        raise PasskeyError(f"the response is not from the origin {origin}")
    if client.get("crossOrigin", False) is not False:
        raise PasskeyError("the response is from a cross-origin frame")
    if "topOrigin" in client:
        raise PasskeyError("the response is from a frame of another page")
    if len(auth_data) < AUTH_DATA_MIN + AAGUID_SIZE + 2:
        raise PasskeyError("authenticatorData is too short")
    rp_hash = hashlib.sha256(rp_id.encode("ascii")).digest()
    if not hmac.compare_digest(auth_data[:32], rp_hash):
        raise PasskeyError(f"the passkey is not for the host {rp_id}")
    flags = auth_data[32]
    if not flags & UP:
        raise PasskeyError("the response has no user presence (flag UP)")
    if not flags & UV:
        raise PasskeyError("the response has no user verification (flag UV)")
    if not flags & AT:
        raise PasskeyError("the response has no attested credential data (flag AT)")
    at = AUTH_DATA_MIN + AAGUID_SIZE
    size = int.from_bytes(auth_data[at : at + 2], "big")
    attested_id = auth_data[at + 2 : at + 2 + size]
    if len(attested_id) != size or not hmac.compare_digest(attested_id, raw_id):
        raise PasskeyError("the credential id in authenticatorData is not rawId")
    _credential_id(raw_id)
    algorithm: Any = body.get("publicKeyAlgorithm")
    if type(algorithm) is not int or algorithm != ES256:
        raise PasskeyError("the passkey algorithm is not ES256 (-7)")
    try:
        point = point_from_spki(spki)
    except ValueError as exc:
        raise PasskeyError(f"the public key is not accepted: {exc}") from exc
    return point, raw_id


def new_code() -> str:
    """Return a new random one-time code of `CODE_DIGITS` digits."""
    return f"{secrets.randbelow(10**CODE_DIGITS):0{CODE_DIGITS}d}"


class EnrollSession:
    """The enroll page: one challenge, one page token, one code, one use.

    `result` is set after a good creation response, `error` after a response
    with the good token and code that fails a check, or after `MAX_CODE_TRIES`
    wrong codes. Each ends the session.
    """

    def __init__(self, rp_id: str, signer: str, namespace: str) -> None:
        """Make a new session: a random 32-byte challenge, a page token, a code."""
        self.rp_id = rp_id
        self.signer = signer
        self.namespace = namespace
        self.challenge = secrets.token_bytes(32)
        self.token = new_token()
        self.code = new_code()
        self.wrong_codes = 0
        self.result: Enrolled | None = None
        self.error: str | None = None

    def done(self) -> bool:
        """Return True when the session has a result or an error."""
        return self.result is not None or self.error is not None

    def get(self, path: str) -> Response | None:
        """Return the enroll page for `/enroll`, else None."""
        if path != ENROLL_PATH:
            return None
        return page(
            "enroll",
            {
                "rp_id": self.rp_id,
                "challenge": b64url(self.challenge),
                "token": self.token,
            },
        )

    def post(self, path: str, body: dict[str, Any]) -> Response | None:
        """Check the creation response of `/enroll/finish`, else None."""
        if path != ENROLL_FINISH:
            return None
        if not same_token(body.get("token"), self.token):
            return json_response(403, {"ok": False, "message": "Forbidden."})
        if self.done():
            return json_response(409, {"ok": False, "message": "Already used."})
        if not same_token(body.get("code"), self.code):
            self.wrong_codes += 1
            if self.wrong_codes >= MAX_CODE_TRIES:
                self.error = CODE_LIMIT
                return json_response(403, {"ok": False, "message": FAILED})
            return json_response(
                403, {"ok": False, "message": WRONG_CODE, "retry": True}
            )
        try:
            _shape(body, ENROLL_KEYS)
            point, raw_id = check_creation(body, self.challenge, self.rp_id)
        except PasskeyError as exc:
            self.error = str(exc)
            return json_response(400, {"ok": False, "message": FAILED})
        self.result = Enrolled(
            line=allowed_signers_line(self.signer, self.namespace, point, self.rp_id),
            fingerprint=fingerprint(key_blob(point, self.rp_id)),
            credential_id=b64url(raw_id),
        )
        return json_response(200, {"ok": True, "message": DONE_ENROLL})


def make_test_record(day: dt.date, signer: str) -> bytes:
    """Return the bytes of a new synthetic passkey test record.

    It has the six keys of an approval record, the kind "passkey-test", an
    empty target and the SHA-256-sized hex of a random 32-byte nonce in
    place of a content hash. `verify_approval()` accepts only the kinds "run"
    and "selection", so it never approves this record.
    """
    return record_bytes(TEST_KIND, "", day, secrets.token_hex(32), signer)


def passkey_key(repo: Path, settings: Approval, rp_id: str) -> bytes:
    """Return the one passkey key blob of the signer for `rp_id` in `allowed_signers`.

    Raise InputError when the settings are not good, the file cannot be read,
    or it has no such key or more than one.
    """
    problem = settings_problem(repo, settings)
    allowed = allowed_signers_path(repo, settings)
    signer, namespace = settings.signer, settings.namespace
    if problem or allowed is None or signer is None or namespace is None:
        raise InputError(f"{problem or 'the [approval] settings are not complete'}.")
    try:
        text = allowed.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InputError(
            f"cannot read {allowed}. Check that it is a UTF-8 text file."
        ) from exc
    try:
        return find_passkey_key(text, signer, namespace, rp_id)
    except PasskeyError as exc:
        raise InputError(f"{exc}.") from exc


class PasskeyTestSession:
    """The passkey test page: one test record, one page token, one use.

    `result` is set after a good assertion, `error` after an assertion with the
    good token that fails a check. Each ends the session.
    """

    def __init__(
        self,
        repo: Path,
        settings: Approval,
        rp_id: str,
        credential_id: str,
        blob: bytes,
        day: dt.date,
    ) -> None:
        """Make a session for a new test record; `blob` is the passkey key."""
        problem = settings_problem(repo, settings)
        allowed = allowed_signers_path(repo, settings)
        signer, namespace = settings.signer, settings.namespace
        if problem or allowed is None or signer is None or namespace is None:
            raise InputError(f"{problem or 'the settings are not complete'}.")
        self.allowed = allowed
        self.signer = signer
        self.namespace = namespace
        self.rp_id = rp_id
        self.credential_id = credential_id
        self.blob = blob
        self.record = make_test_record(day, signer)
        self.token = new_token()
        self.result: Tested | None = None
        self.error: str | None = None

    def done(self) -> bool:
        """Return True when the session has a result or an error."""
        return self.result is not None or self.error is not None

    def get(self, path: str) -> Response | None:
        """Return the test page for `/test`, else None."""
        if path != TEST_PATH:
            return None
        return page(
            "test",
            {
                "rp_id": self.rp_id,
                "challenge": challenge(self.record, self.namespace),
                "token": self.token,
                "credential_id": self.credential_id,
            },
        )

    def post(self, path: str, body: dict[str, Any]) -> Response | None:
        """Check the assertion of `/test/finish`, else None."""
        if path != TEST_FINISH:
            return None
        if not same_token(body.get("token"), self.token):
            return json_response(403, {"ok": False, "message": "Forbidden."})
        if self.done():
            return json_response(409, {"ok": False, "message": "Already used."})
        try:
            _shape(body, TEST_KEYS)
            self.result = self._check(body)
        except PasskeyError as exc:
            self.error = str(exc)
            return json_response(400, {"ok": False, "message": FAILED})
        return json_response(200, {"ok": True, "message": DONE_TEST})

    def _check(self, body: dict[str, Any]) -> Tested:
        raw_id = _decode(body, "rawId")
        auth_data = _decode(body, "authenticatorData")
        client_json = _decode(body, "clientDataJSON")
        signature = _decode(body, "signature")
        expected = b64url_decode(self.credential_id)
        if not hmac.compare_digest(raw_id, expected):
            raise PasskeyError("the assertion is from another passkey")
        check_assertion(auth_data, client_json, self.record, self.namespace, self.rp_id)
        try:
            armored = pack_sshsig(
                self.blob, self.namespace, auth_data, client_json, signature
            )
        except ValueError as exc:
            raise PasskeyError(f"the signature cannot be packed: {exc}") from exc
        if len(armored) > MAX_SIG:
            raise PasskeyError("the signature is too large")
        verdict = verify_signature(
            self.allowed, self.signer, self.namespace, armored, self.record
        )
        if not verdict.approved or verdict.fingerprint is None:
            raise PasskeyError(f"ssh-keygen does not accept it: {verdict.reason}")
        if verdict.fingerprint != fingerprint(self.blob):
            raise PasskeyError("another key of allowed_signers accepted the signature")
        return Tested(self.signer, verdict.fingerprint)
