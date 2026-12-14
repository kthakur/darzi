"""`evidence/rules.py`: hold rules and owner decisions (work item E-2, SPEC 16)."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from darzi.evidence import Item
from darzi.evidence.config import HoldRule
from darzi.evidence.rules import (
    DECISIONS_YAML,
    Decision,
    add_decision,
    apply,
    load_decisions,
    match_rule,
)
from darzi.facts.repo import InputError

PAY = HoldRule("pay", ("salary", "payslip"), ("subject", "body"), False)
CREDS = HoldRule("creds", ("passwords",), ("name", "folder"), True)


def make_item(**change: Any) -> Item:
    """Return a synthetic mail item; `change` replaces fields."""
    base = Item(
        source="mail-test",
        kind="mail",
        ref="m0",
        date="2026-01-15T10:00:00Z",
        title="Salary slip June",
        people="Test Person <test.person@example.com>",
        folder="Acme.mbox/INBOX.mbox",
        path="Acme.mbox/INBOX.mbox/Messages/1.emlx",
        thread="m0",
        attachments="slip.pdf",
        sent_by_owner=False,
        status="indexed",
        rule="",
        text="",
        error="",
    )
    return dataclasses.replace(base, **change)


# match_rule


def test_rule_matches_whole_words_only() -> None:
    pay = HoldRule("pay", ("salary",), ("subject",), False)
    assert match_rule([pay], {"subject": "Salary slip June"}) is pay
    assert match_rule([pay], {"subject": "salarymen survey"}) is None
    assert match_rule([pay], {"subject": "presalary talk"}) is None


def test_rule_ignores_letter_case_and_finds_words_next_to_punctuation() -> None:
    assert match_rule([PAY], {"subject": "Re: SALARY."}) is PAY
    assert match_rule([PAY], {"body": "your (payslip), attached"}) is PAY


def test_rule_with_words_that_hold_punctuation() -> None:
    tax = HoldRule("tax", ("w-2", "tax return"), ("subject",), False)
    assert match_rule([tax], {"subject": "Your W-2 form"}) is tax
    assert match_rule([tax], {"subject": "tax return 2025"}) is tax
    assert match_rule([tax], {"subject": "aw-2b"}) is None


def test_rule_looks_only_in_its_own_fields() -> None:
    assert match_rule([PAY], {"folder": "salary", "name": "payslip.pdf"}) is None
    assert match_rule([CREDS], {"subject": "passwords"}) is None
    assert match_rule([CREDS], {"name": "passwords.txt"}) is CREDS


def test_missing_field_is_no_match() -> None:
    assert match_rule([PAY], {}) is None
    assert match_rule([], {"subject": "salary"}) is None


def test_first_matching_rule_in_file_order_applies() -> None:
    hr = HoldRule("hr", ("salary",), ("subject",), False)
    fields = {"subject": "salary review"}
    assert match_rule([PAY, hr], fields) is PAY
    assert match_rule([hr, PAY], fields) is hr
    assert match_rule([CREDS, hr, PAY], fields) is hr


# apply


def test_no_rule_is_indexed_with_text() -> None:
    out = apply(make_item(text="body", status="held", rule="x"), None, [])
    assert out == make_item(text="body", status="indexed", rule="")


def test_held_until_decided() -> None:
    out = apply(make_item(text="body"), PAY, [])
    assert out is not None
    assert out.status == "held" and out.text == "" and out.rule == "pay"
    assert out.title == "Salary slip June" and out.attachments == "slip.pdf"


def test_read_decision_is_indexed_with_text() -> None:
    out = apply(
        make_item(text="body"), PAY, [Decision("mail-test", "pay", "*", "read")]
    )
    assert out == make_item(text="body", status="indexed", rule="pay")


def test_metadata_decision_has_no_text() -> None:
    ds = [Decision("mail-test", "pay", "m0", "metadata")]
    out = apply(make_item(text="body"), PAY, ds)
    assert out == make_item(text="", status="metadata", rule="pay")


def test_drop_is_not_added_again() -> None:
    ds = [Decision("mail-test", "pay", "*", "drop")]
    assert apply(make_item(ref="m1"), PAY, ds) is None


def test_specific_ref_wins_over_star() -> None:
    ds = [
        Decision("mail-test", "pay", "*", "drop"),
        Decision("mail-test", "pay", "m1", "read"),
    ]
    out = apply(make_item(ref="m1", text="body"), PAY, ds)
    assert out is not None and out.status == "indexed" and out.text == "body"
    assert apply(make_item(ref="m2", text="body"), PAY, ds) is None
    # The order of the decisions does not change the result.
    out = apply(make_item(ref="m1", text="body"), PAY, ds[::-1])
    assert out is not None and out.status == "indexed"


def test_decision_of_other_source_rule_or_ref_does_not_apply() -> None:
    ds = [
        Decision("files-test", "pay", "*", "read"),
        Decision("mail-test", "hr", "*", "read"),
        Decision("mail-test", "pay", "m9", "read"),
    ]
    out = apply(make_item(text="body"), PAY, ds)
    assert out is not None and out.status == "held" and out.text == ""


# decisions file


def test_missing_file_is_no_decisions(tmp_path: Path) -> None:
    assert load_decisions(tmp_path) == []


def test_empty_file_is_no_decisions(tmp_path: Path) -> None:
    (tmp_path / DECISIONS_YAML).write_text("", encoding="utf-8")
    assert load_decisions(tmp_path) == []


def test_add_decision_round_trip(tmp_path: Path) -> None:
    second = Decision("mail-test", "pay", "m1", "read")
    first = Decision("mail-test", "pay", "*", "drop")
    add_decision(tmp_path, second)
    add_decision(tmp_path, first)
    assert load_decisions(tmp_path) == [first, second]


def test_file_order_is_stable(tmp_path: Path) -> None:
    ds = [
        Decision("mail-test", "pay", "m1", "read"),
        Decision("files-test", "creds", "*", "metadata"),
        Decision("mail-test", "hr", "*", "drop"),
    ]
    for d in ds:
        add_decision(tmp_path, d)
    text = (tmp_path / DECISIONS_YAML).read_text(encoding="utf-8")
    other = tmp_path / "other"
    other.mkdir()
    for d in ds[::-1]:
        add_decision(other, d)
    assert (other / DECISIONS_YAML).read_text(encoding="utf-8") == text
    assert text.startswith("- action: metadata\n  ref: '*'\n  rule: creds\n")


def test_new_decision_replaces_one_for_the_same_ref(tmp_path: Path) -> None:
    add_decision(tmp_path, Decision("mail-test", "pay", "*", "drop"))
    add_decision(tmp_path, Decision("mail-test", "pay", "*", "read"))
    assert load_decisions(tmp_path) == [Decision("mail-test", "pay", "*", "read")]


def test_add_decision_refuses_an_unknown_action(tmp_path: Path) -> None:
    bad = Decision("mail-test", "pay", "*", "keep")  # pyright: ignore[reportArgumentType]
    with pytest.raises(InputError, match="keep"):
        add_decision(tmp_path, bad)
    assert not (tmp_path / DECISIONS_YAML).exists()


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("source: mail-test\n", "list"),
        ("- 1\n", "mapping"),
        ("- {source: mail-test, rule: pay, ref: '*'}\n", "action"),
        ("- {source: mail-test, rule: pay, ref: '*', action: keep}\n", "keep"),
        ("- {source: mail-test, rule: pay, ref: '*', action: read, why: x}\n", "why"),
        ("- {source: '', rule: pay, ref: '*', action: read}\n", "source"),
        ("- {source: mail-test, rule: 3, ref: '*', action: read}\n", "rule"),
        (
            "- {source: mail-test, rule: pay, ref: m1, action: read}\n"
            "- {source: mail-test, rule: pay, ref: m1, action: drop}\n",
            "m1",
        ),
        ("- [\n", "YAML"),
    ],
)
def test_bad_decisions_file_is_an_input_error(
    tmp_path: Path, text: str, words: str
) -> None:
    (tmp_path / DECISIONS_YAML).write_text(text, encoding="utf-8")
    with pytest.raises(InputError, match=words):
        load_decisions(tmp_path)
