"""The `facts evidence` commands (docs/SPEC.md sections 6 and 16, E-6).

Run from the data root, or pass `--repo`. Exit codes: 0 = no errors, 1 =
errors found, 2 = invalid input.

The commands print item text and metadata from the owner's archives to the
terminal only, each line through `safe`, so that no control character of an
archive reaches the terminal. Only `index` writes the index; `held`, `search`
and `check` open it read only. `decide` writes only `evidence-decisions.yaml`.
"""

import argparse
import json
import re
import sqlite3
import sys
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path
from typing import cast

from darzi.evidence import Item, ReadResult
from darzi.evidence.check_page import check_page
from darzi.evidence.config import (
    EvidenceConfig,
    HoldRule,
    SourceConfig,
    SourceKind,
    load_evidence_config,
)
from darzi.evidence.read_files import read_files
from darzi.evidence.read_git import read_git
from darzi.evidence.read_mail import read_mail
from darzi.evidence.rules import (
    ACTIONS,
    ALL_REFS,
    BUILT_IN_RULES,
    Action,
    Decision,
    add_decision,
    apply,
    load_decisions,
    match_rule,
    safety_net,
)
from darzi.evidence.store import open_index, replace_source, rows_of_folders, search
from darzi.facts.repo import InputError, find_repo
from darzi.facts.report import JSON_SCHEMA_VERSION
from darzi.paths import is_file
from darzi.runs.approve import safe

Reader = Callable[
    [SourceConfig, Sequence[HoldRule], Sequence[Decision], int], ReadResult
]

READERS: dict[SourceKind, Reader] = {
    "mail": read_mail,
    "git": read_git,
    "files": read_files,
}
STATUSES = ("indexed", "held", "metadata")
EXAMPLES = 5
SNIPPET = 200

_MONTH = re.compile(r"\d{4}-(0[1-9]|1[0-2])")


def _or_list(values: Sequence[str]) -> str:
    """Return "a, b or c" for `values`."""
    if len(values) < 2:
        return "".join(values)
    return f"{', '.join(values[:-1])} or {values[-1]}"


ACTION_TEXT = _or_list(ACTIONS)


def add_commands(evidence: argparse.ArgumentParser) -> None:
    """Add the five sub-commands of `facts evidence` to the parser `evidence`."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--repo", type=Path, help="data root (default: the nearest with master.yaml)"
    )
    sub = evidence.add_subparsers(
        dest="evidence_command", metavar="SUBCOMMAND", required=True
    )
    index_cmd = sub.add_parser(
        "index",
        parents=[common],
        help="read one source and replace its rows in the index",
    )
    index_cmd.add_argument("source", help="the id of an [[evidence.source]]")
    held_cmd = sub.add_parser(
        "held", parents=[common], help="list the held items, by source and rule"
    )
    held_cmd.add_argument("--source", help="only this source")
    decide_cmd = sub.add_parser(
        "decide",
        parents=[common],
        help="record the owner's decision for held items",
    )
    decide_cmd.add_argument("source", help="the id of an [[evidence.source]]")
    decide_cmd.add_argument("rule", help="the rule of an [[evidence.hold]]")
    decide_cmd.add_argument("action", help=f"one of: {ACTION_TEXT}")
    decide_cmd.add_argument(
        "--ref", default=ALL_REFS, help="one item (default: each item, *)"
    )
    search_cmd = sub.add_parser(
        "search", parents=[common], help="search the index (read only)"
    )
    search_cmd.add_argument("query", help='FTS5 search text, for example "install"')
    search_cmd.add_argument("--source", help="only this source")
    search_cmd.add_argument("--from", dest="date_from", help="first month, YYYY-MM")
    search_cmd.add_argument("--to", dest="date_to", help="last month, YYYY-MM")
    search_cmd.add_argument("--status", help=f"one of: {_or_list(STATUSES)}")
    search_cmd.add_argument("--limit", type=int, default=50, help="most items")
    search_cmd.add_argument("--json", action="store_true", help="print JSON")
    check_cmd = sub.add_parser(
        "check",
        parents=[common],
        help="check the tags of a record page against the index",
    )
    check_cmd.add_argument("page", type=Path, help="a record page, PAGE.md")


def run(args: argparse.Namespace) -> int:
    """Run the `facts evidence` sub-command in `args`; return the exit code."""
    command = cast(str, args.evidence_command)
    try:
        if command == "index":
            return _index(args.repo, args.source)
        if command == "held":
            return _held(args.repo, args.source)
        if command == "decide":
            return _decide(args.repo, args.source, args.rule, args.action, args.ref)
        if command == "search":
            return _search(args)
        return _check(args.repo, args.page)
    except InputError as exc:
        print(safe(f"facts evidence {command}: {exc}"), file=sys.stderr)
        return 2


def _setup(repo_arg: Path | None) -> tuple[Path, EvidenceConfig]:
    root = find_repo(repo_arg)
    return root, load_evidence_config(root)


def _source(config: EvidenceConfig, source_id: str) -> SourceConfig:
    for src in config.sources:
        if src.id == source_id:
            return src
    known = ", ".join(s.id for s in config.sources) or "none"
    raise InputError(
        f"The source {source_id} is not in [evidence] of facts.toml. "
        f"Use one of these ids: {known}."
    )


def _without_drops(decisions: Sequence[Decision]) -> list[Decision]:
    """Return `decisions` with each `drop` as `metadata`.

    The reader then keeps each item that the owner dropped, so that `_split`
    can count it. The ref and `*` order of the decisions stays the same.
    """
    return [
        Decision(d.source, d.rule, d.ref, "metadata") if d.action == "drop" else d
        for d in decisions
    ]


def _action(item: Item, decisions: Sequence[Decision]) -> Action | None:
    """Return the owner's action for `item`: a decision for its ref wins over *."""
    star: Action | None = None
    for d in decisions:
        if d.source != item.source or d.rule != item.rule:
            continue
        if d.ref == item.ref:
            return d.action
        if d.ref == ALL_REFS:
            star = d.action
    return star


