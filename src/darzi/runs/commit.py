"""`facts commit-run RUN`: commit one run folder, and only that folder (W-15).

A data root in git commits a run folder after `new-run`, after `finalize` and
after `submitted` (docs/SPEC.md sections 6, 8 and 11). The commit holds only
the files of the run folder. The command refuses, before it changes the git
index, when other work is staged or changed, when a file is named
`answers.yaml`, or when the data root is not the top folder of a git work tree.
An unstaged change in another run folder is not other work (W-16): a batch of
runs commits one run at a time.

darzi starts git by its fixed path, with a list of arguments and no shell. The
environment of git has no `GIT_*` variable, so that no variable can point the
commit at another repo or index. The hooks and settings of the data root's own
repo run as for each commit. The command makes no network call: it does not
push.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from darzi.facts.check import MANIFEST
from darzi.facts.repo import InputError, load_master, load_rules, load_selections
from darzi.facts.rules import validate_rules
from darzi.facts.validate import validate
from darzi.paths import exists, is_dir
from darzi.runs.finalize import OUT
from darzi.runs.lock import locked
from darzi.runs.runs import APPLICATIONS, RUN_YAML, load_meta
from darzi.runs.signing import in_data_root
from darzi.schemas import MASTER, RULES, load_schema

GIT = "/usr/bin/git"
ANSWERS = "answers.yaml"
# Each of these names in the run folder must not be a symbolic link.
NO_LINKS = (RUN_YAML, MANIFEST, OUT)
# A file in the git folder for each operation that is not complete.
IN_PROGRESS = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "rebase-merge",
    "rebase-apply",
)
# The largest manifest.json and output file that commit-run reads.
MAX_MANIFEST = 256 * 1024
MAX_OUT_FILE = 64 * 1024 * 1024
GIT_TIMEOUT = 300


class CommitFailed(InputError):
    """A check found errors: exit code 1. A plain InputError is exit code 2."""


@dataclass(frozen=True)
class Committed:
    """The result of `commit_run`: the commit, or None when nothing changed."""

    run: str
    commit: str | None
    files: list[str]


def git_env() -> dict[str, str]:
    """Return a copy of the environment with each `GIT_*` variable removed."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    """Run `git -C repo args`. Raise InputError when git cannot run."""
    try:
        return subprocess.run(
            [GIT, "-C", str(repo), *args],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env=git_env(),
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise InputError(
            f"cannot run {GIT}: {exc}. Install git, or check that {GIT} exists."
        ) from exc


def _err(done: subprocess.CompletedProcess[bytes]) -> str:
    text = done.stderr.decode("utf-8", "replace").strip()
    return text.splitlines()[-1] if text else f"exit code {done.returncode}"


def _top_folder(repo: Path) -> Path:
    """Refuse unless `repo` is the top folder of a git work tree."""
    done = _git(repo, "rev-parse", "--show-toplevel")
    if done.returncode != 0:
        raise InputError(
            f"the data root {repo} is not in a git repo ({_err(done)}). "
            "commit-run works only in a data root that is a git repo."
        )
    top = Path(os.fsdecode(done.stdout.rstrip(b"\n")))
    if top.resolve() != repo.resolve():
        raise InputError(
            f"the data root {repo} is not the top folder of its git repo ({top}). "
            "commit-run works only when the data root is the top folder."
        )
    return top


def _refuse_run(repo: Path, run_dir: Path) -> str:
    """Refuse a run folder that is not a real `applications/<run>` of `repo`.

    Return the path of the run folder relative to the data root, with `/`.
    """
    try:
        inside = in_data_root(repo, "run", run_dir)
    except (OSError, RuntimeError, ValueError) as exc:
        raise InputError(f"cannot read the path of {run_dir}: {exc}.") from exc
    if not inside or not is_dir(run_dir):
        raise InputError(
            f"{run_dir} is not a run folder of the data root {repo}. commit-run "
            f"works only on a real folder {APPLICATIONS}/<run> of the data root. "
            "Pass the right run folder or --repo."
        )
    for name in NO_LINKS:
        if (run_dir / name).is_symlink():
            raise InputError(
                f"{run_dir / name} is a symbolic link. commit-run does not commit "
                "a link at this name. Remove the link."
            )
    return f"{APPLICATIONS}/{run_dir.resolve().name}"


def _refuse_in_progress(repo: Path) -> None:
    """Refuse when a merge, rebase, cherry-pick or revert is not complete."""
    done = _git(repo, "rev-parse", "--absolute-git-dir")
    if done.returncode != 0:
        raise InputError(f"cannot find the git folder of {repo}: {_err(done)}.")
    git_dir = Path(os.fsdecode(done.stdout.rstrip(b"\n")))
    for name in IN_PROGRESS:
        if exists(git_dir / name):
            raise InputError(
                f"a git operation is in progress in {repo} ({name}). Complete or "
                "stop it, then run commit-run again."
            )


def _status_paths(repo: Path) -> list[tuple[str, list[str]]]:
    """Return each entry of `git status`: its two-letter code and its paths."""
    done = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if done.returncode != 0:
        raise InputError(f"git status failed in {repo}: {_err(done)}.")
    fields = [os.fsdecode(f) for f in done.stdout.split(b"\0")]
    entries: list[tuple[str, list[str]]] = []
    i = 0
    while i < len(fields):
        field = fields[i]
        i += 1
        if not field:
            continue
        code, path = field[:2], field[3:]
        paths = [path]
        if "R" in code or "C" in code:
            # A rename or a copy: the next field is the old name.
            paths.append(fields[i])
            i += 1
        entries.append((code, paths))
    return entries


def _under(path: str, rel: str) -> bool:
    return path == rel or path.startswith(rel + "/")


def _in_a_run(path: str) -> bool:
    """Return True when `path` is in a run folder `applications/<run>/`."""
    parts = path.split("/")
    return len(parts) >= 3 and parts[0] == APPLICATIONS and parts[1] != ""


def _refuse_other_changes(repo: Path, rel: str) -> None:
    """Refuse other work, and each file named answers.yaml.

    An unstaged change in another run folder is permitted (W-16): `git commit
    -- RUN` does not take it, and it stays in the work tree. A path that is
    staged outside `RUN` is refused, also in another run folder.
    """
    for code, paths in _status_paths(repo):
        for path in paths:
            if path.rsplit("/", 1)[-1] == ANSWERS:
                raise InputError(
                    f"{path} is a file named {ANSWERS}. commit-run never commits "
                    f"it. Move it out of the run folder, or add it to .gitignore."
                )
        if code == "??":
            continue
        outside = [p for p in paths if not _under(p, rel)]
        not_runs = [p for p in outside if not _in_a_run(p)]
        if not_runs:
            raise InputError(
                f"{not_runs[0]} is staged or changed, and it is not in {rel}. "
                "commit-run commits only the run folder. Commit or undo the "
                "other change first."
            )
        if outside and code[0] != " ":
            raise InputError(
                f"{outside[0]} is staged, and it is not in {rel}. commit-run "
                "commits only the run folder. Commit that run with commit-run, "
                "or unstage the path, first."
            )


def _check_facts(repo: Path) -> None:
    """Run the checks of `facts validate`. Raise CommitFailed on an error."""
    findings = validate(load_master(repo), load_schema(MASTER), load_selections(repo))
    findings += validate_rules(load_rules(repo), load_schema(RULES))
    errors = [f for f in findings if f.severity == "error"]
    if errors:
        raise CommitFailed(
            f"facts validate found {len(errors)} errors. Run facts validate, "
            "correct them, then run commit-run again."
        )


def _read_once(path: Path, limit: int) -> bytes:
    """Return the bytes of the regular file `path`, read one time, no link."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise OSError(f"{path.name} is not a regular file")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path.name} is too large")
    return data


