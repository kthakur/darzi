"""The `[approval.passkey]` settings (W-17.3, design 2026-12-05, section 5.1)."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from darzi import config
from darzi.config import FACTS_TOML, Approval, PasskeySettings, load_config
from darzi.facts.repo import InputError

from .conftest import DATA

BASE = (
    "[approval]\n"
    'signer = "owner"\n'
    'namespace = "darzi-approval"\n'
    'allowed_signers = "allowed_signers"\n'
)
CRED = "A" * 22  # 16 bytes in base64url, no padding.


def _load(tmp_path: Path, table: str) -> PasskeySettings | None:
    (tmp_path / FACTS_TOML).write_text(BASE + table, encoding="utf-8")
    return load_config(tmp_path).passkey


def _passkey(**values: str) -> str:
    lines = "".join(f"{k} = {v}\n" for k, v in values.items())
    return "[approval.passkey]\n" + lines


def test_the_three_keys_parse(tmp_path: Path) -> None:
    table = _passkey(
        rp_id='"approve.example.com"', port="8765", credential_id=f'"{CRED}"'
    )
    assert _load(tmp_path, table) == PasskeySettings("approve.example.com", 8765, CRED)


def test_no_credential_id_parses(tmp_path: Path) -> None:
    table = _passkey(rp_id='"approve.example.com"', port="8765")
    assert _load(tmp_path, table) == PasskeySettings("approve.example.com", 8765, None)


def test_an_absent_table_is_none_and_changes_nothing(tmp_path: Path) -> None:
    assert _load(tmp_path, "") is None
    with_table = tmp_path / "with"
    with_table.mkdir()
    _load(with_table, _passkey(rp_id='"approve.example.com"', port="8765"))
    assert load_config(with_table).approval == load_config(tmp_path).approval
    assert load_config(tmp_path).approval == Approval(
        "owner", "darzi-approval", "allowed_signers", None
    )


def test_the_synthetic_data_root_has_the_passkey_path_off() -> None:
    assert load_config(DATA).passkey is None


@pytest.mark.parametrize(
    ("table", "word"),
    [
        ("passkey = 1\n", "approval.passkey must be a table"),
        (_passkey(port="8765"), "rp_id"),
        (_passkey(rp_id="1", port="8765"), "rp_id"),
        (_passkey(rp_id='"https://approve.example.com"', port="8765"), "rp_id"),
        (_passkey(rp_id='"approve.example.com:443"', port="8765"), "rp_id"),
        (_passkey(rp_id='"approve.example.com/x"', port="8765"), "rp_id"),
        (_passkey(rp_id='"owner@example.com"', port="8765"), "rp_id"),
        (_passkey(rp_id='"Approve.Example.com"', port="8765"), "rp_id"),
        (_passkey(rp_id='"approve.example.com."', port="8765"), "rp_id"),
        (_passkey(rp_id='"192.0.2.10"', port="8765"), "rp_id"),
        (_passkey(rp_id='"[::1]"', port="8765"), "rp_id"),
        (_passkey(rp_id='"localhost"', port="8765"), "rp_id"),
        (_passkey(rp_id='""', port="8765"), "rp_id"),
        (_passkey(rp_id='"bücher.example.com"', port="8765"), "rp_id"),
        (_passkey(rp_id='"approve.example.com"'), "port"),
        (_passkey(rp_id='"approve.example.com"', port='"8765"'), "port"),
        (_passkey(rp_id='"approve.example.com"', port="true"), "port"),
        (_passkey(rp_id='"approve.example.com"', port="80"), "port"),
        (_passkey(rp_id='"approve.example.com"', port="1023"), "port"),
        (_passkey(rp_id='"approve.example.com"', port="70000"), "port"),
        (_passkey(rp_id='"approve.example.com"', port="8765.0"), "port"),
        (
            _passkey(
                rp_id='"approve.example.com"', port="8765", credential_id=f'"{CRED}=="'
            ),
            "credential_id",
        ),
        (
            _passkey(
                rp_id='"approve.example.com"',
                port="8765",
                credential_id='"' + "A" * 20 + '+/"',
            ),
            "credential_id",
        ),
        (
            _passkey(
                rp_id='"approve.example.com"', port="8765", credential_id='"AAAA"'
            ),
            "credential_id",
        ),
        (
            _passkey(
                rp_id='"approve.example.com"',
                port="8765",
                credential_id='"' + "A" * 1366 + '"',
            ),
            "credential_id",
        ),
        (
            _passkey(rp_id='"approve.example.com"', port="8765", credential_id="16"),
            "credential_id",
        ),
        (
            # Unused bits that are not zero: not the text that b64url() gives.
            _passkey(
                rp_id='"approve.example.com"',
                port="8765",
                credential_id='"' + "A" * 21 + 'B"',
            ),
            "credential_id",
        ),
        (
            _passkey(rp_id='"approve.example.com"', port="8765", uv="false"),
            "unknown key uv",
        ),
        (
            _passkey(rp_id='"approve.example.com"', port="8765", host='"0.0.0.0"'),
            "unknown key host",
        ),
    ],
)
def test_bad_settings_are_refused(tmp_path: Path, table: str, word: str) -> None:
    with pytest.raises(InputError, match=word):
        _load(tmp_path, table)


def test_an_environment_variable_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (
        "DARZI_PASSKEY",
        "DARZI_PASSKEY_RP_ID",
        "DARZI_PASSKEY_PORT",
        "DARZI_PASSKEY_CREDENTIAL_ID",
        "DARZI_RP_ID",
        "DARZI_BIND",
        "DARZI_TEST_MODE",
    ):
        monkeypatch.setenv(name, "0.0.0.0")
    assert _load(tmp_path, "") is None
    table = _passkey(rp_id='"approve.example.com"', port="8765")
    assert _load(tmp_path, table) == PasskeySettings("approve.example.com", 8765, None)


def test_the_passkey_settings_read_no_environment() -> None:
    for function in (
        config._passkey,  # pyright: ignore[reportPrivateUsage]
        config._rp_id,  # pyright: ignore[reportPrivateUsage]
        config._port,  # pyright: ignore[reportPrivateUsage]
        config._credential_id,  # pyright: ignore[reportPrivateUsage]
    ):
        source = inspect.getsource(function)
        for word in ("os.environ", "getenv", "sys.argv"):
            assert word not in source