def _split(items: list[Item], decisions: Sequence[Decision]) -> tuple[list[Item], int]:
    """Return the items to keep and the count of items the owner dropped."""
    kept: list[Item] = []
    dropped = 0
    for item in items:
        if item.status == "metadata" and _action(item, decisions) == "drop":
            dropped += 1
        else:
            kept.append(item)
    return kept, dropped


def _fields(item: Item) -> dict[str, str]:
    """Return the fields of the stored row `item` for the hold rules.

    A row keeps no copy of all the fields that the reader matched, so this
    uses the nearest stored ones; where it can, it takes more text, not less.
    """
    fields = {"folder": item.folder, "body": item.text, "from": item.people}
    if item.kind == "file":
        return {**fields, "name": item.title}
    if item.kind == "commit":
        return {**fields, "subject": item.title, "name": item.text}
    return {**fields, "subject": item.title, "name": item.attachments}


def _recheck(
    rows: Sequence[Item], holds: Sequence[HoldRule], decisions: Sequence[Decision]
) -> tuple[list[Item], int]:
    """Return the old `rows` as the current rules and decisions keep them.

    A row that a rule now matches, or whose earlier rule still exists, goes
    through `apply` again: with no decision it becomes `held` with no text,
    and a `drop` removes it. The second value counts the removed rows.
    """
    by_name = {h.rule: h for h in (*holds, *BUILT_IN_RULES)}
    kept: list[Item] = []
    dropped = 0
    for row in rows:
        rule = match_rule(holds, _fields(row)) or by_name.get(row.rule)
        item = apply(row, rule, decisions)
        if item is None:
            dropped += 1
        else:
            kept.append(item)
    return kept, dropped


def _before_cut(rows: Sequence[Item], before: date | None) -> list[Item]:
    """Return the old `rows` that the `before` cut keeps.

    With no `before`, each row stays. With `before`, a row stays only when
    its UTC date is before that day; a row with no date that parses goes.
    """
    if before is None:
        return list(rows)
    kept: list[Item] = []
    for row in rows:
        try:
            day = date.fromisoformat(row.date[:10])
        except ValueError:
            continue
        if day < before:
            kept.append(row)
    return kept


def _after_net(
    items: Sequence[Item], net: dict[str, Item | None]
) -> tuple[list[Item], int]:
    """Return `items` as the safety net left them, and the count it dropped."""
    out: list[Item] = []
    dropped = 0
    for item in items:
        if item.ref in net:
            changed = net[item.ref]
            if changed is None:
                dropped += 1
                continue
            item = changed
        out.append(item)
    return out, dropped


