"""The git reader (docs/SPEC.md section 16, E-4).

The reader reads each repo in the source folder whose name matches an
`include` glob, with `git log --all`. It never changes a repo: `git log` only
reads.
"""

import fnmatch
import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from darzi.evidence import Item, ReadResult
from darzi.evidence.config import HoldRule, SourceConfig
from darzi.evidence.rules import Decision, apply, match_rule
from darzi.paths import exists, is_dir
from darzi.runs.commit import GIT, git_env

GIT_TIMEOUT = 300

# One record per commit: RS, then the fields with NUL between them, then a
# NUL. `--name-only` puts the changed file names after the last NUL.
_RS = "\x1e"
_FS = "\x00"
_FORMAT = "--format=%x1e%H%x00%an%x00%ae%x00%ad%x00%B%x00"


@dataclass(frozen=True)
class _Commit:
    """One commit as `git log` gives it."""

    hash: str
    author: str
    email: str
    date: str
    message: str
    files: tuple[str, ...]


class _GitFailed(Exception):
    """`git log` did not run, or exited with a code other than 0."""


def _repos(root: Path) -> list[str]:
    """Return the names of the folders in `root`, sorted. Links are not read."""
    names: list[str] = []
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                names.append(entry.name)
    return sorted(names)


def _included(name: str, include: Sequence[str]) -> bool:
    """Return True when `name` matches one of the globs in `include`."""
    return any(fnmatch.fnmatchcase(name, glob) for glob in include)


def _log(repo: Path) -> str:
    """Return the output of `git log` in `repo`, or raise _GitFailed."""
    args = [
        GIT,
        "-C",
        str(repo),
        "-c",
        "core.quotePath=false",
        "log",
        "--all",
        "--no-color",
        "--no-show-signature",
        "--date=iso-strict",
        _FORMAT,
        "--name-only",
    ]
    try:
        done = subprocess.run(
            args,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            env=git_env(),
            timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _GitFailed(f"{GIT} cannot run: {exc}") from exc
    if done.returncode != 0:
        lines = done.stderr.strip().splitlines()
        why = lines[-1] if lines else f"exit code {done.returncode}"
        raise _GitFailed(f"git log failed: {why}")
    return done.stdout


def _commits(out: str) -> list[_Commit]:
    """Return the commits in the output `out` of `_log`, in git's order."""
    commits: list[_Commit] = []
    for record in out.split(_RS)[1:]:
        fields = record.split(_FS)
        if len(fields) < 6:
            continue
        files = tuple(f for f in fields[5].splitlines() if f.strip())
        commits.append(
            _Commit(
                hash=fields[0],
                author=fields[1],
                email=fields[2],
                date=fields[3],
                message=fields[4].strip(),
                files=files,
            )
        )
    return commits


def _date(text: str) -> str:
    """Return the ISO 8601 date `text` in UTC, or "" when it is not a date."""
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _blank(src: SourceConfig, name: str) -> Item:
    """Return an item of the repo `name` with no data from the repo.

    The reader uses it for a repo that a `never_open` rule keeps closed: the
    ref is the repo name, which has no `@` and so is not the ref of a commit.
    """
    return Item(
        source=src.id,
        kind="commit",
        ref=name,
        date="",
        title="",
        people="",
        folder=name,
        path=name,
        thread=name,
        attachments="",
        sent_by_owner=False,
        status="indexed",
        rule="",
        text="",
        error="",
    )


def _item(
    src: SourceConfig,
    name: str,
    c: _Commit,
    owners: frozenset[str],
    text_limit: int,
) -> tuple[Item, dict[str, str]]:
    """Return the item of `c` (status `indexed`) and the fields for the rules.

    The item has the text; `apply` decides if the text stays.
    """
    ref = f"{name}@{c.hash}"
    title = c.message.splitlines()[0].strip() if c.message else ""
    author = f"{c.author} <{c.email}>" if c.email else c.author
    text = "\n".join([c.message, *c.files]) if c.files else c.message
    item = Item(
        source=src.id,
        kind="commit",
        ref=ref,
        date=_date(c.date),
        title=title,
        people=author,
        folder=name,
        path=name,
        thread=ref,
        attachments="",
        sent_by_owner=c.email.lower() in owners,
        status="indexed",
        rule="",
        text=text[:text_limit],
        error="",
    )
    fields = {
        "subject": title,
        "body": c.message,
        "folder": name,
        "name": "\n".join(c.files),
        "from": author,
    }
    return item, fields


def read_git(
    src: SourceConfig,
    rules: Sequence[HoldRule],
    decisions: Sequence[Decision],
    text_limit: int,
) -> ReadResult:
    """Read the git source `src` and return its items and errors.

    Each folder in `src.path` whose name matches a glob in `src.include` is
    read with `git log --all`. A folder with no `.git`, or a `git log` that
    fails, is one error entry. The text of an item goes into the item only
    through the owner's decisions (`apply`).
    """
    result = ReadResult()
    where = str(src.path)
    if src.kind != "git":
        result.errors.append(
            (where, f"The source {src.id} is of kind {src.kind}, not git.")
        )
        return result
    if not is_dir(src.path):
        result.errors.append(
            (where, f"The git folder {where} does not exist. Fix the source path.")
        )
        return result
    try:
        names = _repos(src.path)
    except OSError as exc:
        result.errors.append(
            (where, f"The git folder {where} cannot be read: {exc.strerror}.")
        )
        return result
    owners = frozenset(a.lower() for a in src.owner_addresses)
    closed = [r for r in rules if r.never_open]
    for name in names:
        if not _included(name, src.include):
            continue
        rule = match_rule(closed, {"folder": name, "name": name})
        if rule is not None:
            kept = apply(_blank(src, name), rule, decisions)
            if kept is not None:
                result.items.append(kept)
            continue
        repo = src.path / name
        if not exists(repo / ".git"):
            result.errors.append(
                (name, f"The folder {name} has no .git. It is not a git repo.")
            )
            continue
        try:
            out = _log(repo)
        except _GitFailed as exc:
            result.errors.append((name, f"The repo {name}: {exc}."))
            continue
        for c in _commits(out):
            item, fields = _item(src, name, c, owners, text_limit)
            kept = apply(item, match_rule(rules, fields), decisions)
            if kept is not None:
                result.items.append(kept)
    return result
