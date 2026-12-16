"""The git reader (docs/SPEC.md section 16, E-4).

The reader reads each repo in the source folder whose name matches an
`include` glob, with `git log --all`. It never changes a repo: `git log` only
reads.
"""

import dataclasses
import fnmatch
import os
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from pathlib import Path

from darzi.evidence import Item, ReadResult, source_failed
from darzi.evidence.config import HoldRule, SourceConfig
from darzi.evidence.rules import UNREADABLE_TEXT, Decision, apply, match_rule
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
# The last settings keep the list of changed files whole and as it is: the
# root commit lists its files, and no name is relative, cut or given a prefix.
_SAFE_CONFIG = (
    "core.quotePath=false",
    "protocol.allow=never",
    *(f"protocol.{p}.allow=never" for p in _PROTOCOLS),
    "core.fsmonitor=false",
    "core.hooksPath=/dev/null",
    "core.sshCommand=false",
    "core.askPass=",
    "i18n.logOutputEncoding=UTF-8",
    "i18n.commitEncoding=UTF-8",
    "log.showRoot=true",
    "diff.relative=false",
    "diff.noprefix=false",
    "diff.mnemonicPrefix=false",
    "diff.ignoreSubmodules=none",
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

# The reader trusts no text that git formats for display: git can convert,
# quote, escape, cut or drop a value when it formats it. `git log` gives only
# the commit hashes and the changed file names, with `-z`: each item ends with
# a NUL, and a name is its raw bytes, not quoted. A commit is RS and its hash,
# then a status and a name for each changed file. The message, the author,
# the address and the date come from the commit object (`git cat-file`).
_FS = "\x00"
_LOG_ARGS = (
    "-z",
    "--format=%x1e%H",
    "--name-status",
    "--no-renames",
    "--diff-merges=off",
    "--no-ext-diff",
)
# This option and two settings of _SAFE_CONFIG override the log output
# encoding and the commit encoding settings of the repo. The reader reads the
# bytes as UTF-8. A byte that is not UTF-8 becomes a surrogate escape (U+DC80
# to U+DCFF), so the reader knows that the commit does not decode.
_UTF8 = "--encoding=UTF-8"
# The record of a commit, and the status of a change. With --no-renames and
# --diff-merges=off a status is one letter; the first change of a commit has a
# newline before its status.
_HEADER = re.compile("\x1e([0-9a-f]{40}|[0-9a-f]{64})")
_STATUS = re.compile("\n?[ADMTUX]")
# A commit that names another encoding in its header, or names one more than
# once: the rules cannot check its text, whatever its bytes are (UTF-16 text
# can also be UTF-8 with a NUL after each letter), so it is unreadable. The
# header must be exactly one of these names (ASCII, any case), or absent.
_UTF8_NAMES = frozenset(("utf-8", "utf8"))
_AUTHOR = re.compile(r"(.*) <(.*)> ([0-9]+) ([+-])([0-9]{2})([0-9]{2})")
_ESCAPED = re.compile("[\udc80-\udcff]")
# A control character (Unicode Cc) other than tab, newline and carriage
# return: normalize() makes it a space, which can split a word. NUL too.
_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
# Each control character (Unicode Cc): a file name, an author or an address
# may have none.
_ANY_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f]")
_UNDECODED_NOTE = (
    "commit is not plain UTF-8 text (its encoding header is not exactly "
    "UTF-8, or its message, author, address or a file name has a byte that "
    "is not UTF-8 or a control character), so the hold rules cannot check "
    "it; decide to release"
)


@dataclass(frozen=True)
class _Commit:
    """One commit, read from raw bytes.

    `undecoded` is True when the encoding header of the commit is not
    exactly UTF-8, when a field or a file name has a byte that is not UTF-8
    (then that byte is U+FFFD), when the message has a control character
    other than tab, newline and carriage return, or when the author, the
    address or a file name has any control character.
    """

    hash: str
    author: str
    email: str
    date: str
    message: str
    files: tuple[str, ...]
    undecoded: bool = False


class _GitFailed(Exception):
    """`git log` did not run, or exited with a code other than 0."""


class _BadOutput(Exception):
    """The output of `git log` is not a list of whole commit records."""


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