def _index(repo_arg: Path | None, source_id: str) -> int:
    """Read one source and replace its rows.

    The counts: `indexed`, `held` and `metadata` count the rows by status;
    `dropped` counts the items that a `drop` decision removed; `errors`
    counts the error entries of the reader. Each problem is one error entry,
    so it counts once in `errors`. An item that has `error` set (a file that
    the file reader could not read) is also a row, so it counts once by its
    status as well.

    The rows change only where the reader ran. A source that failed as a
    whole keeps all its old rows; a folder that the reader skipped (a git
    repo that it refused or could not read) keeps its old rows. For a mail
    source with `before`, the cut applies to these old rows too, and the
    line adds the counts `skipped by date` and `undated` of the reader.

    In the same transaction, the safety net (`safety_net`) checks the
    `indexed` rows again with the index itself; the counts include what it
    held or dropped.
    """
    root, config = _setup(repo_arg)
    src = _source(config, source_id)
    decisions = load_decisions(root)
    reader = READERS[src.kind]
    result = reader(src, config.holds, _without_drops(decisions), config.text_limit)
    errors = len(result.errors)
    for where, reason in result.errors:
        print(safe(f"error {where}: {reason}"), file=sys.stderr)
    kept, dropped = _split(result.items, decisions)
    net: dict[str, Item | None] = {}

    def check(c: sqlite3.Connection) -> None:
        net.update(safety_net(c, src.id, config.holds, decisions))

    conn = open_index(config.index)
    try:
        folders = None if result.failed else result.skipped
        stored = rows_of_folders(conn, src.id, folders)
        rows = _before_cut(stored, src.before)
        old, old_dropped = _recheck(rows, config.holds, decisions)
        replace_source(conn, src.id, [*kept, *old], check=check)
    finally:
        conn.close()
    kept, net_dropped = _after_net(kept, net)
    dropped += net_dropped
    old_dropped += _after_net(old, net)[1]
    if result.failed:
        cut_old = (
            "" if src.before is None else f"cut by date {len(stored) - len(rows)}, "
        )
        print(
            f"{src.id}: not indexed. The old rows stay, checked again against "
            f"the hold rules and decisions: {cut_old}dropped {old_dropped}. "
            f"errors {errors}."
        )
        return 1
    dropped += old_dropped
    counts = {s: sum(1 for i in kept if i.status == s) for s in STATUSES}
    cut = (
        ""
        if src.before is None
        else f"skipped by date {result.skipped_by_date}, undated {result.undated}, "
    )
    print(
        f"{src.id}: indexed {counts['indexed']}, held {counts['held']}, "
        f"metadata {counts['metadata']}, dropped {dropped}, {cut}errors {errors}."
    )
    if result.skipped:
        names = ", ".join(result.skipped)
        print(safe(f"The old rows of these folders stay: {names}."))
    if counts["held"]:
        print("Run facts evidence held to see the held items.")
    return 1 if errors else 0


def _read_only(path: Path) -> sqlite3.Connection:
    """Open the index file `path` read only; never make it."""
    target = path.expanduser().absolute()
    try:
        present = is_file(target)
    except OSError as exc:
        raise InputError(
            f"The evidence index {target} cannot be read: {exc.strerror}. "
            "Check the permissions of its folder."
        ) from exc
    if not present:
        raise InputError(
            f"The evidence index {target} does not exist. "
            "Run facts evidence index SOURCE_ID first."
        )
    try:
        return sqlite3.connect(f"{target.as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise InputError(
            f"The evidence index {target} cannot be opened: {exc}. "
            "Check the path and its permissions."
        ) from exc