def _check_manifest(run_dir: Path) -> None:
    """When manifest.json exists, check each hash and the entries of out/."""
    path = run_dir / MANIFEST
    if not exists(path):
        return
    again = f"Run facts finalize {run_dir} again, or ask the owner."
    try:
        data: Any = json.loads(_read_once(path, MAX_MANIFEST).decode("utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise CommitFailed(f"{path} cannot be read: {exc}. {again}") from exc
    items: Any = data.get("files") if isinstance(data, dict) else None  # pyright: ignore[reportUnknownMemberType]
    if not isinstance(items, list):
        raise CommitFailed(f"{path} has no list of files. {again}")
    names: list[str] = []
    for item in items:  # pyright: ignore[reportUnknownVariableType]
        entry: Any = item
        rel: Any = entry.get("path") if isinstance(entry, dict) else None  # pyright: ignore[reportUnknownMemberType]
        digest: Any = entry.get("sha256") if isinstance(entry, dict) else None  # pyright: ignore[reportUnknownMemberType]
        if not isinstance(rel, str) or not isinstance(digest, str):
            raise CommitFailed(f"a file entry of {path} is not valid. {again}")
        parts = rel.split("/")
        if len(parts) != 2 or parts[0] != OUT or parts[1] in ("", ".", ".."):
            raise CommitFailed(f"{path} names a file outside {OUT}/: {rel}. {again}")
        try:
            body = _read_once(run_dir / rel, MAX_OUT_FILE)
        except (OSError, ValueError) as exc:
            raise CommitFailed(
                f"{run_dir / rel} is missing, a link, or cannot be read: {exc}. {again}"
            ) from exc
        if not hmac.compare_digest(hashlib.sha256(body).hexdigest(), digest):
            raise CommitFailed(
                f"{run_dir / rel} changed after finalize: its hash is not the "
                f"manifest hash. {again}"
            )
        names.append(parts[1])
    try:
        found = sorted(os.listdir(run_dir / OUT)) if is_dir(run_dir / OUT) else []
    except OSError as exc:
        raise CommitFailed(f"cannot list {run_dir / OUT}: {exc}. {again}") from exc
    if found != sorted(names):
        raise CommitFailed(
            f"{run_dir / OUT} holds other entries than the manifest files. {again}"
        )


def _staged(repo: Path, rel: str) -> list[str]:
    done = _git(repo, "diff", "--cached", "--name-only", "-z", "--", rel)
    if done.returncode != 0:
        raise InputError(f"git diff failed in {repo}: {_err(done)}.")
    return [os.fsdecode(p) for p in done.stdout.split(b"\0") if p]


def commit_run(repo: Path, run_dir: Path, message: str | None) -> Committed:
    """Commit the files of `run_dir`, and only those, on the current branch.

    Raises InputError (exit code 2) for each refusal and CommitFailed (exit
    code 1) when a check finds errors. A refusal or a failed check makes no
    commit and does not change the git index.
    """
    if message is not None and not message.strip():
        raise InputError("the commit message is empty. Give a message with -m.")
    _top_folder(repo)
    rel = _refuse_run(repo, run_dir)
    with locked(run_dir, InputError):
        _refuse_in_progress(repo)
        _refuse_other_changes(repo, rel)
        _check_facts(repo)
        _check_manifest(run_dir)
        meta = load_meta(run_dir)
        text = message or f"run {run_dir.resolve().name}: {meta.get('status')}"
        done = _git(repo, "add", "-A", "--", rel)
        if done.returncode != 0:
            raise InputError(f"git add failed in {repo}: {_err(done)}.")
        files = _staged(repo, rel)
        if not files:
            return Committed(rel, None, [])
        done = _git(repo, "commit", "--quiet", "-m", text, "--", rel)
        if done.returncode != 0:
            _git(repo, "reset", "--quiet", "--", rel)
            raise CommitFailed(
                f"git commit failed in {repo}: {_err(done)}. Nothing was committed."
            )
        head = _git(repo, "rev-parse", "HEAD")
        sha = head.stdout.decode("ascii", "replace").strip()
        return Committed(rel, sha, files)
