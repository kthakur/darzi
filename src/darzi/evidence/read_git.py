"""The git reader (docs/SPEC.md section 16, E-4).

The reader reads each repo in the source folder whose name matches an
`include` glob, with `git log --all`. It never changes a repo: `git log` only
reads.
"""

import fnmatch
import os
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from darzi.evidence import Item, ReadResult, source_failed
from darzi.evidence.config import HoldRule, SourceConfig
from darzi.evidence.rules import Decision, apply, match_rule
from darzi.paths import exists, is_dir

GIT = "/usr/bin/git"
GIT_TIMEOUT = 300
MIN_GIT = (2, 44)

# The repos are not ours: their config and state must not make git run a
# command or reach the network. Git gets only this environment: no variable
# of the caller. The `-c` settings win over the repo config. GIT_NO_LAZY_FETCH
# works from git 2.44, so the reader refuses an older git.
_PROTOCOLS = ("ext", "file", "ssh", "http", "https", "git")
_SAFE_ENV = {
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_ASKPASS": "/bin/false",
    "SSH_ASKPASS": "/bin/false",
}
_SAFE_CONFIG = (
    "core.quotePath=false",
    "protocol.allow=never",
    *(f"protocol.{p}.allow=never" for p in _PROTOCOLS),
    "core.fsmonitor=false",
    "core.hooksPath=/dev/null",
    "core.sshCommand=false",
    "core.askPass=",
)
# A repo config with one of these keys is refused: a partial clone or a
# promisor remote can make git fetch, and an include can set either one.
_REFUSED_KEYS = (
    r"^(extensions\.partialclone|remote\..*\.(promisor|partialclonefilter)"
    r"|include\..*|includeif\..*)$"
)
_GITDIR = "gitdir: "
_SMALL_FILE_LIMIT = 65536
_ALTERNATES_DEPTH = 5
_VERSION = re.compile(r"git version (\d+)\.(\d+)")
_FIX_REPO = "Fix the repo, or take it out of include."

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


class _Refused(Exception):
    """The reader refuses a repo before git reads it."""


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


def _git_env() -> dict[str, str]:
    """Return the environment for git: only the safe set.

    No variable of the caller goes to git, so no `GIT_*` variable does. The
    reader does not read the environment (the tests of hard rule 6 count each
    read in `src/`).
    """
    return dict(_SAFE_ENV)


