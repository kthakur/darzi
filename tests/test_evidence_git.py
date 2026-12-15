"""Tests of the git reader (docs/SPEC.md section 16, E-4).

Each test builds synthetic git repos in `tmp_path`, with commits by
"Test Person <test.person@example.com>" and "Other <other@example.com>".
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from darzi.evidence import Item, ReadResult
from darzi.evidence.config import HoldRule, SourceConfig, SourceKind
from darzi.evidence.read_git import GIT, read_git
from darzi.evidence.rules import Decision
from darzi.evidence.store import open_index, replace_source, search

OWNER = "test.person@example.com"
PERSON = ("Test Person", OWNER)
OTHER = ("Other", "other@example.com")

pytestmark = pytest.mark.skipif(not Path(GIT).exists(), reason=f"no {GIT}")


def git(
    repo: Path, *args: str, author: tuple[str, str] = PERSON, when: str = ""
) -> str:
    """Run git in `repo` with no user or system config, as `author`."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME=author[0],
        GIT_AUTHOR_EMAIL=author[1],
        GIT_COMMITTER_NAME=author[0],
        GIT_COMMITTER_EMAIL=author[1],
    )
    if when:
        env.update(GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)
    done = subprocess.run(
        [GIT, "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        capture_output=True,
        env=env,
        check=True,
    )
    return done.stdout.decode("utf-8")


def init(repo: Path) -> Path:
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    return repo


def commit(
    repo: Path,
    name: str,
    message: str,
    *,
    author: tuple[str, str] = PERSON,
    when: str = "2026-01-15T10:00:00+02:00",
) -> str:
    """Write the file `name`, commit it with `message`, return the hash."""
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{message}\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message, author=author, when=when)
    return git(repo, "rev-parse", "HEAD").strip()


def acme(root: Path) -> Path:
    """Make `<root>/acme`: two commits by Test Person and one by Other."""
    repo = init(root / "acme")
    commit(repo, "src/widget.py", "Add the widget")
    commit(repo, "README.md", "Fix a typo", author=OTHER)
    commit(repo, "docs/install.md", "Write the install notes\n\nFor Acme users.")
    return repo


def source(root: Path, *include: str, kind: SourceKind = "git") -> SourceConfig:
    return SourceConfig(
        id="git-test",
        kind=kind,
        path=root,
        include=include or ("*",),
        owner_addresses=(OWNER,),
    )


def read(
    root: Path,
    *include: str,
    rules: tuple[HoldRule, ...] = (),
    decisions: tuple[Decision, ...] = (),
    text_limit: int = 20000,
) -> ReadResult:
    return read_git(source(root, *include), rules, decisions, text_limit)


def by_title(res: ReadResult) -> dict[str, Item]:
    assert res.errors == []
    return {i.title: i for i in res.items}


def test_reads_all_commits_with_owner_flag(tmp_path: Path) -> None:
    acme(tmp_path)
    res = read(tmp_path)
    assert res.errors == []
    assert len(res.items) == 3
    assert sum(i.sent_by_owner for i in res.items) == 2


def test_changed_files_are_searchable(tmp_path: Path) -> None:
    acme(tmp_path)
    item = by_title(read(tmp_path))["Add the widget"]
    assert "src/widget.py" in item.text
    assert "widget.py" in item.text


def test_folder_without_git_is_an_error_not_a_crash(tmp_path: Path) -> None:
    acme(tmp_path)
    (tmp_path / "notes").mkdir()
    res = read(tmp_path)
    assert len(res.items) == 3
    assert len(res.errors) == 1
    where, reason = res.errors[0]
    assert where == "notes" and ".git" in reason


def test_commit_item_fields(tmp_path: Path) -> None:
    repo = init(tmp_path / "acme")
    sha = commit(repo, "src/widget.py", "Add the widget\n\nIt draws Acme charts.")
    item = by_title(read(tmp_path))["Add the widget"]
    assert item.source == "git-test"
    assert item.kind == "commit"
    assert item.ref == f"acme@{sha}"
    assert item.thread == item.ref
    assert item.date == "2026-01-15T08:00:00Z"
    assert item.people == f"Test Person <{OWNER}>"
    assert item.folder == "acme" and item.path == "acme"
    assert item.attachments == ""
    assert item.status == "indexed" and item.rule == "" and item.error == ""
    assert item.sent_by_owner is True
    assert item.text == "Add the widget\n\nIt draws Acme charts.\nsrc/widget.py"


def test_reads_only_included_repos(tmp_path: Path) -> None:
    acme(tmp_path)
    commit(init(tmp_path / "private"), "a.txt", "Not for the index")
    res = read(tmp_path, "ac*")
    assert res.errors == []
    assert {i.folder for i in res.items} == {"acme"}


