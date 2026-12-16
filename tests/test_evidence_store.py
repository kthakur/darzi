"""`evidence/store.py`: the evidence index (work item E-1, docs/SPEC.md section 16)."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from darzi.evidence import Item, ReadResult
from darzi.evidence.store import (
    open_index,
    replace_source,
    rows_of_folders,
    search,
)
from darzi.facts.repo import InputError


def make_item(**change: Any) -> Item:
    """Return a synthetic mail item; `change` replaces fields."""
    base = Item(
        source="mail-test",
        kind="mail",
        ref="m0",
        date="2026-01-15T10:00:00Z",
        title="Install flow review",
        people="Test Person <test.person@example.com>",
        folder="Acme.mbox/INBOX.mbox",
        path="Acme.mbox/INBOX.mbox/Messages/1.emlx",
        thread="m0",
        attachments="",
        sent_by_owner=True,
        status="indexed",
        rule="",
        text="",
        error="",
    )
    return dataclasses.replace(base, **change)


def test_replace_source_is_idempotent(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    items = [make_item(ref="m1", text="pgwidget install flow")]
    assert replace_source(conn, "mail-test", items) == 1
    assert replace_source(conn, "mail-test", items) == 1
    assert len(search(conn, "pgwidget")) == 1


def test_search_returns_the_stored_item(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    item = make_item(ref="m1", text="pgwidget install flow", sent_by_owner=True)
    replace_source(conn, "mail-test", [item])
    assert search(conn, "pgwidget") == [item]


def test_held_row_text_is_not_searchable(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    replace_source(conn, "mail-test", [make_item(ref="m2", status="held", text="")])
    assert search(conn, "payslip") == []


@pytest.mark.parametrize("status", ["held", "metadata"])
def test_text_is_stored_only_for_indexed_rows(tmp_path: Path, status: str) -> None:
    conn = open_index(tmp_path / "e.db")
    held = make_item(ref="m3", title="Monthly note", status=status, text="payslip")
    replace_source(conn, "mail-test", [held])
    assert search(conn, "payslip") == []
    found = search(conn, "monthly")
    assert [i.text for i in found] == [""]
    assert found[0].status == status


def test_stored_text_is_normalized(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    item = make_item(
        ref="m4",
        title="Ｐay ​note",
        people="Test­ Person",
        attachments="slip‍.pdf",
        text="sal​ary \x1b[31mred café\ttab",
    )
    replace_source(conn, "mail-test", [item])
    (row,) = rows_of_folders(conn, "mail-test", None)
    assert row.title == "Pay note"
    assert row.people == "Test Person"
    assert row.attachments == "slip.pdf"
    assert row.text == "salary  [31mred café\ttab"
    assert [i.ref for i in search(conn, "salary")] == ["m4"]


def test_replace_source_removes_old_rows_of_that_source_only(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    replace_source(conn, "mail-test", [make_item(ref="m1", text="alpha")])
    other = make_item(source="git-test", kind="commit", ref="r@1", text="alpha")
    replace_source(conn, "git-test", [other])
    replace_source(conn, "mail-test", [make_item(ref="m2", text="beta")])
    assert [i.ref for i in search(conn, "alpha")] == ["r@1"]
    assert [i.ref for i in search(conn, "beta")] == ["m2"]


def test_an_item_of_another_source_is_refused(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    with pytest.raises(ValueError, match="git-test"):
        replace_source(conn, "mail-test", [make_item(source="git-test")])


def test_a_failed_replace_keeps_the_old_rows(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    replace_source(conn, "mail-test", [make_item(ref="m1", text="alpha")])
    twice = [make_item(ref="m2", text="beta"), make_item(ref="m2", text="beta")]
    with pytest.raises(InputError, match="m2"):
        replace_source(conn, "mail-test", twice)
    assert [i.ref for i in search(conn, "alpha")] == ["m1"]
    assert search(conn, "beta") == []


def test_the_index_survives_a_reopen(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    replace_source(conn, "mail-test", [make_item(ref="m1", text="alpha")])
    conn.close()
    again = open_index(tmp_path / "e.db")
    assert [i.ref for i in search(again, "alpha")] == ["m1"]


def test_index_inside_a_git_repo_is_refused(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    with pytest.raises(InputError, match="outside every git repo"):
        open_index(tmp_path / "e.db")
    assert not (tmp_path / "e.db").exists()


def test_index_below_a_git_repo_is_refused(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    with pytest.raises(InputError, match="outside every git repo"):
        open_index(tmp_path / "a" / "b" / "e.db")
    assert not (tmp_path / "a").exists()


def test_index_through_a_link_into_a_git_repo_is_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    (tmp_path / "out").mkdir()
    link = tmp_path / "out" / "link"
    link.symlink_to(repo / "sub")
    with pytest.raises(InputError, match="outside every git repo"):
        open_index(link / "e.db")
    assert not (repo / "sub" / "e.db").exists()


def test_write_error_says_how_to_correct(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    conn.close()
    with pytest.raises(InputError, match="Check the free disk space"):
        replace_source(conn, "mail-test", [make_item(ref="m1")])


def test_rows_of_folders_returns_the_old_rows(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    items = [
        make_item(ref="a@1", folder="acme"),
        make_item(ref="b@1", folder="other", status="held", text=""),
        make_item(ref="c@1", folder="third"),
    ]
    replace_source(conn, "mail-test", items)
    kept = rows_of_folders(conn, "mail-test", ["acme", "other"])
    assert kept == items[:2]
    assert rows_of_folders(conn, "mail-test", []) == []
    assert rows_of_folders(conn, "mail-test", None) == items


def test_index_folder_is_made(tmp_path: Path) -> None:
    open_index(tmp_path / "a" / "b" / "e.db")
    assert (tmp_path / "a" / "b" / "e.db").is_file()


def _three(tmp_path: Path) -> Any:
    conn = open_index(tmp_path / "e.db")
    replace_source(
        conn,
        "mail-test",
        [
            make_item(ref="m2", date="2026-03-01T09:00:00Z", text="widget"),
            make_item(ref="m1", date="2026-01-10T09:00:00Z", text="widget"),
            make_item(ref="m3", date="2026-02-05T09:00:00Z", status="held"),
        ],
    )
    replace_source(
        conn,
        "git-test",
        [
            make_item(
                source="git-test", ref="r@1", date="2026-02-01T00:00:00Z", text="widget"
            )
        ],
    )
    return conn


def test_search_is_in_date_order(tmp_path: Path) -> None:
    conn = _three(tmp_path)
    assert [i.ref for i in search(conn, "widget")] == ["m1", "r@1", "m2"]


def test_search_filters(tmp_path: Path) -> None:
    conn = _three(tmp_path)
    assert [i.ref for i in search(conn, "widget", source="git-test")] == ["r@1"]
    assert [i.ref for i in search(conn, "widget", date_from="2026-02")] == ["r@1", "m2"]
    assert [i.ref for i in search(conn, "widget", date_to="2026-02")] == ["m1", "r@1"]
    both = search(conn, "widget", date_from="2026-02", date_to="2026-02")
    assert [i.ref for i in both] == ["r@1"]
    assert [i.ref for i in search(conn, "install", status="held")] == ["m3"]
    assert [i.ref for i in search(conn, "widget", limit=1)] == ["m1"]


def test_a_bad_query_is_input_error(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    with pytest.raises(InputError, match="search text"):
        search(conn, '"unclosed')


def test_read_result_holds_items_and_errors() -> None:
    item = make_item()
    result = ReadResult(items=[item], errors=[("a/b.emlx", "bad byte count")])
    assert result.items == [item]
    assert result.errors == [("a/b.emlx", "bad byte count")]
    assert ReadResult().items == [] and ReadResult().errors == []
