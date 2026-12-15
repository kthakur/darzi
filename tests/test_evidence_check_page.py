"""Tests of the record page check (docs/SPEC.md section 16, E-6).

Each test writes a synthetic page and a synthetic index in `tmp_path`.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from darzi.evidence import Item
from darzi.evidence.check_page import check_page
from darzi.evidence.store import open_index, replace_source
from darzi.facts.repo import InputError


def mail(ref: str) -> Item:
    return Item(
        source="mail-test",
        kind="mail",
        ref=ref,
        date="2026-01-15T10:00:00Z",
        title="Install flow",
        people="team@example.com",
        folder="Acme.mbox/INBOX.mbox",
        path=f"Acme.mbox/INBOX.mbox/Messages/{ref}.emlx",
        thread=ref,
        attachments="",
        sent_by_owner=False,
        status="indexed",
        rule="",
        text="The install flow is ready.",
        error="",
    )


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    db = open_index(tmp_path / "store" / "evidence.db")
    replace_source(db, "mail-test", [mail("m1"), mail("m2@example.com")])
    return db


def messages(tmp_path: Path, conn: sqlite3.Connection, text: str) -> list[str]:
    page = tmp_path / "page.md"
    page.write_text(text, encoding="utf-8")
    return [f.message for f in check_page(page, conn, tmp_path)]


def test_check_page_findings(tmp_path: Path, conn: sqlite3.Connection) -> None:
    page = (
        "## What I did\n\nI drew the flow. [e:mail-test:m1]\nI met Acme. \n\n"
        "## Owner statements\n\n- o1 (2026-01-01): yes\n"
    )
    kinds = messages(tmp_path, conn, page)
    assert kinds == [
        "sentence has no evidence tag: 'I met Acme.'. Add an e, p or o tag."
    ]


def test_check_page_unresolved_tags(tmp_path: Path, conn: sqlite3.Connection) -> None:
    page = (
        "## What I did\n\n"
        "I drew the flow. [e:mail-test:nope]\n"
        "I wrote the notes. [p:missing.txt]\n"
        "I chose the layout. [o9]\n\n"
        "## Owner statements\n\n- o1 (2026-01-01): yes\n"
    )
    assert messages(tmp_path, conn, page) == [
        "evidence tag is not in the index: [e:mail-test:nope]. "
        "Run facts evidence index, or fix the tag.",
        "path does not exist: [p:missing.txt]. Fix the path.",
        "owner statement is not defined: [o9]. Add it under ## Owner statements.",
    ]


def test_good_page_has_no_findings(tmp_path: Path, conn: sqlite3.Connection) -> None:
    (tmp_path / "notes.txt").write_text("synthetic", encoding="utf-8")
    absolute = tmp_path / "abs.txt"
    absolute.write_text("synthetic", encoding="utf-8")
    page = (
        "# Test Person at Acme\n\nNo tag is needed in the header block.\n\n"
        "## What I did\n\n"
        "![diagram](flow.png)\n"
        "### Install flow\n\n"
        "I drew the flow. [e:mail-test:m1] I wrote the notes. [p:notes.txt]\n"
        "- I kept a copy. [p:" + str(absolute) + "]\n"
        "It worked well? [e:mail-test:m2@example.com] [inferred: the team used it]\n"
        "I chose the layout! [o1]\n"
        "Version 2.5 of the flow shipped in one week. [e:mail-test:m1]\n\n"
        "## Owner statements\n\n"
        "- o1 (2026-01-01): I made the layout decision.\n"
        "Text here is not checked.\n"
    )
    assert messages(tmp_path, conn, page) == []


def test_inferred_with_empty_reason(tmp_path: Path, conn: sqlite3.Connection) -> None:
    page = "## What I did\n\nThe team liked it. [e:mail-test:m1] [inferred: ]\n"
    assert messages(tmp_path, conn, page) == [
        "inferred tag has no reason: 'The team liked it.'. "
        "Write the reason after inferred:."
    ]


def test_inferred_alone_is_not_evidence(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    page = "## What I did\n\nThe team liked it. [inferred: it was used]\n"
    assert messages(tmp_path, conn, page) == [
        "sentence has no evidence tag: 'The team liked it.'. Add an e, p or o tag."
    ]


def test_text_without_full_stop_is_a_sentence(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    page = "## What I did\n\nI led the work\n"
    assert messages(tmp_path, conn, page) == [
        "sentence has no evidence tag: 'I led the work'. Add an e, p or o tag."
    ]


def test_owner_statement_needs_date_and_text(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    page = (
        "## What I did\n\nI chose it. [o1]\nI ran it. [o2]\n\n"
        "## Owner statements\n\n- o1: no date\n- o2 (2026-01-01): yes\n"
    )
    assert messages(tmp_path, conn, page) == [
        "owner statement is not defined: [o1]. Add it under ## Owner statements."
    ]


def test_owner_statement_on_another_section_is_not_defined(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    page = "## What I did\n\nI chose it. [o1]\n- o1 (2026-01-01): yes\n"
    found = messages(tmp_path, conn, page)
    assert "owner statement is not defined: [o1]. " in found[0]


def test_finding_location_is_page_and_line(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    page = tmp_path / "page.md"
    page.write_text("## What I did\n\nOne. [e:mail-test:m1]\nTwo.\n", encoding="utf-8")
    [finding] = check_page(page, conn, tmp_path)
    assert finding.location == f"{page}:4"
    assert finding.severity == "error"


def test_escaped_brackets_in_a_tag_name_a_ref(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    replace_source(conn, "mail-test", [mail("a[1].txt"), mail("b\\c"), mail("m1")])
    (tmp_path / "x[2].txt").write_text("synthetic", encoding="utf-8")
    page = (
        "## What I did\n\n"
        "I wrote the list. [e:mail-test:a\\[1\\].txt]\n"
        "I wrote the note. [e:mail-test:b\\\\c]\n"
        "I kept a file. [p:x\\[2\\].txt]\n"
    )
    assert messages(tmp_path, conn, page) == []


def test_unescaped_bracket_in_a_tag_is_not_a_tag(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    replace_source(conn, "mail-test", [mail("a[1].txt")])
    page = "## What I did\n\nI wrote the list. [e:mail-test:a[1].txt]\n"
    fix = "Add an e, p or o tag."
    assert messages(tmp_path, conn, page) == [
        f"sentence has no evidence tag: 'I wrote the list.'. {fix}",
        f"sentence has no evidence tag: '[e:mail-test:a[1].txt]'. {fix}",
    ]


def test_escaped_tag_with_a_ref_not_in_the_index(
    tmp_path: Path, conn: sqlite3.Connection
) -> None:
    page = "## What I did\n\nI wrote the list. [e:mail-test:a\\[9\\].txt]\n"
    assert messages(tmp_path, conn, page) == [
        "evidence tag is not in the index: [e:mail-test:a\\[9\\].txt]. "
        "Run facts evidence index, or fix the tag."
    ]


def test_page_that_cannot_be_read(tmp_path: Path, conn: sqlite3.Connection) -> None:
    with pytest.raises(InputError, match="cannot be read"):
        check_page(tmp_path / "absent.md", conn, tmp_path)