def test_reads_each_branch(tmp_path: Path) -> None:
    repo = init(tmp_path / "acme")
    commit(repo, "a.txt", "On main")
    git(repo, "switch", "-q", "-c", "side")
    commit(repo, "b.txt", "On side")
    git(repo, "switch", "-q", "main")
    assert set(by_title(read(tmp_path))) == {"On main", "On side"}


def test_file_names_with_other_letters_are_not_quoted(tmp_path: Path) -> None:
    commit(init(tmp_path / "acme"), "café.txt", "Add the menu")
    assert "café.txt" in by_title(read(tmp_path))["Add the menu"].text


def test_repo_with_no_commits_has_no_items(tmp_path: Path) -> None:
    init(tmp_path / "acme")
    assert read(tmp_path) == ReadResult()


def test_failed_git_log_is_one_error(tmp_path: Path) -> None:
    acme(tmp_path)
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / ".git").write_text("gitdir: nowhere\n", encoding="utf-8")
    res = read(tmp_path)
    assert len(res.items) == 3
    assert len(res.errors) == 1 and res.errors[0][0] == "broken"
    assert "git log failed" in res.errors[0][1]


def test_missing_source_folder_is_one_error(tmp_path: Path) -> None:
    res = read(tmp_path / "absent")
    assert res.items == []
    assert len(res.errors) == 1 and "does not exist" in res.errors[0][1]


def test_source_of_another_kind_is_one_error(tmp_path: Path) -> None:
    acme(tmp_path)
    res = read_git(source(tmp_path, kind="mail"), (), (), 100)
    assert res.items == []
    assert len(res.errors) == 1 and "git-test" in res.errors[0][1]


def test_text_is_cut_to_the_limit(tmp_path: Path) -> None:
    acme(tmp_path)
    assert {len(i.text) for i in read(tmp_path, text_limit=5).items} == {5}


def test_held_commit_keeps_metadata_only(tmp_path: Path) -> None:
    acme(tmp_path)
    commit(tmp_path / "acme", "pay.txt", "Salary table for review")
    pay = HoldRule("pay", ("salary",), ("subject", "body", "name"), False)
    item = by_title(read(tmp_path, rules=(pay,)))["Salary table for review"]
    assert item.status == "held" and item.rule == "pay" and item.text == ""
    assert item.people == f"Test Person <{OWNER}>"


def test_rule_matches_changed_file_name_and_author(tmp_path: Path) -> None:
    acme(tmp_path)
    names = HoldRule("pay", ("payslip",), ("name",), False)
    other = HoldRule("other", ("other@example.com",), ("from",), False)
    commit(tmp_path / "acme", "payslip/jan.txt", "Add a table")
    items = by_title(read(tmp_path, rules=(names, other)))
    assert items["Add a table"].rule == "pay"
    assert items["Fix a typo"].rule == "other"
    assert items["Add the widget"].status == "indexed"


def test_decisions_are_followed(tmp_path: Path) -> None:
    acme(tmp_path)
    other = HoldRule("other", ("other@example.com",), ("from",), False)
    read_all = (Decision("git-test", "other", "*", "read"),)
    item = by_title(read(tmp_path, rules=(other,), decisions=read_all))["Fix a typo"]
    assert item.status == "indexed" and item.text.startswith("Fix a typo")
    drop = (Decision("git-test", "other", "*", "drop"),)
    assert "Fix a typo" not in by_title(read(tmp_path, rules=(other,), decisions=drop))


def test_never_open_rule_on_repo_name_holds_without_git(tmp_path: Path) -> None:
    acme(tmp_path)
    # A folder with no .git: a read would give an error, not an item.
    (tmp_path / "passwords").mkdir()
    secrets = HoldRule("credentials", ("passwords",), ("folder", "name"), True)
    res = read(tmp_path, rules=(secrets,))
    assert res.errors == []
    held = [i for i in res.items if i.status == "held"]
    assert len(held) == 1
    item = held[0]
    assert item.ref == "passwords" and item.rule == "credentials"
    assert (item.title, item.people, item.text, item.date) == ("", "", "", "")