def _git(args: list[str], cwd: str | None = None) -> "subprocess.CompletedProcess[str]":
    """Run GIT with `args` and the safe environment, or raise _GitFailed."""
    try:
        return subprocess.run(
            [GIT, *args],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            env=_git_env(),
            cwd=cwd,
            timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _GitFailed(f"{GIT} cannot run: {exc}") from exc


def _version_problem() -> str | None:
    """Return why the git at GIT is not usable, or None for 2.44 or later."""
    try:
        done = _git(["--version"], cwd="/")
    except _GitFailed as exc:
        return f"{exc}. Install git {MIN_GIT[0]}.{MIN_GIT[1]} or later."
    found = _VERSION.match(done.stdout.strip())
    need = f"{MIN_GIT[0]}.{MIN_GIT[1]}"
    if done.returncode != 0 or found is None:
        return (
            f"The version of {GIT} cannot be read. The reader needs git {need} "
            "or later. Install a newer git."
        )
    have = (int(found.group(1)), int(found.group(2)))
    if have < MIN_GIT:
        return (
            f"{GIT} is version {have[0]}.{have[1]}. The reader needs git {need} "
            f"or later. Install a newer git."
        )
    return None


def _control(text: str) -> bool:
    """Return True when `text` has a control character (a newline too)."""
    return any(ord(c) < 32 or ord(c) == 127 for c in text)


def _inside(root: Path, path: Path, what: str) -> Path:
    """Return `path` with its links resolved, or raise _Refused.

    The reader refuses a path outside the source folder `root` (resolved).
    """
    real = path.resolve()
    if not real.is_relative_to(root):
        raise _Refused(f"{what} is outside the source folder. The reader refuses it")
    return real


def _small_text(root: Path, path: Path, what: str) -> str:
    """Return the text of the small file `path`, which must be inside `root`."""
    _inside(root, path, what)
    try:
        with path.open("rb") as f:
            data = f.read(_SMALL_FILE_LIMIT + 1)
    except OSError as exc:
        raise _Refused(f"{what} cannot be read: {exc.strerror}") from exc
    if len(data) > _SMALL_FILE_LIMIT:
        raise _Refused(f"{what} is too large. The reader refuses it")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _Refused(f"{what} is not UTF-8 text. The reader refuses it") from exc


def _exact_path(text: str, what: str) -> str:
    """Return the path `text` exactly, or raise _Refused.

    The text loses only its trailing newlines and carriage returns. What is
    left must not be empty, must not start or end with white space, and must
    have no control character (a newline or a carriage return too) and no
    white space that is not ASCII.
    """
    path = text.rstrip("\r\n")
    if not path:
        raise _Refused(f"{what} is empty. The reader refuses it")
    if _control(path):
        raise _Refused(f"{what} has a second line or a control character")
    if path != path.strip():
        raise _Refused(f"{what} has white space at the start or the end")
    if any(c.isspace() and not c.isascii() for c in path):
        raise _Refused(f"{what} has white space that is not ASCII")
    return path


def _gitdir_of_file(root: Path, repo: Path, dot: Path) -> Path:
    """Return the git dir that the `.git` file `dot` names.

    The whole file must be `gitdir: <path>`, with the path as `_exact_path`
    requires it.
    """
    text = _small_text(root, dot, "The .git file")
    if not text.startswith(_GITDIR):
        raise _Refused("The .git file does not start with 'gitdir: '")
    rest = _exact_path(text[len(_GITDIR) :], "The gitdir in the .git file")
    return _inside(root, repo / rest, "The gitdir of the .git file")


def _check_links(root: Path, top: Path) -> None:
    """Refuse the first link (to a file or a folder) under the folder `top`."""
    failed: list[OSError] = []
    for here, dirs, files in os.walk(top, followlinks=False, onerror=failed.append):
        dirs.sort()
        for name in sorted([*dirs, *files]):
            path = Path(here) / name
            if path.is_symlink():
                where = path.relative_to(top).as_posix()
                raise _Refused(
                    f"The git dir has a link: {where}. The reader refuses it"
                )
    if failed:
        raise _Refused(f"A folder of the git dir cannot be read: {failed[0].strerror}")


def _check_alternates(root: Path, objects: Path) -> None:
    """Refuse alternates, also of alternates, that are outside `root`.

    Each line is used exactly: no line is stripped. One empty line at the end
    of the file is allowed. An alternate folder may have no link in it.
    """
    what = "An alternates file"
    todo = [(objects, 0)]
    seen: set[Path] = set()
    while todo:
        here, depth = todo.pop()
        if here in seen:
            continue
        seen.add(here)
        alternates = here / "info" / "alternates"
        if not (exists(alternates) or alternates.is_symlink()):
            continue
        if depth >= _ALTERNATES_DEPTH:
            raise _Refused("The alternates chain is too deep. The reader refuses it")
        lines = _small_text(root, alternates, what).split("\n")
        if lines[-1] == "":
            lines.pop()
        for line in lines:
            if not line:
                raise _Refused(f"{what} has an empty line. The reader refuses it")
            if _control(line):
                raise _Refused(f"{what} has a line with a control character")
            if line != line.strip():
                raise _Refused(f"{what} has white space at the start or the end")
            if line.startswith('"'):
                raise _Refused(f"{what} has a line that starts with a quote")
            if line.startswith("#"):
                continue
            alternate = _inside(root, here / line, "An alternate")
            if is_dir(alternate):
                _check_links(root, alternate)
            todo.append((alternate, depth + 1))


def _check_config(root: Path, config: Path) -> None:
    """Refuse a repo config that makes a partial clone or has an include."""
    if not (exists(config) or config.is_symlink()):
        return
    _inside(root, config, f"The file {config.name}")
    args = ["config", "--file", str(config), "--get-regexp", _REFUSED_KEYS]
    try:
        done = _git(args, cwd="/")
    except _GitFailed as exc:
        raise _Refused(str(exc)) from exc
    if done.returncode == 1:
        return
    if done.returncode != 0:
        raise _Refused(f"The file {config.name} cannot be read by git")
    key = done.stdout.split(maxsplit=1)[0] if done.stdout.strip() else ""
    if key.startswith("include"):
        raise _Refused(f"The file {config.name} has an include. The reader refuses it")
    raise _Refused(
        f"The file {config.name} makes a partial clone or a promisor remote, so "
        "git could fetch. The reader refuses it"
    )


def _git_dir(root: Path, repo: Path) -> Path:
    """Return the checked git dir of `repo`, or raise _Refused.

    `root` is the source folder with its links resolved. The reader refuses a
    `.git` that is missing or a link; a git dir, common dir, alternate or
    config outside `root`; any link in the git dir, the common dir or an
    alternate; and a config that makes a partial clone, has a promisor remote
    or has an include.
    """
    dot = repo / ".git"
    if dot.is_symlink():
        raise _Refused("The .git is a link. The reader refuses it")
    if not exists(dot):
        raise _Refused("There is no .git. It is not a git repo")
    if is_dir(dot):
        gitdir = _inside(root, dot, "The .git")
    else:
        gitdir = _gitdir_of_file(root, repo, dot)
    if not is_dir(gitdir):
        raise _Refused("The gitdir of the .git file is not a folder")
    _check_links(root, gitdir)
    dirs = [gitdir]
    commondir = gitdir / "commondir"
    if exists(commondir):
        what = "The commondir file"
        text = _exact_path(_small_text(root, commondir, what), what)
        common = _inside(root, gitdir / text, "The commondir")
        if not is_dir(common):
            raise _Refused("The commondir is not a folder")
        _check_links(root, common)
        dirs.append(common)
    for d in dirs:
        _check_alternates(root, d / "objects")
        for name in ("config", "config.worktree"):
            _check_config(root, d / name)
    return gitdir


def _log(gitdir: Path, repo: Path) -> str:
    """Return the output of `git log` for `gitdir`, or raise _GitFailed."""
    safe = [arg for pair in _SAFE_CONFIG for arg in ("-c", pair)]
    args = [
        f"--git-dir={gitdir}",
        f"--work-tree={repo}",
        *safe,
        "log",
        "--all",
        "--no-color",
        "--no-show-signature",
        "--date=iso-strict",
        _FORMAT,
        "--name-only",
    ]
    done = _git(args, cwd="/")
    if done.returncode != 0:
        lines = done.stderr.strip().splitlines()
        why = lines[-1] if lines else f"exit code {done.returncode}"
        raise _GitFailed(f"git log failed: {why}")
    return done.stdout


def _records(out: str) -> tuple[list[str], bool]:
    """Return the commit records of `out`, and True when a bad part is left.

    A message or an author name can hold the byte RS, so a split on RS can
    cut one record in parts. No field holds a NUL (git cuts `%B` at a NUL),
    so a whole record has 5 NULs: the parts are joined again, with RS, until
    the record has them. Parts left at the end with too few NULs are bad.
    """
    records: list[str] = []
    part = ""
    for piece in out.split(_RS)[1:]:
        part = f"{part}{_RS}{piece}" if part else piece
        if part.count(_FS) >= 5:
            records.append(part)
            part = ""
    return records, bool(part)


def _commits(out: str) -> tuple[list[_Commit], bool]:
    """Return the commits in the output `out` of `_log`, in git's order.

    The second value is True when the end of `out` is not a whole record.
    """
    records, bad = _records(out)
    commits: list[_Commit] = []
    for record in records:
        fields = record.split(_FS, 5)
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
    return commits, bad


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
    read with `git log --all`. A git older than 2.44 is one error entry, and
    the reader reads nothing (`failed`). A repo that the reader refuses (see
    `_git_dir`), or a `git log` that fails, is one error entry, and its name
    goes in `skipped`. Output that is not a whole commit record is one error
    entry. The text of an item goes into the item only through the owner's
    decisions (`apply`).
    """
    where = str(src.path)
    if src.kind != "git":
        return source_failed(
            where,
            f"The source {src.id} is of kind {src.kind}, not git. "
            "Fix the kind in facts.toml.",
        )
    if not is_dir(src.path):
        return source_failed(
            where, f"The git folder {where} does not exist. Fix the source path."
        )
    try:
        names = _repos(src.path)
    except OSError as exc:
        return source_failed(
            where,
            f"The git folder {where} cannot be read: {exc.strerror}. "
            "Check the permissions of the folder.",
        )
    problem = _version_problem()
    if problem is not None:
        return source_failed(where, problem)
    result = ReadResult()
    root = src.path.resolve()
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
        try:
            gitdir = _git_dir(root, repo)
            out = _log(gitdir, repo)
        except (_Refused, _GitFailed) as exc:
            result.errors.append(
                (name, f"The repo {name}: {exc}. {_FIX_REPO} Its old rows stay.")
            )
            result.skipped.append(name)
            continue
        commits, bad = _commits(out)
        if bad:
            result.errors.append(
                (
                    name,
                    f"The repo {name}: the end of the git log output cannot be "
                    f"read as a commit. The reader skips it. {_FIX_REPO}",
                )
            )
        for c in commits:
            item, fields = _item(src, name, c, owners, text_limit)
            kept = apply(item, match_rule(rules, fields), decisions)
            if kept is not None:
                result.items.append(kept)
    return result
