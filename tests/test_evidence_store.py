"""`evidence/store.py`: the evidence index (work item E-1, docs/SPEC.md section 16)."""

from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from darzi.evidence import Item, ReadResult
from darzi.evidence.store import (
    delete_row,
    open_index,
    replace_source,
    rows_of_folders,
    search,
    update_row,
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
    (row,) = rows_of_folders(conn, "mail-test", None)
    assert (row.text, row.status) == ("", status)


def fts_count(conn: sqlite3.Connection, query: str) -> int:
    """Return the count of `items_fts` matches, as Datasette's search box sees."""
    sql = "SELECT COUNT(*) FROM items_fts WHERE items_fts MATCH ?"
    return int(conn.execute(sql, (query,)).fetchone()[0])


def test_held_row_is_not_found_by_its_title_or_people(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    held = make_item(ref="m3", title="Salary notes", people="Quinn <q@example.com>")
    replace_source(conn, "mail-test", [dataclasses.replace(held, status="held")])
    assert search(conn, "salary") == []
    assert search(conn, "quinn") == []
    assert fts_count(conn, "salary OR quinn") == 0
    # The title and people stay in the items table.
    (row,) = rows_of_folders(conn, "mail-test", None)
    assert (row.title, row.people) == ("Salary notes", "Quinn <q@example.com>")


def test_metadata_row_is_found_by_its_title_and_people(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    item = make_item(ref="m3", title="Salary notes", people="Quinn", status="metadata")
    replace_source(conn, "mail-test", [item])
    assert [i.ref for i in search(conn, "salary")] == ["m3"]
    assert [i.ref for i in search(conn, "quinn")] == ["m3"]


def test_a_row_that_becomes_held_leaves_the_search(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    item = make_item(ref="m3", title="Salary notes", people="Quinn")
    replace_source(conn, "mail-test", [item])
    assert [i.ref for i in search(conn, "salary")] == ["m3"]
    with conn:
        update_row(conn, dataclasses.replace(item, status="held", rule="pay"))
    assert search(conn, "salary") == []
    assert search(conn, "quinn") == []
    assert fts_count(conn, "salary OR quinn") == 0
    with conn:
        update_row(conn, dataclasses.replace(item, status="indexed", rule="pay"))
    assert [i.ref for i in search(conn, "salary")] == ["m3"]
    assert [i.ref for i in search(conn, "quinn")] == ["m3"]


def test_deleting_a_held_row_keeps_the_search_whole(tmp_path: Path) -> None:
    conn = open_index(tmp_path / "e.db")
    items = [
        make_item(ref="m1", title="Salary notes", status="held"),
        make_item(ref="m2", title="Salary plan"),
    ]
    replace_source(conn, "mail-test", items)
    replace_source(conn, "mail-test", items)
    with conn:
        delete_row(conn, "mail-test", "m1")
    assert [i.ref for i in search(conn, "salary")] == ["m2"]
    # A 'delete' with other values than the insert would corrupt the index.
    conn.execute("INSERT INTO items_fts(items_fts) VALUES ('integrity-check')")


def _old_index(path: Path) -> None:
    """Write an index as the version before #89 made it: held titles in FTS5."""
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE items ("
        + ", ".join(f"{c} NOT NULL" for c in _OLD_COLUMNS)
        + ", PRIMARY KEY (source, ref));"
        "CREATE VIRTUAL TABLE items_fts USING fts5("
        "title, people, text, content='items', content_rowid='rowid');"
        "CREATE TRIGGER items_ai AFTER INSERT ON items BEGIN "
        "INSERT INTO items_fts(rowid, title, people, text) "
        "VALUES (new.rowid, new.title, new.people, new.text); END;"
    )
    row = make_item(ref="m1", title="Salary notes", people="Quinn", status="held")
    values = [getattr(row, c) for c in _OLD_COLUMNS]
    values[_OLD_COLUMNS.index("sent_by_owner")] = int(row.sent_by_owner)
    marks = ", ".join("?" for _ in _OLD_COLUMNS)
    with conn:
        conn.execute(f"INSERT INTO items VALUES ({marks})", values)
    conn.close()


_OLD_COLUMNS = (
    "source", "kind", "ref", "date", "title", "people", "folder", "path",
    "thread", "attachments", "sent_by_owner", "status", "rule", "text", "error",
)  # fmt: skip


def test_open_index_upgrades_an_older_index(tmp_path: Path) -> None:
    _old_index(tmp_path / "e.db")
    conn = open_index(tmp_path / "e.db")
    assert search(conn, "salary") == []
    assert search(conn, "quinn") == []
    assert fts_count(conn, "salary OR quinn") == 0
    item = make_item(ref="m2", title="Salary plan")
    replace_source(conn, "git-test", [dataclasses.replace(item, source="git-test")])
    assert [i.ref for i in search(conn, "salary")] == ["m2"]
    conn.close()
    again = open_index(tmp_path / "e.db")
    assert [i.ref for i in search(again, "salary")] == ["m2"]


def test_search_finds_no_held_row_of_an_older_index(tmp_path: Path) -> None:
    _old_index(tmp_path / "e.db")
    conn = sqlite3.connect(tmp_path / "e.db")
    assert search(conn, "salary") == []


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
    assert [i.ref for i in search(conn, "install", status="metadata")] == []
    assert [i.ref for i in search(conn, "install", status="indexed")] == [
        "m1",
        "r@1",
        "m2",
    ]
    # A held row is not found by its title.
    assert search(conn, "install", status="held") == []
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
