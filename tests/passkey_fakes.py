"""A software passkey for the tests (test code only, with `cryptography`).

It makes a P-256 key in memory and gives WebAuthn assertions as a browser and
a passkey would. Each part can change for a negative test. No key is written
to a file, and production code never imports this module or `cryptography`.
"""

from __future__ import annotations

import hashlib
import json
import struct
from dataclasses import dataclass, field
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from darzi.runs.passkey import (
    UP,
    UV,
    Assertion,
    b64url,
    key_blob,
    point_from_spki,
    signed_data,
)

RP_ID = "approve.example.com"
ORIGIN = f"https://{RP_ID}"
# The flags of the spike with a real phone: UP, UV, BE and BS.
SPIKE_FLAGS = 0x1D


def _key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


@dataclass
class SoftPasskey:
    """A P-256 key in memory that signs WebAuthn assertions."""

    rp_id: str = RP_ID
    key: ec.EllipticCurvePrivateKey = field(default_factory=_key)

    def spki(self) -> bytes:
        """Return the public key as SPKI DER, as `getPublicKey()` gives it."""
        return self.key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )

    def point(self) -> bytes:
        """Return the 65-byte uncompressed point."""
        return point_from_spki(self.spki())

    def blob(self) -> bytes:
        """Return the OpenSSH key blob for `rp_id`."""
        return key_blob(self.point(), self.rp_id)

    def sign(self, message: bytes) -> bytes:
        """Return the DER ECDSA-SHA256 signature of `message`."""
        return self.key.sign(message, ec.ECDSA(hashes.SHA256()))

    def assertion(
        self,
        record: bytes,
        namespace: str,
        *,
        flags: int = SPIKE_FLAGS,
        counter: int = 0,
        extensions: bytes = b"",
        rp_hash_of: str | None = None,
        kind: str = "webauthn.get",
        challenge: str | None = None,
        origin: str | None = None,
        extra: dict[str, Any] | None = None,
        order: tuple[str, ...] = ("type", "challenge", "origin"),
        client_json: bytes | None = None,
    ) -> Assertion:
        """Return a signed assertion for `record`; each part can change."""
        values = {
            "type": kind,
            "challenge": challenge or b64url(signed_data(record, namespace)),
            "origin": origin or f"https://{self.rp_id}",
        }
        client: dict[str, Any] = {k: values[k] for k in order}
        client.update(extra or {})
        if client_json is None:
            client_json = json.dumps(client, separators=(",", ":")).encode("utf-8")
        rp_hash = hashlib.sha256((rp_hash_of or self.rp_id).encode()).digest()
        auth_data = rp_hash + bytes([flags]) + struct.pack(">I", counter) + extensions
        message = auth_data + hashlib.sha256(client_json).digest()
        return Assertion(auth_data, client_json, self.sign(message))


def no_uv(flags: int = SPIKE_FLAGS) -> int:
    """Return `flags` without UV."""
    return flags & ~UV


def no_up(flags: int = SPIKE_FLAGS) -> int:
    """Return `flags` without UP."""
    return flags & ~UP
