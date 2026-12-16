"""The evidence index: one SQLite file with an FTS5 table (docs/SPEC.md section 16).

The FTS5 table `items_fts` uses `content='items'`, so that Datasette shows a
search box. Triggers keep it in step with `items`. The index file must be
outside every git repo.
"""

import sqlite3
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any, cast

from darzi.evidence import Item, ItemKind, ItemStatus
from darzi.evidence.words import normalize
from darzi.facts.repo import InputError
from darzi.paths import exists

COLUMNS = (
    "source",
    "kind",
    "ref",
    "date",
    "title",
    "people",
    "folder",
    "path",
    "thread",
    "attachments",
    "sent_by_owner",
    "status",
    "rule",
    "text",
    "error",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    ref TEXT NOT NULL,
    date TEXT NOT NULL,
    title TEXT NOT NULL,
    people TEXT NOT NULL,
    folder TEXT NOT NULL,
    path TEXT NOT NULL,
    thread TEXT NOT NULL,
    attachments TEXT NOT NULL,
    sent_by_owner INTEGER NOT NULL,
    status TEXT NOT NULL,
    rule TEXT NOT NULL,
    text TEXT NOT NULL,
    error TEXT NOT NULL,
    PRIMARY KEY (source, ref)
);
CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
    title, people, text, content='items', content_rowid='rowid'
);
CREATE TRIGGER IF NOT EXISTS items_ai AFTER INSERT ON items BEGIN
    INSERT INTO items_fts(rowid, title, people, text)
    VALUES (new.rowid, new.title, new.people, new.text);
END;
CREATE TRIGGER IF NOT EXISTS items_ad AFTER DELETE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, title, people, text)
    VALUES ('delete', old.rowid, old.title, old.people, old.text);
END;
CREATE TRIGGER IF NOT EXISTS items_au AFTER UPDATE ON items BEGIN
    INSERT INTO items_fts(items_fts, rowid, title, people, text)
    VALUES ('delete', old.rowid, old.title, old.people, old.text);
    INSERT INTO items_fts(rowid, title, people, text)
    VALUES (new.rowid, new.title, new.people, new.text);
