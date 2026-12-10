"""Passkey approval: byte functions (design 2026-12-05, section 5.4).

A passkey signs a WebAuthn assertion. OpenSSH (8.2 and later) verifies such an
assertion as a signature of type `webauthn-sk-ecdsa-sha2-nistp256@openssh.com`
for a key of type `sk-ecdsa-sha2-nistp256@openssh.com`. This module checks an
assertion and packs it as an armored SSHSIG that `ssh-keygen -Y verify`
accepts. It also reads the signature type and the flags of an SSHSIG, for the
user-verification rule of `verify_approval()`.

The functions here only work on bytes and text. They read no file, start no
program, read no environment variable and use no network. They do not verify
the ECDSA signature: `ssh-keygen -Y verify` in `verify_approval()` stays the one
signature check.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import struct
from dataclasses import dataclass
from typing import Any

from darzi.facts.repo import InputError

KEY_TYPE = "sk-ecdsa-sha2-nistp256@openssh.com"
SIG_TYPE = "webauthn-sk-ecdsa-sha2-nistp256@openssh.com"
CURVE = "nistp256"
# The flag bits of the WebAuthn authenticator data (byte 32).
UP = 0x01
UV = 0x04
AT = 0x40
ED = 0x80
# rpIdHash (32), flags (1), counter (4).
AUTH_DATA_MIN = 37
WEBAUTHN_GET = "webauthn.get"
SSHSIG_MAGIC = b"SSHSIG"
SSHSIG_VERSION = 1
HASH_ALG = "sha512"
ARMOR_BEGIN = "-----BEGIN SSH SIGNATURE-----"
ARMOR_END = "-----END SSH SIGNATURE-----"
ARMOR_WIDTH = 70
# A signature type with a flags byte: a FIDO security key or a passkey.
SK_PREFIXES = ("sk-", "webauthn-sk-")

# The curve P-256 (SEC 2, secp256r1): y^2 = x^3 - 3x + b (mod p), order n.
P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
POINT_SIZE = 65
# SubjectPublicKeyInfo DER of a P-256 key, up to the point: SEQUENCE,
# SEQUENCE { OID id-ecPublicKey, OID prime256v1 }, BIT STRING (0 unused bits).
SPKI_HEADER = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d030107034200")
SPKI_SIZE = len(SPKI_HEADER) + POINT_SIZE
# A host name: labels of lower-case letters, digits and "-", with dots.
_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
HOST = re.compile(rf"(?=.{{1,253}}\Z){_LABEL}(\.{_LABEL})*")


class PasskeyError(InputError):
    """A passkey assertion fails a check. Nothing is written."""


@dataclass(frozen=True)
class Assertion:
    """The three parts of a WebAuthn assertion, as bytes from the page.

    `auth_data` is `authenticatorData`, `client_json` is `clientDataJSON` and
    `signature` is the DER ECDSA signature.
    """

    auth_data: bytes
    client_json: bytes
    signature: bytes


# --- SSH wire format ----------------------------------------------------------


def _string(value: bytes | str) -> bytes:
    data = value.encode("utf-8") if isinstance(value, str) else value
    return struct.pack(">I", len(data)) + data


def _mpint(value: int) -> bytes:
    # A positive integer, big-endian, with a zero byte first when the high bit
    # is set. The callers give 1 <= value.
    return _string(value.to_bytes((value.bit_length() + 8) // 8, "big"))


class _Reader:
    """Read SSH wire-format values from bytes. Each error raises ValueError."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.at = 0

    def take(self, size: int) -> bytes:
        if size < 0 or self.at + size > len(self.data):
            raise ValueError("a length is past the end of the data")
        part = self.data[self.at : self.at + size]
        self.at += size
        return part

    def uint32(self) -> int:
        value: int = struct.unpack(">I", self.take(4))[0]
        return value

    def string(self) -> bytes:
        return self.take(self.uint32())

    def text(self) -> str:
        return self.string().decode("utf-8")

    def end(self) -> None:
        if self.at != len(self.data):
            raise ValueError("the data has trailing bytes")


# --- The challenge ------------------------------------------------------------


def signed_data(record: bytes, namespace: str) -> bytes:
    """Return the SSHSIG "signed data" blob of `record` in `namespace`.

    The blob is "SSHSIG", the namespace, an empty reserved string, "sha512" and
    the SHA-512 of the record bytes. The passkey signs it as the challenge.
    """
    return (
        SSHSIG_MAGIC
        + _string(namespace)
        + _string(b"")
        + _string(HASH_ALG)
        + _string(hashlib.sha512(record).digest())
    )