def _git(
    args: list[str], cwd: str | None = None, errors: str = "replace"
) -> "subprocess.CompletedProcess[str]":
    """Run GIT with `args` and the safe environment, or raise _GitFailed.

    The output is read as UTF-8; `errors` says what a byte that is not
    UTF-8 becomes.
    """
    try:
        return subprocess.run(
            [GIT, *args],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors=errors,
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


def _run_git(gitdir: Path, repo: Path, what: str, args: list[str]) -> str:
    """Run git on `gitdir` with the safe config and `args`; return its output.

    The output is read as UTF-8; a byte that is not UTF-8 is a surrogate
    escape. Raise _GitFailed when git exits with a code other than 0.
    """
    safe = [arg for pair in _SAFE_CONFIG for arg in ("-c", pair)]
    head = [f"--git-dir={gitdir}", f"--work-tree={repo}", *safe]
    done = _git([*head, *args], cwd="/", errors="surrogateescape")
    if done.returncode != 0:
        lines = _clean(done.stderr).strip().splitlines()
        why = lines[-1] if lines else f"exit code {done.returncode}"
        raise _GitFailed(f"{what} failed: {why}")
    return done.stdout


def _log(gitdir: Path, repo: Path) -> str:
    """Return the output of `git log` for `gitdir`, or raise _GitFailed.

    The output has only the hash of each commit and its changed file names
    (see _LOG_ARGS).
    """
    args = ["log", "--all", "--no-color", "--no-show-signature", _UTF8, *_LOG_ARGS]
    return _run_git(gitdir, repo, "git log", args)


def _objects(gitdir: Path, repo: Path, hashes: Sequence[str]) -> dict[str, str]:
    """Return the commit object of each hash in `hashes`, as it is.

    One `git cat-file --batch` reads them all. The bytes are read as UTF-8; a
    byte that is not UTF-8 is a surrogate escape. Raise _GitFailed when git
    fails, and _BadOutput when the output does not give each object whole.
    """
    if not hashes:
        return {}
    safe = [arg for pair in _SAFE_CONFIG for arg in ("-c", pair)]
    args = [GIT, f"--git-dir={gitdir}", f"--work-tree={repo}", *safe]
    try:
        done = subprocess.run(
            [*args, "cat-file", "--batch"],
            check=False,
            capture_output=True,
            input="".join(f"{h}\n" for h in hashes).encode("ascii"),
            env=_git_env(),
            cwd="/",
            timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _GitFailed(f"{GIT} cannot run: {exc}") from exc
    if done.returncode != 0:
        why = _clean(done.stderr.decode("utf-8", "surrogateescape")).strip()
        lines = why.splitlines()
        raise _GitFailed(
            f"git cat-file failed: {lines[-1] if lines else done.returncode}"
        )
    return _batch(done.stdout, hashes)


def _batch(out: bytes, hashes: Sequence[str]) -> dict[str, str]:
    """Return the objects in the `git cat-file --batch` output `out`.

    Each object is a line `<hash> commit <size>`, then `size` bytes, then a
    newline. Raise _BadOutput when an object is missing or not whole.
    """
    objects: dict[str, str] = {}
    pos = 0
    for sha in hashes:
        end = out.find(b"\n", pos)
        head = out[pos:end].split(b" ") if end >= 0 else []
        if (
            len(head) != 3
            or head[0] != sha.encode("ascii")
            or head[1] != b"commit"
            or not head[2].isdigit()
        ):
            raise _BadOutput("a commit object is missing")
        start = end + 1
        stop = start + int(head[2])
        if out[stop : stop + 1] != b"\n":
            raise _BadOutput("a commit object is not whole")
        objects[sha] = out[start:stop].decode("utf-8", "surrogateescape")
        pos = stop + 1
    return objects


def _clean(text: str) -> str:
    """Return `text` with each surrogate escape made U+FFFD."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _records(out: str) -> list[tuple[str, list[str]]]:
    """Return the hash and the changed file names of each commit in `out`.

    `out` is the output of `_log`: a list of items, each one ended by a NUL.
    A commit is the item RS and its hash, then two items for each change: a
    status and a file name. A file name is read by its place, never by what
    it holds, so a name that looks like a record is still a name. Raise
    _BadOutput when the output does not end with a NUL, when an item is not a
    record or a status where one must be (text before the first record too),
    or when a change has no name or an empty name.
    """
    if not out:
        return []
    items = out.split(_FS)
    if items.pop() != "":
        raise _BadOutput("the end of the output is not a whole record")
    records: list[tuple[str, list[str]]] = []
    at = 0
    while at < len(items):
        head = _HEADER.fullmatch(items[at])
        if head is not None:
            records.append((head.group(1), []))
            at += 1
            continue
        if not records or _STATUS.fullmatch(items[at]) is None:
            raise _BadOutput("a record has no full commit hash or no whole change")
        if at + 1 >= len(items) or not items[at + 1]:
            raise _BadOutput("a change has no file name")
        records[-1][1].append(items[at + 1])
        at += 2
    return records


def _encoding_is_utf8(head: list[str]) -> bool:
    """Return True when the header lines `head` name UTF-8, or no encoding.

    The `encoding` header must be there at most once, and its value must be
    exactly `utf-8` or `utf8` (ASCII, any case): no space, no NUL, nothing
    more.
    """
    names = [line[len("encoding ") :] for line in head if line.startswith("encoding ")]
    if not names:
        return True
    name = names[0]
    return len(names) == 1 and name.isascii() and name.lower() in _UTF8_NAMES


def _from_object(text: str) -> tuple[str, str, str, str, bool]:
    """Return the author, address, date and message of a commit, from its bytes.

    `text` is the commit object as `git cat-file` gives it: header lines, an
    empty line, then the message. The fifth value is True when the encoding
    header is exactly UTF-8 (or absent). The first `author` line counts, as
    in git. Raise _BadOutput when there is no author line with a date of
    ASCII digits and a time zone, when the time zone is out of range, or
    when the date does not fit a Python datetime.
    """
    header, _, message = text.partition("\n\n")
    head = header.split("\n")
    author = next((line for line in head if line.startswith("author ")), None)
    found = _AUTHOR.fullmatch(author[len("author ") :]) if author else None
    if found is None:
        raise _BadOutput("a commit object has no author line")
    name, email, seconds, sign, hours, minutes = found.groups()
    if int(hours) >= 24 or int(minutes) >= 60:
        raise _BadOutput("a commit object has no valid time zone")
    offset = timedelta(hours=int(hours), minutes=int(minutes))
    try:
        zone = timezone(-offset if sign == "-" else offset)
        when = datetime.fromtimestamp(int(seconds), tz=zone)
    except (OverflowError, OSError, ValueError) as exc:
        raise _BadOutput("a commit object has no date that fits") from exc
    return name, email, when.isoformat(), message, _encoding_is_utf8(head)


def _bad_text(text: str, control: re.Pattern[str]) -> bool:
    """Return True when `text` has a byte that is not UTF-8 or a `control`."""
    return _ESCAPED.search(text) is not None or control.search(text) is not None


def _commits(
    out: str, read_objects: Callable[[Sequence[str]], dict[str, str]]
) -> list[_Commit]:
    """Return the commits in the output `out` of `_log`, in git's order.

    `read_objects(hashes)` returns the commit object of each hash. Each field
    comes from raw bytes: the message, the author, the address and the date
    from the commit object, the file names from `out`. A commit is
    unreadable when its encoding header is not exactly UTF-8, when a field
    or a file name has a byte that is not UTF-8, when the message has a
    control character other than tab, newline and carriage return, or when
    the author, the address or a file name has any control character. Raise
    _BadOutput when `out` is not a list of whole records, when an object is
    missing, or when an object has no author or no date that fits.
    """
    records = _records(out)
    objects = read_objects([sha for sha, _ in records])
    commits: list[_Commit] = []
    for sha, names in records:
        raw = objects.get(sha)
        if raw is None:
            raise _BadOutput("a commit object is missing")
        author, email, date, message, utf8 = _from_object(raw)
        undecoded = (
            not utf8
            or _bad_text(message, _CONTROL)
            or any(_bad_text(f, _ANY_CONTROL) for f in (author, email, *names))
        )
        commits.append(
            _Commit(
                hash=sha,
                author=_clean(author),
                email=_clean(email),
                date=date,
                message=_clean(message).strip(),
                files=tuple(_clean(n) for n in names),
                undecoded=undecoded,
            )
        )
    return commits


def _date(text: str) -> str | None:
    """Return the ISO 8601 date `text` in UTC, or None when it is not a date."""
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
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
        date=_date(c.date) or "",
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
    `_git_dir`), a `git log` that fails, and output that is not a whole
    commit record (a record with no full commit hash or no whole change, or
    a commit object with no author or no date that fits) are each one error
    entry, and the name of the repo goes in `skipped`, so its old rows stay.
    Each field is read from raw bytes, whatever the repo config says. A
    commit whose encoding header is not exactly UTF-8, or whose message,
    author, address or file names have bytes that are not UTF-8 or a control
    character (see `_commits`), and that no rule matches, is held with the
    rule `unreadable-text`. The text of an item goes into the item only
    through the owner's decisions (`apply`).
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
            commits = _commits(_log(gitdir, repo), partial(_objects, gitdir, repo))
        except (_Refused, _GitFailed) as exc:
            result.errors.append(
                (name, f"The repo {name}: {exc}. {_FIX_REPO} Its old rows stay.")
            )
            result.skipped.append(name)
            continue
        except _BadOutput as exc:
            result.errors.append(
                (
                    name,
                    f"The repo {name}: the git log output is not a whole commit "
                    f"record ({exc}). {_FIX_REPO} Its old rows stay.",
                )
            )
            result.skipped.append(name)
            continue
        for c in commits:
            item, fields = _item(src, name, c, owners, text_limit)
            rule = match_rule(rules, fields)
            if rule is None and c.undecoded:
                # Fail closed: the rules did not see the commit as it is.
                rule = UNREADABLE_TEXT
                item = dataclasses.replace(item, error=_UNDECODED_NOTE)
            kept = apply(item, rule, decisions)
            if kept is not None:
                result.items.append(kept)
    return result
