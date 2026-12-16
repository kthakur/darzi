"""One text model for the hold rules and the index (docs/SPEC.md section 16).

The hold rules and the FTS5 index must agree on what a word is: each
difference lets held text into the index. These tests use synthetic text only.
"""

from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from darzi.evidence import Item
from darzi.evidence.config import HoldRule
from darzi.evidence.rules import Decision, match_rule, safety_net
from darzi.evidence.store import open_index, replace_source, rows_of_folders, search
from darzi.evidence.words import normalize, phrase

PAY = HoldRule("pay", ("salary", "café"), ("body",), False)
SUBJECT_PAY = HoldRule("subject-pay", ("salary",), ("subject",), False)


def make_item(**change: Any) -> Item:
    """Return a synthetic mail item; `change` replaces fields."""
    base = Item(
        source="mail-test",
        kind="mail",
        ref="m1",
        date="2026-01-15T10:00:00Z",
        title="Install flow",
        people="Acme Team <team@example.com>",
        folder="Acme.mbox/INBOX.mbox",
        path="Acme.mbox/INBOX.mbox/Messages/1.emlx",
        thread="m1",
        attachments="",
        sent_by_owner=False,
        status="indexed",
        rule="",
        text="The pgwidget install flow is ready.",
        error="",
    )
    return dataclasses.replace(base, **change)


# normalize: one function before matching and before storage


@pytest.mark.parametrize(
    "mark",
    [
        "​",  # zero-width space
        "‌",  # zero-width non-joiner
        "‍",  # zero-width joiner
        "⁠",  # word joiner
        "­",  # soft hyphen
        "‎",  # left-to-right mark
        "‏",  # right-to-left mark
        "﻿",  # byte-order mark
    ],
)
def test_normalize_removes_format_characters(mark: str) -> None:
    assert normalize(f"sal{mark}ary") == "salary"


@pytest.mark.parametrize(
    "mark",
    [
        "\x1b",  # escape
        "\x07",  # bell
        "\x7f",  # delete
        "\x00",  # NUL
        "\x1e",  # record separator
        "\x85",  # next line (C1)
    ],
)
def test_normalize_makes_each_control_character_a_space(mark: str) -> None:
    assert normalize(f"sal{mark}ary") == "sal ary"
    assert normalize(f"ｓａｌ{mark}ary") == "sal ary"


def test_control_character_separates_words_for_the_rule_and_the_index(
    tmp_path: Path,
) -> None:
    text = "08:00\x00Salary review"
    assert match_rule([PAY], {"body": text}) is PAY
    conn = open_index(tmp_path / "e.db")
    replace_source(conn, "mail-test", [make_item(text=text)])
    assert [i.ref for i in search(conn, "salary")] == ["m1"]
    # The safety net finds the word too: the row goes in with no rule (as
    # when the matcher misses it), and the net holds it.
    conn = open_index(tmp_path / "net.db")

    def check(c: sqlite3.Connection) -> None:
        safety_net(c, "mail-test", [PAY], [])

    replace_source(conn, "mail-test", [make_item(text=text)], check=check)
    row = _rows(conn)["m1"]
    assert (row.status, row.rule, row.text) == ("held", "pay", "")


def test_normalize_keeps_tab_newline_and_carriage_return() -> None:
    assert normalize("a\tb\nc\rd") == "a\tb\nc\rd"


def test_normalize_is_nfkc() -> None:
    assert normalize("ｓａｌａｒｙ") == "salary"
    assert normalize("café") == "café"
    # The format character goes first, so the accent composes.
    assert normalize("cafe​́") == "café"


def test_normalize_of_plain_text_is_the_same_text() -> None:
    text = "Test Person <test.person@example.com>, 555-0100: Acme notes."
    assert normalize(text) == text


# One definition of a whole word, the same as the index


@pytest.mark.parametrize(
    "text",
    [
        "annual_salary: 123456",
        "your_salary_2026",
        "sal​ary 9999",
        "sal­ary 9999",
        "sal⁠ary 9999",
        "ｓａｌａｒｙ",
        "SALARY.",
        "salary-slip",
        "Your Sálary",
        "café plan",
        "CAFE plan",
    ],
)
def test_rule_holds_each_form_of_a_word(text: str) -> None:
    assert match_rule([PAY], {"body": text}) is PAY


@pytest.mark.parametrize(
    "text", ["salaryman", "presalary", "salary2026", "s a l a r y"]
)
def test_word_inside_a_longer_word_is_not_held(text: str) -> None:
    assert match_rule([PAY], {"body": text}) is None


def test_words_of_a_rule_word_match_across_separators() -> None:
    tax = HoldRule("tax", ("tax return",), ("subject",), False)
    assert match_rule([tax], {"subject": "tax_return 2025"}) is tax
    assert match_rule([tax], {"subject": "tax​ return"}) is tax
    assert match_rule([tax], {"subject": "taxreturn"}) is None


# Each text that the index finds for a word, the rule holds too


