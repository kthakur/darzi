"""`evidence/config.py`: [evidence] in facts.toml (work item E-1, SPEC section 16)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from darzi.config import FACTS_TOML
from darzi.evidence.config import (
    EvidenceConfig,
    HoldRule,
    SourceConfig,
    load_evidence_config,
)
from darzi.facts.repo import InputError

from .conftest import DATA

ONE_SOURCE = """
[[evidence.source]]
id = "mail-test"
kind = "mail"
path = "/archive/mail"
include = ["Acme.mbox/*"]
owner_addresses = ["test.person@example.com"]
"""

PAY = """
[[evidence.hold]]
rule = "pay"
words = ["salary", "payslip"]
fields = ["subject", "body", "name"]
"""


def write_facts_toml(root: Path, text: str = ONE_SOURCE) -> Path:
    """Write `text` as the facts.toml of `root` and return `root`."""
    (root / FACTS_TOML).write_text(text, encoding="utf-8")
    return root


def test_config_defaults(tmp_path: Path) -> None:
    cfg = load_evidence_config(write_facts_toml(tmp_path))
    assert cfg.index == Path.home() / ".local/share/darzi/evidence.db"
    assert cfg.text_limit == 20000
    assert cfg.sources == (
        SourceConfig(
            id="mail-test",
            kind="mail",
            path=Path("/archive/mail"),
            include=("Acme.mbox/*",),
            owner_addresses=("test.person@example.com",),
        ),
    )
    assert cfg.holds == ()


def test_no_facts_toml_or_no_section_gives_the_defaults(tmp_path: Path) -> None:
    empty = EvidenceConfig(
        index=Path.home() / ".local/share/darzi/evidence.db",
        text_limit=20000,
        sources=(),
        holds=(),
    )
    assert load_evidence_config(tmp_path) == empty
    assert load_evidence_config(write_facts_toml(tmp_path, "[owner]\n")) == empty


def test_index_and_paths_are_resolved(tmp_path: Path) -> None:
    text = (
        '[evidence]\nindex = "~/idx/e.db"\ntext_limit = 500\n'
        '[[evidence.source]]\nid = "files-test"\nkind = "files"\n'
        'path = "archive/files"\ninclude = ["*"]\n'
        '[[evidence.source]]\nid = "git-test"\nkind = "git"\n'
        'path = "~/code"\ninclude = ["*"]\n'
    )
    cfg = load_evidence_config(write_facts_toml(tmp_path, text))
    assert cfg.index == Path.home() / "idx" / "e.db"
    assert cfg.text_limit == 500
    assert [s.path for s in cfg.sources] == [
        tmp_path / "archive" / "files",
        Path.home() / "code",
    ]
    assert [s.kind for s in cfg.sources] == ["files", "git"]
    assert cfg.sources[0].owner_addresses == ()


def test_hold_rules_keep_the_file_order(tmp_path: Path) -> None:
    creds = (
        '[[evidence.hold]]\nrule = "creds"\nwords = ["passwords"]\n'
        'fields = ["name", "folder"]\nnever_open = true\n'
    )
    cfg = load_evidence_config(write_facts_toml(tmp_path, ONE_SOURCE + PAY + creds))
    assert cfg.holds == (
        HoldRule("pay", ("salary", "payslip"), ("subject", "body", "name"), False),
        HoldRule("creds", ("passwords",), ("name", "folder"), True),
    )


def test_the_synthetic_data_root_has_an_evidence_section() -> None:
    cfg = load_evidence_config(DATA)
    assert [s.id for s in cfg.sources] == ["mail-test", "git-test", "files-test"]
    assert all(s.path.is_relative_to(DATA / "evidence") for s in cfg.sources)
    assert [h.rule for h in cfg.holds] == ["pay", "creds"]


def test_config_unknown_kind_is_exit_2_error(tmp_path: Path) -> None:
    root = write_facts_toml(tmp_path, ONE_SOURCE.replace('"mail"', '"fax"'))
    with pytest.raises(InputError, match="mail-test") as info:
        load_evidence_config(root)
    assert "mail, git or files" in str(info.value)


def test_a_mail_path_can_be_an_olm_file(tmp_path: Path) -> None:
    text = ONE_SOURCE.replace('"/archive/mail"', '"archive/Archive.olm"')
    text = text.replace('"Acme.mbox/*"', '"*/Inbox"')
    (src,) = load_evidence_config(write_facts_toml(tmp_path, text)).sources
    assert src.kind == "mail"
    assert src.path == tmp_path / "archive" / "Archive.olm"
    assert src.include == ("*/Inbox",)


def test_a_mail_source_has_no_before_by_default(tmp_path: Path) -> None:
    (src,) = load_evidence_config(write_facts_toml(tmp_path)).sources
    assert src.before is None


@pytest.mark.parametrize("value", ["2020-01-01", '"2020-01-01"'])
def test_before_is_a_toml_date_or_an_iso_text(tmp_path: Path, value: str) -> None:
    text = ONE_SOURCE + f"before = {value}\n"
    (src,) = load_evidence_config(write_facts_toml(tmp_path, text)).sources
    assert src.before == date(2020, 1, 1)


@pytest.mark.parametrize("kind", ["git", "files"])
def test_before_on_a_source_that_is_not_mail_is_an_error(
    tmp_path: Path, kind: str
) -> None:
    text = ONE_SOURCE.replace('"mail"', f'"{kind}"') + "before = 2020-01-01\n"
    with pytest.raises(InputError, match="before") as info:
        load_evidence_config(write_facts_toml(tmp_path, text))
    assert "mail-test" in str(info.value)
    assert "only for a mail source" in str(info.value)


@pytest.mark.parametrize(
    "value",
    [
        "2020-01-01T10:00:00",
        "2020-01-01T10:00:00Z",
        "10:00:00",
        '"2020-1-1"',
        '"2020-13-01"',
        '"01/01/2020"',
        '"2020-01-01T00:00:00"',
        '""',
        "20200101",
        "true",
        '["2020-01-01"]',
    ],
)
def test_an_invalid_before_is_an_error(tmp_path: Path, value: str) -> None:
    text = ONE_SOURCE + f"before = {value}\n"
    with pytest.raises(InputError, match="before") as info:
        load_evidence_config(write_facts_toml(tmp_path, text))
    assert "YYYY-MM-DD" in str(info.value)
    assert str(info.value).endswith("Write a date such as 2020-01-01.")


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("evidence = 1\n", "[evidence]"),
        ("[evidence]\nindex = 3\n", "index"),
        ('[evidence]\nindex = " "\n', "index"),
        ("[evidence]\ntext_limit = 0\n", "text_limit"),
        ("[evidence]\ntext_limit = true\n", "text_limit"),
        ('[evidence]\ntext_limit = "9"\n', "text_limit"),
        ("[evidence]\nindx = 'x'\n", "indx"),
        ("[evidence]\nsource = 1\n", "source"),
        ("[evidence]\nhold = 1\n", "hold"),
        (ONE_SOURCE + ONE_SOURCE, "mail-test"),
        (ONE_SOURCE.replace('id = "mail-test"\n', ""), "id"),
        (ONE_SOURCE.replace('path = "/archive/mail"\n', ""), "path"),
        (ONE_SOURCE.replace('["Acme.mbox/*"]', '"Acme.mbox/*"'), "include"),
        (ONE_SOURCE.replace('["Acme.mbox/*"]', "[]"), "include"),
        (ONE_SOURCE.replace('["test.person@example.com"]', "[1]"), "owner_addresses"),
        (ONE_SOURCE + 'colour = "red"\n', "colour"),
        (ONE_SOURCE + PAY.replace('"name"]', '"title"]'), "title"),
        (ONE_SOURCE + PAY.replace('["salary", "payslip"]', "[]"), "words"),
        (ONE_SOURCE + PAY.replace('rule = "pay"\n', ""), "rule"),
        (ONE_SOURCE + PAY + "never_open = 1\n", "never_open"),
        (ONE_SOURCE + PAY + "never_opn = true\n", "never_opn"),
        (ONE_SOURCE + PAY + PAY, "pay"),
        ("[evidence\n", "TOML"),
    ],
)
def test_bad_values_are_input_errors(tmp_path: Path, text: str, words: str) -> None:
    with pytest.raises(InputError, match=words.replace("[", r"\[")):
        load_evidence_config(write_facts_toml(tmp_path, text))