def _held(repo_arg: Path | None, source_id: str | None) -> int:
    _, config = _setup(repo_arg)
    conn = _read_only(config.index)
    try:
        where = "status = 'held'" + (" AND source = ?" if source_id else "")
        args = [source_id] if source_id else []
        groups = conn.execute(
            "SELECT source, rule, COUNT(*), MIN(NULLIF(date, '')), "
            f"MAX(NULLIF(date, '')) FROM items WHERE {where} "
            "GROUP BY source, rule ORDER BY source, rule",
            args,
        ).fetchall()
        lines: list[str] = []
        last = None
        for source, rule, count, first, final in groups:
            if source != last:
                lines.append(str(source))
                last = source
            span = f"{str(first)[:10]} to {str(final)[:10]}" if first else "no date"
            lines.append(f"  {rule}  {count}  {span}")
            examples = conn.execute(
                "SELECT title, ref FROM items WHERE status = 'held' AND source = ? "
                "AND rule = ? ORDER BY date, ref LIMIT ?",
                (source, rule, EXAMPLES),
            ).fetchall()
            lines += [
                f"    - {_one_line(str(t)) or '(no title)'}  ref: {r}"
                for t, r in examples
            ]
    except sqlite3.Error as exc:
        raise InputError(
            f"The evidence index cannot be read: {exc}. "
            "Run facts evidence index SOURCE_ID again."
        ) from exc
    finally:
        conn.close()
    if not lines:
        print("No held items.")
        return 0
    for line in lines:
        print(safe(line))
    print(
        "Decide with: facts evidence decide SOURCE_ID RULE "
        f"{'|'.join(ACTIONS)} [--ref REF]"
    )
    return 0


def _decide(
    repo_arg: Path | None, source_id: str, rule: str, action: str, ref: str
) -> int:
    root, config = _setup(repo_arg)
    _source(config, source_id)
    rules = [h.rule for h in config.holds] + [r.rule for r in BUILT_IN_RULES]
    if rule not in rules:
        raise InputError(
            f"The rule {rule} is not an [[evidence.hold]] rule in facts.toml. "
            f"Use one of these rules: {', '.join(rules) or 'none'}."
        )
    if action not in ACTIONS:
        raise InputError(f"The action {action!r} is not known. Write {ACTION_TEXT}.")
    try:
        add_decision(root, Decision(source_id, rule, ref, action))
    except OSError as exc:
        raise InputError(
            f"The decisions file cannot be written: {exc.strerror}. "
            "Check the permissions of the data root."
        ) from exc
    print(
        safe(
            f"Recorded: source {source_id}, rule {rule}, ref {ref}: {action}. "
            f"Run facts evidence index {source_id} to apply it."
        )
    )
    return 0


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _search(args: argparse.Namespace) -> int:
    date_from = cast(str | None, args.date_from)
    date_to = cast(str | None, args.date_to)
    status = cast(str | None, args.status)
    limit = cast(int, args.limit)
    for name, value in (("--from", date_from), ("--to", date_to)):
        if value is not None and not _MONTH.fullmatch(value):
            raise InputError(
                f"{name} {value!r} is not a month. Write YYYY-MM, for example 2026-01."
            )
    if status is not None and status not in STATUSES:
        raise InputError(
            f"--status {status!r} is not known. Write {_or_list(STATUSES)}."
        )
    if limit < 1:
        raise InputError("--limit must be 1 or more. Fix the --limit.")
    _, config = _setup(args.repo)
    conn = _read_only(config.index)
    try:
        items = search(
            conn,
            cast(str, args.query),
            source=cast(str | None, args.source),
            date_from=date_from,
            date_to=date_to,
            status=status,
            limit=limit,
        )
    finally:
        conn.close()
    if args.json:
        rows = [
            {
                "date": i.date,
                "source": i.source,
                "kind": i.kind,
                "status": i.status,
                "title": i.title,
                "people": i.people,
                "ref": i.ref,
                "text": _one_line(i.text)[:SNIPPET],
            }
            for i in items
        ]
        data = {
            "schema_version": JSON_SCHEMA_VERSION,
            "command": "evidence search",
            "items": rows,
        }
        print(json.dumps(data, indent=2))
        return 0
    if not items:
        print("No items found.")
        return 0
    for i in items:
        mark = "" if i.status == "indexed" else f"  ({i.status})"
        print(safe(f"{i.date}  {i.source}  {_one_line(i.title)}{mark}"))
        print(safe(f"    people: {_one_line(i.people)}"))
        print(safe(f"    ref: {i.ref}"))
        if i.text:
            print(safe(f"    {_one_line(i.text)[:SNIPPET]}"))
    return 0


def _check(repo_arg: Path | None, page: Path) -> int:
    root, config = _setup(repo_arg)
    conn = _read_only(config.index)
    try:
        findings = check_page(page, conn, root)
    finally:
        conn.close()
    for f in findings:
        print(safe(f"{f.severity} {f.rule} {f.location}: {f.message}"))
    print(safe(f"{page}: {len(findings)} errors."))
    return 1 if findings else 0