SAMPLES = [
    "annual_salary: 123456",
    "your_salary_2026",
    "salary",
    "salary",
    "sǟlary",
    "sālary",
    "q̃x salary",
    "salःary",
    "sal⃝ary",
    "SALARY",
    "salaryman",
    "İstanbul office",
    "Gehaltß list",
    "sal​ary",
    "ｓａｌａｒｙ",
    "café",
    "cafés",
]
WORDS = ["salary", "café", "istanbul", "gehaltß", "qx"]


def test_rule_holds_each_text_that_the_index_finds(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    items = [make_item(ref=f"m{n}", text=t) for n, t in enumerate(SAMPLES)]
    replace_source(conn, "mail-test", items)
    for word in WORDS:
        rule = HoldRule("r", (word,), ("body",), False)
        by_index = {i.ref for i in search(conn, phrase(word), limit=1000)}
        by_rule = {i.ref for i in items if match_rule([rule], {"body": i.text})}
        assert by_index <= by_rule, word


def test_phrase_quotes_the_word() -> None:
    assert phrase("salary") == '"salary"'
    assert phrase('say "hi"') == '"say ""hi"""'
    assert phrase("sal​ary") == '"salary"'


# The safety net: the index checks each body word again


def _rows(conn: sqlite3.Connection, source: str = "mail-test") -> dict[str, Item]:
    return {i.ref: i for i in rows_of_folders(conn, source, None)}


def test_safety_net_holds_a_row_that_the_matcher_passed(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    items = [
        make_item(ref="m1", text="Your salary: 9999"),
        make_item(ref="m2"),
    ]
    changes: dict[str, Item | None] = {}

    def check(c: sqlite3.Connection) -> None:
        changes.update(safety_net(c, "mail-test", [PAY], []))

    replace_source(conn, "mail-test", items, check=check)
    rows = _rows(conn)
    assert (rows["m1"].status, rows["m1"].rule, rows["m1"].text) == ("held", "pay", "")
    assert rows["m2"].status == "indexed"
    assert set(changes) == {"m1"}
    assert search(conn, "salary") == []


def test_safety_net_follows_the_decisions(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    items = [
        make_item(ref="m1", text="salary one"),
        make_item(ref="m2", text="salary two"),
        make_item(ref="m3", text="salary three"),
    ]
    decisions = [
        Decision("mail-test", "pay", "m1", "read"),
        Decision("mail-test", "pay", "m2", "metadata"),
        Decision("mail-test", "pay", "m3", "drop"),
    ]
    changes: dict[str, Item | None] = {}

    def check(c: sqlite3.Connection) -> None:
        changes.update(safety_net(c, "mail-test", [PAY], decisions))

    replace_source(conn, "mail-test", items, check=check)
    rows = _rows(conn)
    assert (rows["m1"].status, rows["m1"].rule, rows["m1"].text) == (
        "indexed",
        "pay",
        "salary one",
    )
    assert (rows["m2"].status, rows["m2"].text) == ("metadata", "")
    assert "m3" not in rows
    assert changes["m3"] is None


def test_safety_net_checks_only_body_rules_rows_of_its_source_and_new_rows(
    tmp_path: Path,
) -> None:
    conn = open_index(tmp_path / "e.db")
    replace_source(conn, "other", [make_item(source="other", text="salary")])
    items = [
        make_item(ref="m1", title="salary", text="plain"),
        make_item(ref="m2", text="salary", status="metadata", rule="hr"),
    ]
    holds = [SUBJECT_PAY, PAY]

    def check(c: sqlite3.Connection) -> None:
        assert safety_net(c, "mail-test", holds, []) == {}

    replace_source(conn, "mail-test", items, check=check)
    assert _rows(conn, "other")["m1"].status == "indexed"


def test_safety_net_takes_the_first_rule_in_file_order(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    hr = HoldRule("hr", ("salary",), ("body",), False)

    def check(c: sqlite3.Connection) -> None:
        safety_net(c, "mail-test", [hr, PAY], [])

    replace_source(conn, "mail-test", [make_item(text="salary")], check=check)
    assert _rows(conn)["m1"].rule == "hr"


def test_safety_net_word_cannot_inject_query_syntax(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    odd = HoldRule("odd", ("install OR nothing", 'say "hi', "NEAR("), ("body",), False)

    def check(c: sqlite3.Connection) -> None:
        assert safety_net(c, "mail-test", [odd], []) == {}

    replace_source(conn, "mail-test", [make_item()], check=check)
    assert _rows(conn)["m1"].status == "indexed"


def test_a_failed_safety_net_leaves_the_old_rows(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    replace_source(conn, "mail-test", [make_item(ref="old")])

    def check(c: sqlite3.Connection) -> None:
        raise RuntimeError("crash")

    with pytest.raises(RuntimeError):
        replace_source(conn, "mail-test", [make_item(ref="new")], check=check)
    assert set(_rows(conn)) == {"old"}