def b64url(data: bytes) -> str:
    """Return the base64url text of `data`, with no padding."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


_B64URL = re.compile(r"[A-Za-z0-9_-]*")


def b64url_decode(text: str) -> bytes:
    """Return the bytes of the base64url text `text`, with no padding.

    Only the base64url alphabet is accepted, with no padding, no space and
    unused bits of zero (the text must be the one that `b64url()` gives).
    Raise ValueError for each other text.
    """
    if not _B64URL.fullmatch(text) or len(text) % 4 == 1:
        raise ValueError("the text is not base64url with no padding")
    data = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if b64url(data) != text:
        raise ValueError("the text is not base64url with no padding")
    return data


def challenge(record: bytes, namespace: str) -> str:
    """Return the WebAuthn challenge for `record`: base64url of `signed_data()`."""
    return b64url(signed_data(record, namespace))


# --- The public key -----------------------------------------------------------


def _check_point(point: bytes) -> None:
    """Raise ValueError when `point` is not an uncompressed point of P-256."""
    if len(point) != POINT_SIZE or point[0] != 0x04:
        raise ValueError("the key is not an uncompressed P-256 point")
    x = int.from_bytes(point[1:33], "big")
    y = int.from_bytes(point[33:], "big")
    if x >= P256_P or y >= P256_P:
        raise ValueError("the key is not a point of P-256")
    if (y * y - (x * x * x - 3 * x + P256_B)) % P256_P != 0:
        raise ValueError("the key is not a point of P-256")


def check_rp_id(rp_id: str) -> None:
    """Raise ValueError when `rp_id` is not a lower-case host name."""
    if not HOST.fullmatch(rp_id):
        raise ValueError(f"{rp_id!r} is not a host name")


def point_from_spki(spki: bytes) -> bytes:
    """Return the 65-byte P-256 point of an SPKI DER public key.

    `spki` is the value of `response.getPublicKey()`. Only an uncompressed
    P-256 key with the exact DER header is accepted; each other input raises
    ValueError.
    """
    if len(spki) != SPKI_SIZE or spki[: len(SPKI_HEADER)] != SPKI_HEADER:
        raise ValueError("the public key is not a P-256 SubjectPublicKeyInfo")
    point = spki[len(SPKI_HEADER) :]
    _check_point(point)
    return point


def key_blob(point: bytes, rp_id: str) -> bytes:
    """Return the OpenSSH public key blob of a passkey for `rp_id`.

    The blob is the key type, "nistp256", the point and the application
    string, which is `rp_id`.
    """
    _check_point(point)
    check_rp_id(rp_id)
    return _string(KEY_TYPE) + _string(CURVE) + _string(point) + _string(rp_id)


def parse_key_blob(blob: bytes) -> tuple[bytes, str]:
    """Return the point and the application of a passkey key blob.

    Raise ValueError when `blob` is not a `sk-ecdsa-sha2-nistp256` key.
    """
    reader = _Reader(blob)
    if reader.text() != KEY_TYPE or reader.text() != CURVE:
        raise ValueError("the key is not of type " + KEY_TYPE)
    point = reader.string()
    application = reader.text()
    reader.end()
    _check_point(point)
    return point, application


def allowed_signers_line(signer: str, namespace: str, point: bytes, rp_id: str) -> str:
    """Return the `allowed_signers` line of a passkey (no line break).

    `signer` and `namespace` must already be valid names (`settings_problem()`).
    """
    blob = base64.b64encode(key_blob(point, rp_id)).decode("ascii")
    return f'{signer} namespaces="{namespace}" {KEY_TYPE} {blob}'


def fingerprint(blob: bytes) -> str:
    """Return the SHA256 fingerprint of a key blob, as `ssh-keygen -l` shows it."""
    digest = base64.b64encode(hashlib.sha256(blob).digest()).rstrip(b"=")
    return "SHA256:" + digest.decode("ascii")


# --- allowed_signers ----------------------------------------------------------


def _fields(line: str) -> list[str]:
    """Split a line at spaces and tabs outside double quotes."""
    fields: list[str] = []
    current: list[str] = []
    quoted = False
    for char in line:
        if char == '"':
            quoted = not quoted
        if char in " \t" and not quoted:
            if current:
                fields.append("".join(current))
                current = []
            continue
        current.append(char)
    if quoted:
        raise ValueError("a quote is not closed")
    if current:
        fields.append("".join(current))
    return fields


def _options(text: str) -> list[tuple[str, str | None]]:
    """Split an option list at commas outside quotes; return (name, value)."""
    parts: list[str] = []
    current: list[str] = []
    quoted = False
    for char in text:
        if char == '"':
            quoted = not quoted
        if char == "," and not quoted:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    parts.append("".join(current))
    options: list[tuple[str, str | None]] = []
    for part in parts:
        name, sep, value = part.partition("=")
        if sep and len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        options.append((name.lower(), value if sep else None))
    return options


def _passkey_blob_of_line(line: str, signer: str, namespace: str) -> bytes | None:
    """Return the key blob of a passkey line for `signer` and `namespace`."""
    try:
        fields = _fields(line)
    except ValueError:
        return None
    if len(fields) >= 3 and fields[1] == KEY_TYPE:
        principals, options, encoded = fields[0], "", fields[2]
    elif len(fields) >= 4 and fields[2] == KEY_TYPE:
        principals, options, encoded = fields[0], fields[1], fields[3]
    else:
        return None
    if signer not in principals.strip('"').split(","):
        return None
    for name, value in _options(options) if options else []:
        if name == "cert-authority":
            return None
        if name == "namespaces" and namespace not in (value or "").split(","):
            return None
    try:
        return base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return None


def find_passkey_key(text: str, signer: str, namespace: str, rp_id: str) -> bytes:
    """Return the one passkey key blob of `signer` for `rp_id` in `text`.

    `text` is the content of `allowed_signers`. A line counts when its
    principals list `signer`, its `namespaces` option (if any) lists
    `namespace`, it is not a `cert-authority` line, and its key is a
    `sk-ecdsa-sha2-nistp256@openssh.com` key whose application is `rp_id`.
    Raise PasskeyError when no line or more than one line counts.
    """
    found: list[bytes] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        blob = _passkey_blob_of_line(line, signer, namespace)
        if blob is None:
            continue
        try:
            _point, application = parse_key_blob(blob)
        except (ValueError, UnicodeDecodeError):
            continue
        if application == rp_id:
            found.append(blob)
    if not found:
        raise PasskeyError(
            f"allowed_signers has no passkey key ({KEY_TYPE}) of the signer "
            f"{signer} for {rp_id}. Add the line that the enrollment printed"
        )
    if len(found) > 1:
        raise PasskeyError(
            f"allowed_signers has more than one passkey key of the signer "
            f"{signer} for {rp_id}. Keep one line"
        )
    return found[0]


# --- The assertion ------------------------------------------------------------


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("a key is in clientDataJSON two times")
    return dict(pairs)


def _client_data(client_json: bytes) -> dict[str, Any]:
    try:
        parsed: Any = json.loads(
            client_json.decode("utf-8"), object_pairs_hook=_unique_keys
        )
    except (ValueError, RecursionError) as exc:
        raise PasskeyError("clientDataJSON is not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise PasskeyError("clientDataJSON is not a JSON object")
    data: dict[str, Any] = parsed  # pyright: ignore[reportUnknownVariableType]
    return data


def check_assertion(
    auth_data: bytes, client_json: bytes, record: bytes, namespace: str, rp_id: str
) -> None:
    """Check a WebAuthn assertion for `record` before a file is written.

    The checks: `clientDataJSON` is a JSON object with no duplicate key; `type`
    is "webauthn.get"; `challenge` is `challenge(record, namespace)`; `origin`
    is exactly `https://<rp_id>`; `crossOrigin` is absent or false and
    `topOrigin` is absent; the text starts with the prefix that OpenSSH needs.
    `authenticatorData` has at least 37 bytes, its rpIdHash is the SHA-256 of
    `rp_id`, its flags have UP and UV and not AT, and extension bytes follow
    only when the flag ED is set. Raise PasskeyError for the first failed check.
    """
    try:
        check_rp_id(rp_id)
    except ValueError as exc:
        raise PasskeyError(f"the passkey host name is not valid: {exc}") from exc
    data = _client_data(client_json)
    if data.get("type") != WEBAUTHN_GET:
        raise PasskeyError("the assertion is not of type webauthn.get")
    expected = challenge(record, namespace)
    got: Any = data.get("challenge")
    if not isinstance(got, str) or not hmac.compare_digest(
        got.encode("utf-8"), expected.encode("ascii")
    ):
        raise PasskeyError("the assertion is for a different challenge")
    origin = f"https://{rp_id}"
    if data.get("origin") != origin:
        raise PasskeyError(f"the assertion is not from the origin {origin}")
    if data.get("crossOrigin", False) is not False:
        raise PasskeyError("the assertion is from a cross-origin frame")
    if "topOrigin" in data:
        raise PasskeyError("the assertion is from a frame of another page")
    prefix = (
        f'{{"type":"{WEBAUTHN_GET}","challenge":"{expected}","origin":"{origin}"'
    ).encode("ascii")
    if not client_json.startswith(prefix):
        raise PasskeyError(
            "clientDataJSON does not start with the order that OpenSSH needs"
        )
    if len(auth_data) < AUTH_DATA_MIN:
        raise PasskeyError("authenticatorData is too short")
    rp_hash = hashlib.sha256(rp_id.encode("ascii")).digest()
    if not hmac.compare_digest(auth_data[:32], rp_hash):
        raise PasskeyError(f"the assertion is not for the host {rp_id}")
    flags = auth_data[32]
    if not flags & UP:
        raise PasskeyError("the assertion has no user presence (flag UP)")
    if not flags & UV:
        raise PasskeyError("the assertion has no user verification (flag UV)")
    if flags & AT:
        raise PasskeyError("the assertion has attested credential data (flag AT)")
    if bool(flags & ED) != (len(auth_data) > AUTH_DATA_MIN):
        raise PasskeyError("the extension data does not agree with the flag ED")


# --- The signature ------------------------------------------------------------


def _der_length(reader: _Reader) -> int:
    size = reader.take(1)[0]
    if size & 0x80:
        raise ValueError("the signature has a long-form DER length")
    return size


def _der_integer(reader: _Reader) -> int:
    if reader.take(1) != b"\x02":
        raise ValueError("the signature has no DER INTEGER")
    body = reader.take(_der_length(reader))
    if not body:
        raise ValueError("the signature has an empty DER INTEGER")
    if body[0] & 0x80:
        raise ValueError("the signature has a negative DER INTEGER")
    if len(body) > 1 and body[0] == 0 and not body[1] & 0x80:
        raise ValueError("the signature has a non-minimal DER INTEGER")
    value = int.from_bytes(body, "big")
    if not 1 <= value < P256_N:
        raise ValueError("the signature has a value out of range")
    return value


def parse_der_signature(der: bytes) -> tuple[int, int]:
    """Return (r, s) of a strict DER ECDSA P-256 signature.

    Only `SEQUENCE { INTEGER r, INTEGER s }` with short-form lengths, minimal
    positive integers, 1 <= r, s < n and no trailing bytes is accepted. Each
    other input raises ValueError.
    """
    reader = _Reader(der)
    if reader.take(1) != b"\x30":
        raise ValueError("the signature is not a DER SEQUENCE")
    body = _Reader(reader.take(_der_length(reader)))
    reader.end()
    r = _der_integer(body)
    s = _der_integer(body)
    body.end()
    return r, s


def _armor(blob: bytes) -> bytes:
    text = base64.b64encode(blob).decode("ascii")
    lines = [text[i : i + ARMOR_WIDTH] for i in range(0, len(text), ARMOR_WIDTH)]
    return "\n".join([ARMOR_BEGIN, *lines, ARMOR_END, ""]).encode("ascii")


def pack_sshsig(
    blob: bytes, namespace: str, auth_data: bytes, client_json: bytes, der_sig: bytes
) -> bytes:
    """Return the armored SSHSIG of a WebAuthn assertion.

    `blob` is the passkey key blob (`key_blob()`). The inner signature is
    `SIG_TYPE`, the string of mpint r and mpint s, the flags byte, the counter,
    the origin, `clientDataJSON` and the extension bytes. This function does not
    run `check_assertion()`; the caller runs it first. Raise ValueError when
    the parts cannot be packed.
    """
    if len(auth_data) < AUTH_DATA_MIN:
        raise ValueError("authenticatorData is too short")
    r, s = parse_der_signature(der_sig)
    origin: Any = _client_data(client_json).get("origin")
    if not isinstance(origin, str):
        raise ValueError("clientDataJSON has no origin")
    inner = (
        _string(SIG_TYPE)
        + _string(_mpint(r) + _mpint(s))
        + auth_data[32:33]
        + auth_data[33:37]
        + _string(origin)
        + _string(client_json)
        + _string(auth_data[AUTH_DATA_MIN:])
    )
    outer = (
        SSHSIG_MAGIC
        + struct.pack(">I", SSHSIG_VERSION)
        + _string(blob)
        + _string(namespace)
        + _string(b"")
        + _string(HASH_ALG)
        + _string(inner)
    )
    return _armor(outer)


# The bytes that OpenSSH's base64 decoder `b64_pton()` skips with the C
# `isspace()`. ssh-keygen calls `msetlocale()`, so the result depends on the C
# library and the locale. In a UTF-8 locale the macOS `isspace()` is also true
# for the single byte 0xA0, so ssh-keygen on macOS skips it, and this set skips
# it too. This set also skips 0x85 (NEL), but only as a margin: no examined
# macOS locale skips it. To skip more bytes here than ssh-keygen does is safe:
# ssh-keygen runs first and is the gate, and this decoder reads only a
# signature that ssh-keygen accepted. If ssh-keygen does not skip such a byte,
# it refuses the file, and the verdict is "not approved" before this code runs.
_B64_SPACE = b" \t\n\v\f\r\x85\xa0"


def _dearmor(armored: bytes) -> bytes:
    """Decode the armor of an SSHSIG as OpenSSH `sshsig_dearmor()` does.

    The rules, from OpenSSH `sshsig.c` and its base64 decoder `b64_pton()`:
    the BEGIN line must be at byte 0 and end with LF or CRLF; the body runs to
    the first LF followed by the END line (a CR before that LF is whitespace);
    text after the END line is ignored; a NUL is accepted only as the last body
    byte, where the body ends; the decoder skips whitespace anywhere and needs
    canonical base64 (padding, zero bits after the last byte). See `_B64_SPACE`
    for the bytes that count as whitespace. So this
    function reads the same bytes that `ssh-keygen -Y verify` checks. Raise
    ValueError for each other input.
    """
    begin = ARMOR_BEGIN.encode("ascii")
    if not armored.startswith(begin):
        raise ValueError("the signature has no SSH SIGNATURE armor")
    rest = armored[len(begin) :]
    if rest.startswith(b"\r\n"):
        rest = rest[2:]
    elif rest.startswith(b"\n"):
        rest = rest[1:]
    else:
        raise ValueError("the signature has no SSH SIGNATURE armor")
    end = rest.find(b"\n" + ARMOR_END.encode("ascii"))
    if end < 0:
        raise ValueError("the signature has no SSH SIGNATURE armor")
    body = rest[:end]
    nul = body.find(b"\0")
    if nul >= 0:
        if nul != len(body) - 1:
            raise ValueError("the signature is not valid base64")
        body = body[:nul]
    text = body.translate(None, _B64_SPACE)
    try:
        decoded = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("the signature is not valid base64") from exc
    if base64.b64encode(decoded) != text:
        raise ValueError("the signature is not valid base64")
    return decoded


def signature_flags(armored: bytes) -> tuple[str, int | None]:
    """Return the signature type of an armored SSHSIG and, if any, its flags.

    For a security-key type (`sk-*` or `webauthn-sk-*`) the second value is the
    flags byte; for each other type it is None. Raise ValueError for bad
    armor, a bad magic, a version other than 1, a length past the end or
    trailing bytes.
    """
    outer = _Reader(_dearmor(armored))
    if outer.take(len(SSHSIG_MAGIC)) != SSHSIG_MAGIC:
        raise ValueError("the signature has no SSHSIG magic")
    if outer.uint32() != SSHSIG_VERSION:
        raise ValueError("the signature is not SSHSIG version 1")
    outer.string()  # the public key
    outer.string()  # the namespace
    outer.string()  # reserved
    outer.string()  # the hash algorithm
    inner = _Reader(outer.string())
    outer.end()
    try:
        sig_type = inner.text()
    except UnicodeDecodeError as exc:
        raise ValueError("the signature type is not text") from exc
    inner.string()  # the signature bytes
    if not sig_type.startswith(SK_PREFIXES):
        inner.end()
        return sig_type, None
    flags = inner.take(1)[0]
    inner.uint32()  # the counter
    if sig_type.startswith("webauthn-"):
        inner.string()  # the origin
        inner.string()  # clientDataJSON
        inner.string()  # the extensions
    inner.end()
    return sig_type, flags
