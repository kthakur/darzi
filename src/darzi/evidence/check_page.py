r"""The record page check (docs/SPEC.md section 16, E-6).

A record page is a Markdown file. Each sentence of a checked section must show
where it comes from, with tags:

- `[e:<source>:<ref>]`: an item of the evidence index.
- `[p:<path>]`: an existing path, absolute or relative to the data root.
- `[oN]`: an owner statement, defined in the section `## Owner statements` of
  the same page as a line `- oN (YYYY-MM-DD): text`.
- `[inferred: <reason>]`: an optional reason; it is not evidence.

Inside a tag, `\[`, `\]` and `\\` stand for `[`, `]` and `\`, so that a
ref or a path can hold a bracket, for example `[e:files-test:a\[1\].txt]`.

The checked sections are each section after the first `##` heading, except
`## Owner statements`. A sentence is text up to `.`, `?` or `!`, then its
tags, then a space or the line end. A sentence never continues on the next
line: text at the end of a line with no `.`, `?` or `!` is a sentence too.
Headings, image lines and empty lines are not sentences. A list marker at the
start of a line is not part of the sentence.

The page is data: the check reads it and runs nothing from it.
"""

import datetime as dt
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from darzi.facts.repo import InputError
from darzi.facts.validate import Finding
from darzi.paths import exists

OWNER_SECTION = "Owner statements"

_SECTION = re.compile(r"^##(?!#)\s*(.*?)\s*$")
_HEADING = re.compile(r"^#{1,6}(\s|$)")
_IMAGE = re.compile(r"^!\[[^\]]*\]\([^)]*\)$")
_LIST_MARK = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
# Inside a tag, `\[`, `\]` and `\\` stand for `[`, `]` and `\`; a backslash
# before any other character is a backslash. A bare `[` or `]` ends the tag.
_TAG_TEXT = r"\[((?:\\.|[^\[\]\\\n])*)\]"
_TAG = re.compile(_TAG_TEXT)
_TRAILING_TAG = re.compile(r"\s*" + _TAG_TEXT)
_ESCAPE = re.compile(r"\\([\[\]\\])")
_OWNER_ID = re.compile(r"o\d+")
_OWNER_LINE = re.compile(r"^\s*[-*+]\s+(o\d+)\s+\((\d{4}-\d{2}-\d{2})\):\s*\S")


@dataclass(frozen=True)
class _Line:
    number: int
    text: str


def _is_tag(content: str) -> bool:
    """Return True when the bracket text `content` is one of the page tags."""
    return (
        content.startswith(("e:", "p:"))
        or _OWNER_ID.fullmatch(content) is not None
        or content == "inferred"
        or content.startswith("inferred:")
    )


def _unescape(text: str) -> str:
    r"""Return the tag text `text` with `\[`, `\]` and `\\` read."""
    return _ESCAPE.sub(r"\1", text)


def _read(page: Path) -> list[str]:
    try:
        return page.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise InputError(
            f"The page {page} cannot be read: {exc.strerror}. Check the path."
        ) from exc
    except UnicodeDecodeError as exc:
        raise InputError(
            f"The page {page} is not UTF-8 text. Save it as UTF-8."
        ) from exc


def _sections(lines: list[str]) -> Iterator[tuple[str | None, _Line]]:
    """Yield (section title, line) for each line after the first `##` heading.

    A `##` heading line itself is not yielded.
    """
    title: str | None = None
    for number, text in enumerate(lines, 1):
        found = _SECTION.match(text)
        if found is not None:
            title = found.group(1)
            continue
        if title is not None:
            yield title, _Line(number, text)


def _owner_ids(lines: list[str]) -> set[str]:
    """Return the ids that the `## Owner statements` sections define."""
    ids: set[str] = set()
    for title, line in _sections(lines):
        if title != OWNER_SECTION:
            continue
        found = _OWNER_LINE.match(line.text)
        if found is None:
            continue
        try:
            dt.date.fromisoformat(found.group(2))
        except ValueError:
            continue
        ids.add(found.group(1))
    return ids