END;
"""


def _git_repo_above(folder: Path) -> Path | None:
    """Return the first folder at or above `folder` that holds `.git`, or None."""
    for place in (folder, *folder.parents):
        if exists(place / ".git"):
            return place
    return None


def open_index(path: Path) -> sqlite3.Connection:
    """Open the index file `path`; make it and its tables when they are absent.

    Raises InputError when the file is inside a git repo: a folder at or above
    the folder of the file, with its links resolved, holds `.git`. Then the
    function makes no file.
    """
    # Links are resolved first: a link must not lead the index into a repo.
    target = path.expanduser().resolve()
    repo = _git_repo_above(target.parent)
    if repo is not None:
        raise InputError(
            f"The evidence index {target} is inside the git repo {repo}. "
            "Put the index outside every git repo: set [evidence] index in "
            "facts.toml."
        )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(target)
        conn.executescript(_SCHEMA)
    except (OSError, sqlite3.Error) as exc:
        raise InputError(
            f"The evidence index {target} cannot be opened: {exc}. "
            "Check the path and the permissions of its folder."
        ) from exc
    return conn


def _row(source: str, item: Item) -> tuple[Any, ...]:
    if item.source != source:
        raise ValueError(
            f"The item {item.ref} is of the source {item.source}, not {source}."
        )
    text = normalize(item.text) if item.status == "indexed" else ""
    return (
        item.source,
        item.kind,
        item.ref,
        item.date,
        normalize(item.title),
        normalize(item.people),
        item.folder,
        item.path,
        item.thread,
        normalize(item.attachments),
        int(item.sent_by_owner),
        item.status,
        item.rule,
        text,
        item.error,
    )


def replace_source(
    conn: sqlite3.Connection,
    source: str,
    items: Iterable[Item],
    *,
    check: Callable[[sqlite3.Connection], None] | None = None,
) -> int:
    """Replace all rows of `source` with `items` in one transaction.

    Stores `text` only for an `indexed` item. The title, people, attachment
    names and text are stored through `normalize`, the same function that
    makes the text the hold rules see. `check` (the safety net of the hold
    rules) runs after the rows are written, in the same transaction: when it
    raises, nothing changes. Returns the count of rows written. Raises
    ValueError for an item of another source, and InputError when two items
    have the same `ref`. On an error the old rows stay.
    """
    rows = [_row(source, item) for item in items]
    marks = ", ".join("?" for _ in COLUMNS)
    try:
        with conn:
            conn.execute("DELETE FROM items WHERE source = ?", (source,))
            for row in rows:
                try:
                    conn.execute(
                        f"INSERT INTO items ({', '.join(COLUMNS)}) VALUES ({marks})",
                        row,
                    )
                except sqlite3.IntegrityError as exc:
                    raise InputError(
                        f"The source {source} has two items with the ref {row[2]}. "
                        "Each item of a source needs its own ref."
                    ) from exc
            if check is not None:
                check(conn)
    except sqlite3.Error as exc:
        raise InputError(
            f"The evidence index cannot be written: {exc}. "
            "Check the free disk space and the permissions of the index file."
        ) from exc
    return len(rows)


def rows_of_folders(
    conn: sqlite3.Connection, source: str, folders: Sequence[str] | None
) -> list[Item]:
    """Return the rows of `source` whose `folder` is in `folders`, by ref.

    `folders = None` returns each row of `source`.
    """
    if folders is not None and not folders:
        return []
    where = "source = ?"
    args = [source]
    if folders is not None:
        where += f" AND folder IN ({', '.join('?' for _ in folders)})"
        args += folders
    try:
        rows = conn.execute(
            f"SELECT {', '.join(COLUMNS)} FROM items WHERE {where} ORDER BY ref",
            args,
        ).fetchall()
    except sqlite3.Error as exc:
        raise InputError(
            f"The evidence index cannot be read: {exc}. "
            "Check the permissions of the index file."
        ) from exc
    return [_item(tuple(r)) for r in rows]


def unruled_text_matches(
    conn: sqlite3.Connection, source: str, phrase: str
) -> list[Item]:
    """Return the `indexed` rows of `source` with no rule whose text has `phrase`.

    `phrase` is one quoted FTS5 phrase (`darzi.evidence.words.phrase`); it is
    matched against the `text` column only. The rows come in ref order. This
    reads uncommitted rows of the same connection, so it works inside the
    transaction of `replace_source`.
    """
    rows = conn.execute(
        f"SELECT {', '.join(f'items.{c}' for c in COLUMNS)} FROM items_fts "
        "JOIN items ON items.rowid = items_fts.rowid "
        "WHERE items_fts MATCH ? AND items.source = ? "
        "AND items.status = 'indexed' AND items.rule = '' ORDER BY items.ref",
        (f"text : {phrase}", source),
    ).fetchall()
    return [_item(tuple(r)) for r in rows]


def update_row(conn: sqlite3.Connection, item: Item) -> None:
    """Set the status, rule and text of the row of `item`; commit nothing.

    The text is stored as `replace_source` stores it: only for `indexed`.
    """
    text = normalize(item.text) if item.status == "indexed" else ""
    conn.execute(
        "UPDATE items SET status = ?, rule = ?, text = ? WHERE source = ? AND ref = ?",
        (item.status, item.rule, text, item.source, item.ref),
    )


def delete_row(conn: sqlite3.Connection, source: str, ref: str) -> None:
    """Delete the row of `source` and `ref`; commit nothing."""
    conn.execute("DELETE FROM items WHERE source = ? AND ref = ?", (source, ref))


def _item(row: tuple[Any, ...]) -> Item:
    values = dict(zip(COLUMNS, row, strict=True))
    return Item(
        source=str(values["source"]),
        kind=cast(ItemKind, values["kind"]),
        ref=str(values["ref"]),
        date=str(values["date"]),
        title=str(values["title"]),
        people=str(values["people"]),
        folder=str(values["folder"]),
        path=str(values["path"]),
        thread=str(values["thread"]),
        attachments=str(values["attachments"]),
        sent_by_owner=bool(values["sent_by_owner"]),
        status=cast(ItemStatus, values["status"]),
        rule=str(values["rule"]),
        text=str(values["text"]),
        error=str(values["error"]),
    )


def search(
    conn: sqlite3.Connection,
    query: str,
    *,
    source: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[Item]:
    """Return the items that match the FTS5 `query`, in date order.

    `date_from` and `date_to` are the start of an ISO date, for example
    "2026-02": an item matches when its date starts with a value from
    `date_from` to `date_to`, both included. Raises InputError when `query`
    is not valid FTS5 search text.
    """
    where = ["items_fts MATCH ?"]
    args: list[Any] = [query]
    if source is not None:
        where.append("items.source = ?")
        args.append(source)
    if date_from is not None:
        where.append("items.date >= ?")
        args.append(date_from)
    if date_to is not None:
        where.append("substr(items.date, 1, ?) <= ?")
        args.extend([len(date_to), date_to])
    if status is not None:
        where.append("items.status = ?")
        args.append(status)
    columns = ", ".join(f"items.{c}" for c in COLUMNS)
    sql = (
        f"SELECT {columns} FROM items_fts "
        "JOIN items ON items.rowid = items_fts.rowid "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY items.date, items.source, items.ref LIMIT ?"
    )
    args.append(limit)
    try:
        rows = conn.execute(sql, args).fetchall()
    except sqlite3.OperationalError as exc:
        raise InputError(
            f"The search text {query!r} is not valid: {exc}. "
            'Put a phrase in double quotes, for example "install flow".'
        ) from exc
    return [_item(tuple(r)) for r in rows]