def test_refs_are_unique_and_go_into_the_store(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    acme(archive)
    commit(init(archive / "acme-copy"), "src/widget.py", "Add the widget")
    items = read(archive).items
    assert len({i.ref for i in items}) == len(items) == 4
    conn = open_index(tmp_path / "index" / "e.db")
    assert replace_source(conn, "git-test", items) == 4
    assert len(search(conn, "widget")) == 2


def test_same_repo_gives_same_items(tmp_path: Path) -> None:
    acme(tmp_path)
    assert read(tmp_path) == read(tmp_path)


# Repo-local config and repo state must not make the reader run a command or
# fetch. The tests below use only folders in tmp_path; no test uses the network.

SAFE_ENV = {
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_NO_REPLACE_OBJECTS": "1",
}
SAFE_CONFIG = (
    "core.quotePath=false",
    "protocol.allow=never",
    "core.fsmonitor=false",
    "core.hooksPath=/dev/null",
    "core.sshCommand=false",
)


def test_git_runs_with_the_safe_env_and_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    acme(tmp_path)
    calls: list[tuple[list[str], dict[str, str]]] = []
    real = subprocess.run

    def spy(args: list[str], **kw: Any) -> Any:
        calls.append((list(args), dict(kw["env"])))
        return real(args, **kw)

    monkeypatch.setenv("GIT_DIR", "/elsewhere")
    monkeypatch.setattr("darzi.evidence.read_git.subprocess.run", spy)
    assert len(read(tmp_path).items) == 3
    assert len(calls) == 1
    args, env = calls[0]
    assert args[0] == GIT
    assert env == SAFE_ENV
    pairs = {args[i + 1] for i, a in enumerate(args[:-1]) if a == "-c"}
    assert pairs == set(SAFE_CONFIG)
    assert args.index("log") > max(i for i, a in enumerate(args) if a == "-c")
    assert "--no-show-signature" in args


def test_repo_fsmonitor_script_does_not_run(tmp_path: Path) -> None:
    repo = acme(tmp_path / "archive")
    marker = tmp_path / "ran"
    script = tmp_path / "monitor.sh"
    script.write_text(f"#!/bin/sh\ntouch '{marker}'\n", encoding="utf-8")
    script.chmod(0o755)
    git(repo, "config", "core.fsmonitor", str(script))
    git(repo, "config", "log.showSignature", "true")
    res = read(tmp_path / "archive")
    assert len(res.items) == 3
    assert not marker.exists()


def test_replace_refs_are_not_followed(tmp_path: Path) -> None:
    repo = acme(tmp_path)
    old = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "commit", "-q", "--amend", "-m", "Replaced text")
    new = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "reset", "-q", "--hard", old)
    git(repo, "replace", old, new)
    refs = {i.ref: i.title for i in read(tmp_path).items}
    # The old hash keeps its own text; it is not shown as the replacement.
    assert refs[f"acme@{old}"] == "Write the install notes"


def test_partial_clone_does_not_fetch(tmp_path: Path) -> None:
    """A local `file://` server stands in for a remote: no network is used."""
    server = acme(tmp_path / "server")
    git(server, "config", "uploadpack.allowFilter", "true")
    archive = tmp_path / "archive"
    archive.mkdir()
    git(archive, "clone", "-q", "--filter=tree:0", "--no-checkout",
        f"file://{server}", "acme")  # fmt: skip
    packs = archive / "acme" / ".git" / "objects" / "pack"
    before = sorted(p.name for p in packs.iterdir())
    res = read(archive)
    assert sorted(p.name for p in packs.iterdir()) == before
    assert len(res.errors) == 1 and res.errors[0][0] == "acme"


def test_symlinked_dot_git_is_one_error(tmp_path: Path) -> None:
    real = acme(tmp_path / "outside")
    archive = tmp_path / "archive"
    acme(archive)
    (archive / "linked").mkdir()
    (archive / "linked" / ".git").symlink_to(real / ".git")
    res = read(archive)
    assert len(res.items) == 3
    assert len(res.errors) == 1 and res.errors[0][0] == "linked"
    assert "link" in res.errors[0][1]


def test_gitdir_outside_the_source_is_one_error(tmp_path: Path) -> None:
    real = acme(tmp_path / "outside")
    archive = tmp_path / "archive"
    acme(archive)
    (archive / "pointer").mkdir()
    (archive / "pointer" / ".git").write_text(
        f"gitdir: {real / '.git'}\n", encoding="utf-8"
    )
    (archive / "dotdot").mkdir()
    (archive / "dotdot" / ".git").write_text(
        "gitdir: ../../outside/.git\n", encoding="utf-8"
    )
    res = read(archive)
    assert len(res.items) == 3
    assert sorted(w for w, _ in res.errors) == ["dotdot", "pointer"]
    assert all("outside" in why for _, why in res.errors)


def test_gitdir_inside_the_source_is_read(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    repo = acme(archive)
    git(repo, "worktree", "add", "-q", str(archive / "acme-side"))
    res = read(archive)
    assert res.errors == []
    assert {i.folder for i in res.items} == {"acme", "acme-side"}