def _sentence_end(text: str, after: int) -> int | None:
    """Return the end of a sentence whose `.`, `?` or `!` ends at `after`.

    The sentence takes the page tags that follow. It ends only when a space
    or the line end comes next; else return None.
    """
    end = after
    while True:
        found = _TRAILING_TAG.match(text, end)
        if found is None or not _is_tag(found.group(1)):
            break
        end = found.end()
    if end == len(text) or text[end].isspace():
        return end
    return None


def _sentences(text: str) -> Iterator[str]:
    """Yield the sentences of the line `text`, each with its tags."""
    start = 0
    i = 0
    while i < len(text):
        if text[i] == "[":
            found = _TAG.match(text, i)
            if found is not None:
                i = found.end()
                continue
        if text[i] in ".?!":
            end = _sentence_end(text, i + 1)
            if end is not None:
                yield text[start:end]
                start = i = end
                continue
        i += 1
    if text[start:].strip():
        yield text[start:]


def _plain(sentence: str) -> str:
    """Return `sentence` without its page tags, on one line."""
    kept = _TAG.sub(lambda m: "" if _is_tag(m.group(1)) else m.group(0), sentence)
    return " ".join(kept.split())


def _in_index(conn: sqlite3.Connection, source: str, ref: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM items WHERE source = ? AND ref = ? LIMIT 1", (source, ref)
        ).fetchone()
    except sqlite3.Error as exc:
        raise InputError(
            f"The evidence index cannot be read: {exc}. "
            "Run facts evidence index SOURCE_ID first."
        ) from exc
    return row is not None


def _path_exists(root: Path, text: str) -> bool:
    if not text.strip():
        return False
    path = Path(text)
    try:
        return exists(path if path.is_absolute() else root / path)
    except OSError:
        return False


def _check_sentence(
    sentence: str,
    where: str,
    conn: sqlite3.Connection,
    root: Path,
    owners: set[str],
) -> list[Finding]:
    plain = _plain(sentence)
    raw = sentence.strip()
    tags = [m.group(1) for m in _TAG.finditer(sentence) if _is_tag(m.group(1))]
    findings: list[Finding] = []

    def add(rule: str, message: str) -> None:
        findings.append(Finding(rule, "error", where, message, raw))

    sourced = [t for t in tags if not t.startswith("inferred")]
    if not sourced and re.search(r"\w", plain):
        add("EV-1", f"sentence has no evidence tag: '{plain}'. Add an e, p or o tag.")
    for tag in tags:
        if tag.startswith("inferred"):
            if not tag.removeprefix("inferred").removeprefix(":").strip():
                add(
                    "EV-2",
                    f"inferred tag has no reason: '{plain}'. "
                    "Write the reason after inferred:.",
                )
        elif tag.startswith("e:"):
            source, _, ref = tag[2:].partition(":")
            source, ref = _unescape(source), _unescape(ref)
            if not source or not ref or not _in_index(conn, source, ref):
                add(
                    "EV-3",
                    f"evidence tag is not in the index: [{tag}]. "
                    "Run facts evidence index, or fix the tag.",
                )
        elif tag.startswith("p:"):
            if not _path_exists(root, _unescape(tag[2:])):
                add("EV-4", f"path does not exist: [{tag}]. Fix the path.")
        elif tag not in owners:
            add(
                "EV-5",
                f"owner statement is not defined: [{tag}]. "
                f"Add it under ## {OWNER_SECTION}.",
            )
    return findings


def check_page(page: Path, conn: sqlite3.Connection, root: Path) -> list[Finding]:
    """Return the findings of the record page `page`, in page order.

    `conn` is the evidence index; `root` is the data root for `[p:]` paths.
    A finding is a sentence with no `e`, `p` or `o` tag, an `[inferred:]`
    with an empty reason, an `e` tag that is not in the index, a `p` path that
    does not exist, or an `oN` that the page does not define. The location of
    a finding is `<page>:<line>`. Raises InputError when the page cannot be
    read or the index cannot be read.
    """
    lines = _read(page)
    owners = _owner_ids(lines)
    findings: list[Finding] = []
    for title, line in _sections(lines):
        if title == OWNER_SECTION:
            continue
        text = line.text.strip()
        if not text or _HEADING.match(text) or _IMAGE.match(text):
            continue
        text = _LIST_MARK.sub("", text)
        where = f"{page}:{line.number}"
        for sentence in _sentences(text):
            findings += _check_sentence(sentence, where, conn, root, owners)
    return findings
