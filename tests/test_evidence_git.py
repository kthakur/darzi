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
from darzi.evidence import read_git as read_git_module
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
    # An empty .git folder passes the reader's checks; git log fails on it.
    (broken / ".git").mkdir(parents=True)
    res = read(tmp_path)
    assert len(res.items) == 3
    assert len(res.errors) == 1 and res.errors[0][0] == "broken"
    assert "git log failed" in res.errors[0][1]


def test_failed_or_refused_repos_are_skipped_not_failed(tmp_path: Path) -> None:
    acme(tmp_path)
    (tmp_path / "broken" / ".git").mkdir(parents=True)
    (tmp_path / "notes").mkdir()
    res = read(tmp_path)
    assert res.failed is False
    assert res.skipped == ["broken", "notes"]
    for _, reason in res.errors:
        assert "Fix the repo, or take it out of include." in reason


def test_missing_source_folder_is_one_error(tmp_path: Path) -> None:
    res = read(tmp_path / "absent")
    assert res.items == []
    assert len(res.errors) == 1 and "does not exist" in res.errors[0][1]
    assert res.failed is True


def test_source_of_another_kind_is_one_error(tmp_path: Path) -> None:
    acme(tmp_path)
    res = read_git(source(tmp_path, kind="mail"), (), (), 100)
    assert res.items == []
    assert len(res.errors) == 1 and "git-test" in res.errors[0][1]
    assert res.failed is True


def test_commit_with_the_record_separator_is_read(tmp_path: Path) -> None:
    repo = init(tmp_path / "acme")
    first = commit(repo, "a.txt", "real subject\n\n\x1edeadbeef hidden part")
    second = commit(repo, "b.txt", "Plain change", author=("Test\x1eName", OWNER))
    res = read(tmp_path)
    assert res.errors == []
    items = {i.ref: i for i in res.items}
    assert set(items) == {f"acme@{first}", f"acme@{second}"}
    assert items[f"acme@{first}"].title == "real subject"
    # RS is a control character: the rules cannot check the text.
    assert all(i.rule == "unreadable-text" and i.text == "" for i in res.items)


def test_unreadable_commit_record_is_one_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    init(tmp_path / "acme")

    def short_log(gitdir: Path, repo: Path) -> str:
        return "\x1eabc\x00x"

    monkeypatch.setattr(read_git_module, "_log", short_log)
    res = read(tmp_path)
    assert res.items == []
    assert [p for p, _ in res.errors] == ["acme"]
    assert "not a whole commit record" in res.errors[0][1]
    assert res.skipped == ["acme"]


GOOD_HASH = "0123456789abcdef0123456789abcdef01234567"


def record(sha: str = GOOD_HASH, changes: str = "\nA\x00a.txt\x00") -> str:
    """Return one commit record as `_log` gives it (`-z`, `--name-status`)."""
    return f"\x1e{sha}\x00{changes}"


@pytest.mark.parametrize(
    "bad",
    [
        record(sha="abc1234"),
        record(sha=""),
        record(sha=GOOD_HASH.upper()),
        record(sha=f"{GOOD_HASH}0"),
        record(sha=f"{GOOD_HASH} "),
        record(changes="\nA\x00"),
        record(changes="\nA\x00a.txt"),
        record(changes="\nR100\x00a.txt\x00b.txt\x00"),
        record(changes="\nZ\x00a.txt\x00"),
        record(changes="\nA\x00\x00"),
        f"a.txt\x00{record()}",
    ],
)
def test_record_without_a_full_hash_or_whole_changes_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    init(tmp_path / "acme")

    def broken_log(gitdir: Path, repo: Path) -> str:
        return record() + bad

    monkeypatch.setattr(read_git_module, "_log", broken_log)
    monkeypatch.setattr(read_git_module, "_objects", good_objects)
    res = read(tmp_path)
    assert res.items == []
    assert [p for p, _ in res.errors] == ["acme"]
    assert "not a whole commit record" in res.errors[0][1]
    assert res.skipped == ["acme"]


def good_objects(gitdir: Path, repo: Path, hashes: list[str]) -> dict[str, str]:
    """Return a whole commit object, by Test Person, for each hash."""
    head = f"tree x\nauthor Test Person <{OWNER}> {WHEN}\n"
    return {h: f"{head}\nAdd a note\n" for h in hashes}


def test_good_record_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    init(tmp_path / "acme")

    def two_records(gitdir: Path, repo: Path) -> str:
        names = "\nA\x00a.txt\x00M\x00\x1eb.txt\x00D\x00c d.txt\x00"
        return record(changes=names) + record(sha="ab" * 20, changes="")

    monkeypatch.setattr(read_git_module, "_log", two_records)
    monkeypatch.setattr(read_git_module, "_objects", good_objects)
    res = read(tmp_path)
    assert res.errors == []
    first, second = res.items
    assert first.ref == f"acme@{GOOD_HASH}"
    # The name with RS is read as a name, not as a new record; RS is a
    # control character, so the commit is held.
    assert first.rule == "unreadable-text"
    assert (second.status, second.text) == ("indexed", "Add a note")
    assert second.date == "2026-01-15T08:00:00Z"


@pytest.mark.parametrize(
    "out",
    [
        b"",
        b"0123 missing\n",
        f"{GOOD_HASH} commit 50\nshort\n".encode(),
        f"{GOOD_HASH} blob 2\nab\n".encode(),
    ],
)
def test_batch_output_without_the_whole_object_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, out: bytes
) -> None:
    init(tmp_path / "acme")

    def objects(gitdir: Path, repo: Path, hashes: list[str]) -> dict[str, str]:
        return read_git_module._batch(out, hashes)  # pyright: ignore[reportPrivateUsage]

    def one_record(gitdir: Path, repo: Path) -> str:
        return record()

    monkeypatch.setattr(read_git_module, "_log", one_record)
    monkeypatch.setattr(read_git_module, "_objects", objects)
    res = read(tmp_path)
    assert res.items == []
    assert "not a whole commit record" in res.errors[0][1]
    assert res.skipped == ["acme"]


def test_record_with_a_sha256_hash_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    init(tmp_path / "acme")
    sha = "ab" * 32

    def long_log(gitdir: Path, repo: Path) -> str:
        return record(sha=sha)

    monkeypatch.setattr(read_git_module, "_log", long_log)
    monkeypatch.setattr(read_git_module, "_objects", good_objects)
    res = read(tmp_path)
    assert res.errors == []
    assert [i.ref for i in res.items] == [f"acme@{sha}"]


# A repo config can name another encoding for the log output. The reader reads
# the output as UTF-8, whatever the repo config says.

PAY_BODY = HoldRule("pay", ("salary",), ("subject", "body"), False)
PAY_SUBJECT = HoldRule("pay", ("salary",), ("subject",), False)


@pytest.mark.parametrize("key", ["i18n.logOutputEncoding", "i18n.commitEncoding"])
@pytest.mark.parametrize("rule", [PAY_BODY, PAY_SUBJECT], ids=["body", "subject"])
def test_repo_encoding_setting_does_not_change_the_output(
    tmp_path: Path, key: str, rule: HoldRule
) -> None:
    repo = init(tmp_path / "acme")
    git(repo, "config", key, "utf-16")
    sha = commit(repo, "a.txt", "Salary review\n\nThe new amount is 4242")
    res = read(tmp_path, rules=(rule,))
    assert res.errors == []
    [item] = res.items
    assert item.ref == f"acme@{sha}"
    assert (item.status, item.rule, item.text) == ("held", "pay", "")
    assert item.title == "Salary review"
    assert item.date == "2026-01-15T08:00:00Z"
    assert item.people == f"Test Person <{OWNER}>"


@pytest.mark.parametrize("key", ["i18n.logOutputEncoding", "i18n.commitEncoding"])
def test_repo_encoding_setting_with_two_commits(tmp_path: Path, key: str) -> None:
    repo = init(tmp_path / "acme")
    git(repo, "config", key, "utf-16")
    first = commit(repo, "a.txt", "Salary review\n\nThe new amount is 4242")
    second = commit(repo, "b.txt", "Add the widget")
    res = read(tmp_path, rules=(PAY_BODY,))
    assert res.errors == []
    items = {i.ref: i for i in res.items}
    assert set(items) == {f"acme@{first}", f"acme@{second}"}
    assert items[f"acme@{first}"].rule == "pay"
    if key == "i18n.logOutputEncoding":
        assert items[f"acme@{second}"].status == "indexed"
        assert items[f"acme@{second}"].text == "Add the widget\nb.txt"
    else:
        # The commit names utf-16 in its header: it is held, whatever its bytes.
        assert items[f"acme@{second}"].rule == "unreadable-text"
        assert items[f"acme@{second}"].title == "Add the widget"


def commit_bytes(repo: Path, name: str, message: bytes) -> str:
    """Commit the file `name` with the raw bytes `message`; return the hash."""
    (repo / name).write_text("x\n", encoding="utf-8")
    note = repo.parent / f"{repo.name}-message.txt"
    note.write_bytes(message)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-F", str(note), when="2026-01-15T10:00:00+02:00")
    return git(repo, "rev-parse", "HEAD").strip()


def assert_unreadable(item: Item) -> None:
    """Check that `item` is held as unreadable, with valid text in each field."""
    assert item.date == "2026-01-15T08:00:00Z"
    assert (item.status, item.rule, item.text) == ("held", "unreadable-text", "")
    assert "UTF-8" in item.error
    assert item.title == "Menu for the caf�"
    assert item.people == f"Test Person <{OWNER}>"


def test_message_in_latin1_is_held_as_unreadable(tmp_path: Path) -> None:
    repo = init(tmp_path / "acme")
    git(repo, "config", "i18n.commitEncoding", "latin1")
    sha = commit_bytes(repo, "a.txt", "Menu for the café\n".encode("latin-1"))
    res = read(tmp_path)
    assert res.errors == []
    [item] = res.items
    assert item.ref == f"acme@{sha}"
    assert_unreadable(item)


def test_message_that_git_made_utf8_is_read(tmp_path: Path) -> None:
    # With no commit encoding setting, git makes the bytes UTF-8 at commit.
    repo = init(tmp_path / "acme")
    commit_bytes(repo, "a.txt", "Menu for the café\n".encode("latin-1"))
    [item] = read(tmp_path).items
    assert (item.status, item.text) == ("indexed", "Menu for the café\na.txt")


# 2026-01-15T10:00:00+02:00 as seconds since 1970 and a zone.
WHEN = f"{1768464 * 1000} +0200"


def write_commit(
    repo: Path,
    message: bytes,
    *,
    encoding: str = "",
    when: str = WHEN,
    author: bytes = f"Test Person <{OWNER}>".encode(),
    tree: str = "",
) -> str:
    """Write a commit object by hand on `main` of `repo`; return its hash.

    `encoding` goes into an `encoding` header when it is not empty. With no
    `tree`, the tree holds the file `a.txt`.
    """
    if not (repo / ".git").exists():
        init(repo)
    if not tree:
        (repo / "a.txt").write_text("x\n", encoding="utf-8")
        git(repo, "add", "-A")
        tree = git(repo, "write-tree").strip()
    who = author + f" {when}".encode()
    head = f"tree {tree}\n".encode() + b"author " + who + b"\ncommitter " + who
    head += b"\n"
    if encoding:
        head += f"encoding {encoding}\n".encode()
    note = repo.parent / f"{repo.name}-object.txt"
    note.write_bytes(head + b"\n" + message)
    args = ["hash-object", "-t", "commit", "-w", "--literally", str(note)]
    sha = git(repo, *args).strip()
    git(repo, "update-ref", "refs/heads/main", sha)
    return sha


def only_item(root: Path, *rules: HoldRule) -> Item:
    res = read(root, rules=rules)
    assert res.errors == []
    [item] = res.items
    return item


def test_commit_object_with_bytes_that_are_not_utf8_is_held(tmp_path: Path) -> None:
    message = "Menu for the café\n".encode("latin-1")
    sha = write_commit(tmp_path / "acme", message)
    item = only_item(tmp_path)
    assert item.ref == f"acme@{sha}"
    assert_unreadable(item)


def held_unreadable(item: Item) -> bool:
    return (item.status, item.rule, item.text) == ("held", "unreadable-text", "")


def test_utf16_message_with_a_utf16_header_is_held(tmp_path: Path) -> None:
    # The bytes decode as UTF-8, but with a NUL after each letter.
    message = "Salary review\n\nThe new amount is 4242\n".encode("utf-16-le")
    sha = write_commit(tmp_path / "acme", message, encoding="utf-16")
    item = only_item(tmp_path, PAY_BODY)
    assert item.ref == f"acme@{sha}"
    assert held_unreadable(item)
    assert item.date == "2026-01-15T08:00:00Z"


@pytest.mark.parametrize("encoding", ["latin1", "ISO-8859-1", "utf-16"])
def test_other_encoding_header_is_held_whatever_the_bytes(
    tmp_path: Path, encoding: str
) -> None:
    write_commit(tmp_path / "acme", b"Add the widget\n", encoding=encoding)
    assert held_unreadable(only_item(tmp_path))


def test_latin1_message_with_a_latin1_header_is_held(tmp_path: Path) -> None:
    message = "Menu for the café\n".encode("latin-1")
    write_commit(tmp_path / "acme", message, encoding="latin1")
    assert held_unreadable(only_item(tmp_path))


@pytest.mark.parametrize("encoding", ["UTF-8", "utf8", "Utf-8"])
def test_utf8_header_is_read(tmp_path: Path, encoding: str) -> None:
    write_commit(tmp_path / "acme", b"Add the widget\n", encoding=encoding)
    item = only_item(tmp_path)
    assert (item.status, item.text) == ("indexed", "Add the widget\na.txt")


def test_a_real_rule_still_wins_over_unreadable_text(tmp_path: Path) -> None:
    write_commit(tmp_path / "acme", b"Salary review\n", encoding="latin1")
    item = only_item(tmp_path, PAY_SUBJECT)
    assert (item.status, item.rule) == ("held", "pay")


@pytest.mark.parametrize(
    ("message", "rule"),
    [
        # The rule sees the raw message, past the NUL, so the real rule wins.
        (b"Add the widget\x00Salary 4242\n", "pay"),
        (b"Add the widget\n\nSal\x00ary 4242\n", "unreadable-text"),
        (b"Add the widget\x07\n", "unreadable-text"),
        (b"Add the widget\n\n\x1b[31m note\n", "unreadable-text"),
    ],
)
def test_utf8_message_with_a_control_byte_is_held(
    tmp_path: Path, message: bytes, rule: str
) -> None:
    write_commit(tmp_path / "acme", message)
    item = only_item(tmp_path, PAY_BODY)
    assert (item.status, item.rule, item.text) == ("held", rule, "")


@pytest.mark.parametrize(
    ("encoding", "zone"),
    [
        ("", "+9959"),
        ("", "+2400"),
        ("latin1", "+9959"),
        ("latin1", "+2400"),
        ("latin1", "-0060"),
    ],
)
def test_commit_with_a_bad_time_zone_is_one_error(
    tmp_path: Path, encoding: str, zone: str
) -> None:
    root = tmp_path / "root"
    acme(root)
    when = f"{17 * 10**8} {zone}"
    write_commit(root / "bad", b"Add a note\n", encoding=encoding, when=when)
    res = read(root)
    assert [p for p, _ in res.errors] == ["bad"]
    assert "not a whole commit record" in res.errors[0][1]
    assert res.skipped == ["bad"]
    assert {i.folder for i in res.items} == {"acme"}


# The digits 0 to 9 as fullwidth digits (U+FF10 to U+FF19).
FULLWIDTH = {ord(str(d)): chr(0xFF10 + d) for d in range(10)}


@pytest.mark.parametrize(
    "when",
    [
        "99999999999999999999 +0000",
        f"{'1' * 5000} +0000",
        f"{17 * 10**8}".translate(FULLWIDTH) + " +0000",
        f"{17 * 10**8}.5 +0000",
        f"-{17 * 10**8} +0000",
        " +0000",
    ],
    ids=["overflow", "very-long", "fullwidth-digits", "fraction", "negative", "none"],
)
def test_author_date_that_does_not_fit_is_one_error(tmp_path: Path, when: str) -> None:
    root = tmp_path / "root"
    acme(root)
    write_commit(root / "bad", b"Add a note\n", when=when)
    res = read(root)
    assert [p for p, _ in res.errors] == ["bad"]
    assert "not a whole commit record" in res.errors[0][1]
    assert res.skipped == ["bad"]
    assert {i.folder for i in res.items} == {"acme"}


def test_author_date_comes_from_the_commit_object(tmp_path: Path) -> None:
    # 2100-01-01T00:00:00Z as seconds since 1970.
    when = f"{41024448 * 100} -0130"
    write_commit(tmp_path / "acme", b"Add a note\n", when=when)
    assert only_item(tmp_path).date == "2100-01-01T00:00:00Z"


# The encoding header must be exactly a UTF-8 name: nothing more, no NUL.


@pytest.mark.parametrize(
    "encoding",
    ["UTF-8\x00x", "UTF-8 ", " utf8", "utf-8\t", "UTF-8\nencoding UTF-8", "UTF-８"],
    ids=["nul", "space-after", "space-before", "tab", "repeated", "fullwidth"],
)
def test_encoding_header_that_is_not_exactly_utf8_is_held(
    tmp_path: Path, encoding: str
) -> None:
    write_commit(tmp_path / "acme", b"Salary review\n", encoding=encoding)
    item = only_item(tmp_path)
    assert held_unreadable(item)
    assert item.title == "Salary review"


# Each field comes from raw bytes; the checks cover the author and the email.


@pytest.mark.parametrize(
    "author",
    [
        b"Test\tPerson <test.person@example.com>",
        b"Test\x01Person <test.person@example.com>",
        b"Test Person <test.person\x7f@example.com>",
        b"Test\xc2\x85Person <test.person@example.com>",
        b"Test\xe9Person <test.person@example.com>",
    ],
    ids=["tab", "soh", "del-in-email", "c1", "not-utf8"],
)
def test_author_with_a_control_character_or_bad_byte_is_held(
    tmp_path: Path, author: bytes
) -> None:
    write_commit(tmp_path / "acme", b"Add the widget\n", author=author)
    assert held_unreadable(only_item(tmp_path))


def test_author_name_is_read_as_its_bytes(tmp_path: Path) -> None:
    git(init(tmp_path / "acme"), "config", "i18n.commitEncoding", "latin1")
    author = "Tëst Person <test.person@example.com>".encode()
    write_commit(tmp_path / "acme", b"Add the widget\n", author=author)
    item = only_item(tmp_path)
    assert item.people == "Tëst Person <test.person@example.com>"
    assert item.status == "indexed"


def git_in(repo: Path, data: bytes, *args: str) -> str:
    """Run git in `repo` with `data` on stdin; return its output."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    done = subprocess.run(
        [GIT, "-C", str(repo), *args], input=data, capture_output=True, env=env
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.decode("utf-8")


def tree_of(repo: Path, *names: bytes) -> str:
    """Write a tree with one file for each name (raw bytes); return its hash."""
    blob = git_in(repo, b"x\n", "hash-object", "-w", "--stdin").strip()
    lines = b"".join(b"100644 blob " + blob.encode() + b"\t" + n + b"\0" for n in names)
    return git_in(repo, lines, "mktree", "-z").strip()


def name_commit(root: Path, *names: bytes, message: bytes = b"Add a file\n") -> str:
    """Commit a tree with the files `names` as the root commit of `root/acme`."""
    repo = root / "acme"
    if not (repo / ".git").exists():
        init(repo)
    return write_commit(repo, message, tree=tree_of(repo, *names))


PAY_NAME = HoldRule("pay", ("salary", "payslip"), ("subject", "body", "name"), False)


@pytest.mark.parametrize(
    "name",
    [
        b"x\tsalary.txt",
        b"\x01payslip.pdf",
        b"a\nsalary.txt",
        b"a\rsalary.txt",
        b"\xe9salary.txt",
        b"\xc2\x85payslip.pdf",
    ],
    ids=["tab", "soh", "newline", "cr", "not-utf8", "c1"],
)
def test_file_name_with_a_control_character_is_held(
    tmp_path: Path, name: bytes
) -> None:
    name_commit(tmp_path, name)
    item = only_item(tmp_path)
    assert held_unreadable(item)
    assert item.title == "Add a file"
    # A name rule sees the hold word in the raw name.
    item = only_item(tmp_path, PAY_NAME)
    assert (item.status, item.rule, item.text) == ("held", "pay", "")


@pytest.mark.parametrize(
    "name", ["salary.txt", "café salary.txt", "docs/annual salary 2026.txt"]
)
def test_file_name_rule_sees_the_raw_name(tmp_path: Path, name: str) -> None:
    repo = init(tmp_path / "acme")
    commit(repo, name, "Add a file")
    item = only_item(tmp_path, PAY_NAME)
    assert (item.status, item.rule, item.text) == ("held", "pay", "")


def test_file_name_with_spaces_and_letters_is_read_as_it_is(tmp_path: Path) -> None:
    repo = init(tmp_path / "acme")
    commit(repo, 'docs/café menu "v2".txt', "Add the menu")
    item = only_item(tmp_path)
    assert item.text == 'Add the menu\ndocs/café menu "v2".txt'


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("core.quotePath", "true"),
        ("diff.relative", "true"),
        ("log.showRoot", "false"),
        ("diff.noprefix", "true"),
        ("diff.mnemonicPrefix", "true"),
        ("diff.renames", "copies"),
        ("diff.ignoreSubmodules", "all"),
        ("log.diffMerges", "separate"),
        ("format.pretty", "oneline"),
        ("log.decorate", "full"),
        ("diff.orderFile", "/dev/null"),
    ],
)
def test_repo_config_does_not_change_the_file_names(
    tmp_path: Path, key: str, value: str
) -> None:
    repo = init(tmp_path / "acme")
    git(repo, "config", key, value)
    commit(repo, "docs/café menu.txt", "Add the menu")
    git(repo, "mv", "docs/café menu.txt", "docs/menu.txt")
    git(repo, "commit", "-q", "-m", "Move the menu")
    items = by_title(read(tmp_path))
    assert items["Add the menu"].text == "Add the menu\ndocs/café menu.txt"
    assert items["Move the menu"].text == (
        "Move the menu\ndocs/café menu.txt\ndocs/menu.txt"
    )


def test_root_commit_lists_its_files(tmp_path: Path) -> None:
    repo = init(tmp_path / "acme")
    git(repo, "config", "log.showRoot", "false")
    commit(repo, "a.txt", "First")
    assert only_item(tmp_path).text == "First\na.txt"


def test_merge_commit_has_no_file_names(tmp_path: Path) -> None:
    repo = init(tmp_path / "acme")
    git(repo, "config", "log.diffMerges", "separate")
    commit(repo, "a.txt", "First")
    git(repo, "switch", "-q", "-c", "side")
    commit(repo, "b.txt", "On side")
    git(repo, "switch", "-q", "main")
    commit(repo, "c.txt", "On main")
    git(repo, "merge", "-q", "--no-ff", "-m", "Merge side", "side")
    items = by_title(read(tmp_path))
    assert len(items) == 4
    assert items["Merge side"].text == "Merge side"


def test_message_from_the_commit_object_not_from_git_format(
    tmp_path: Path,
) -> None:
    # git's %B would stop at the NUL; the reader reads the whole message.
    write_commit(tmp_path / "acme", b"Add the widget\n\nSal\x00ary note\n")
    item = only_item(tmp_path)
    assert held_unreadable(item)
    assert item.title == "Add the widget"


def test_message_in_another_encoding_still_meets_the_rules(tmp_path: Path) -> None:
    repo = init(tmp_path / "acme")
    commit_bytes(repo, "a.txt", "Salary for the café\n".encode("latin-1"))
    [item] = read(tmp_path, rules=(PAY_SUBJECT,)).items
    assert (item.status, item.rule) == ("held", "pay")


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
    "GIT_ASKPASS": "/bin/false",
    "SSH_ASKPASS": "/bin/false",
}
PROTOCOLS = ("ext", "file", "ssh", "http", "https", "git")
SAFE_CONFIG = (
    "core.quotePath=false",
    "protocol.allow=never",
    *(f"protocol.{p}.allow=never" for p in PROTOCOLS),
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

Calls = list[tuple[list[str], dict[str, str]]]


def spy_on_git(monkeypatch: pytest.MonkeyPatch) -> Calls:
    """Record each git call of the reader, then run it."""
    calls: Calls = []
    real = subprocess.run

    def spy(args: list[str], **kw: Any) -> Any:
        calls.append((list(args), dict(kw["env"])))
        return real(args, **kw)

    monkeypatch.setattr("darzi.evidence.read_git.subprocess.run", spy)
    return calls


def logs(calls: Calls) -> Calls:
    return [c for c in calls if "log" in c[0]]


def test_git_runs_with_the_safe_env_and_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = acme(tmp_path)
    monkeypatch.setenv("GIT_DIR", "/elsewhere")
    calls = spy_on_git(monkeypatch)
    assert len(read(tmp_path).items) == 3
    assert all(env == SAFE_ENV for _, env in calls)
    assert [a[1:] for a, _ in calls if "--version" in a] == [["--version"]]
    [(args, _)] = logs(calls)
    assert args[0] == GIT
    pairs = {args[i + 1] for i, a in enumerate(args[:-1]) if a == "-c"}
    assert pairs == set(SAFE_CONFIG)
    assert args.index("log") > max(i for i, a in enumerate(args) if a == "-c")
    assert "--no-show-signature" in args
    assert "--encoding=UTF-8" in args
    assert "-C" not in args
    assert f"--git-dir={(repo / '.git').resolve()}" in args
    assert f"--work-tree={repo}" in args


def test_commit_object_is_read_with_the_safe_env_and_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init(tmp_path / "acme")
    git(repo, "config", "i18n.commitEncoding", "utf-16")
    sha = commit(repo, "a.txt", "Add the widget")
    calls = spy_on_git(monkeypatch)
    [item] = read(tmp_path).items
    assert item.title == "Add the widget"
    [(args, env)] = [c for c in calls if "cat-file" in c[0]]
    assert env == SAFE_ENV
    pairs = {args[i + 1] for i, a in enumerate(args[:-1]) if a == "-c"}
    assert pairs == set(SAFE_CONFIG)
    assert args[0] == GIT
    assert args[-2:] == ["cat-file", "--batch"]
    assert f"--git-dir={(repo / '.git').resolve()}" in args
    assert item.ref == f"acme@{sha}"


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


def partial_clone(tmp_path: Path) -> Path:
    """Return `<tmp>/archive/acme`: a partial clone of a local `file://` repo."""
    server = acme(tmp_path / "server")
    git(server, "config", "uploadpack.allowFilter", "true")
    archive = tmp_path / "archive"
    archive.mkdir()
    git(archive, "clone", "-q", "--filter=tree:0", "--no-checkout",
        f"file://{server}", "acme")  # fmt: skip
    return archive / "acme"


def test_promisor_repo_with_protocol_override_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The remote is an ext:: command that would make a marker file."""
    repo = partial_clone(tmp_path)
    marker = tmp_path / "ran"
    git(repo, "config", "remote.origin.url", f"ext::/usr/bin/touch {marker}")
    git(repo, "config", "protocol.ext.allow", "always")
    calls = spy_on_git(monkeypatch)
    res = read(tmp_path / "archive")
    assert not marker.exists()
    assert res.items == []
    assert len(res.errors) == 1 and res.errors[0][0] == "acme"
    assert "partial clone" in res.errors[0][1]
    assert logs(calls) == []


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("remote.origin.promisor", "true"),
        ("remote.origin.partialclonefilter", "blob:none"),
        ("extensions.partialClone", "origin"),
    ],
)
def test_each_promisor_key_is_refused(tmp_path: Path, key: str, value: str) -> None:
    repo = acme(tmp_path)
    git(repo, "config", key, value)
    res = read(tmp_path)
    assert res.items == []
    assert len(res.errors) == 1 and "partial clone" in res.errors[0][1]


def test_config_include_is_refused(tmp_path: Path) -> None:
    repo = acme(tmp_path)
    git(repo, "config", "include.path", str(tmp_path / "elsewhere.cfg"))
    res = read(tmp_path)
    assert res.items == []
    assert len(res.errors) == 1 and "include" in res.errors[0][1]


def test_commondir_outside_the_source_is_one_error(tmp_path: Path) -> None:
    real = acme(tmp_path / "outside")
    archive = tmp_path / "archive"
    acme(archive)
    git(real, "worktree", "add", "-q", str(archive / "side"))
    res = read(archive)
    # The gitdir of `side` is in `outside`; make one whose gitdir is inside.
    assert sorted(w for w, _ in res.errors) == ["side"]
    inner = archive / "inner"
    gitdir = archive / "acme" / ".git" / "worktrees" / "inner"
    gitdir.mkdir(parents=True)
    (gitdir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (gitdir / "commondir").write_text(f"{real / '.git'}\n", encoding="utf-8")
    (gitdir / "gitdir").write_text(f"{inner / '.git'}\n", encoding="utf-8")
    inner.mkdir()
    (inner / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    res = read(archive)
    errors = dict(res.errors)
    assert "inner" in errors
    assert "The commondir is outside" in errors["inner"]
    assert {i.folder for i in res.items} == {"acme"}


def test_alternates_outside_the_source_is_one_error(tmp_path: Path) -> None:
    real = acme(tmp_path / "outside")
    archive = tmp_path / "archive"
    repo = acme(archive)
    info = repo / ".git" / "objects" / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "alternates").write_text(
        f"# a comment\n{real / '.git' / 'objects'}\n", encoding="utf-8"
    )
    res = read(archive)
    assert res.items == []
    assert len(res.errors) == 1 and "outside" in res.errors[0][1]


def test_alternates_inside_the_source_is_read(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    repo = acme(archive)
    other = init(archive / "other")
    info = other / ".git" / "objects" / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "alternates").write_text(f"{repo / '.git' / 'objects'}\n", encoding="utf-8")
    res = read(archive)
    assert res.errors == []
    assert len(res.items) == 3


@pytest.mark.parametrize("part", ["objects", "refs"])
def test_linked_objects_or_refs_outside_is_one_error(tmp_path: Path, part: str) -> None:
    real = acme(tmp_path / "outside")
    archive = tmp_path / "archive"
    repo = acme(archive)
    target = repo / ".git" / part
    moved = tmp_path / "moved"
    target.rename(moved)
    target.symlink_to(real / ".git" / part if part == "refs" else moved)
    bad_link(read(archive), part)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("gitdir: {inside}\n../../outside/.git\n", "second line"),
        ("gitdir: {inside}\rx", "second line"),
        ("gitdir: {inside}\x07", "control character"),
        ("gitdir: {inside}\tx", "control character"),
        ("gitdir:{inside}\n", "does not start with"),
        (" gitdir: {inside}\n", "does not start with"),
        ("gitdir: \n", "is empty"),
        ("gitdir: {inside} \n", "white space at the start or the end"),
        ("gitdir: {inside}x　y\n", "white space that is not ASCII"),
    ],
)
def test_odd_gitdir_file_is_one_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, reason: str
) -> None:
    archive = tmp_path / "archive"
    repo = acme(archive)
    (archive / "odd").mkdir()
    inside = repo / ".git"
    (archive / "odd" / ".git").write_text(
        text.replace("{inside}", str(inside)), encoding="utf-8", newline=""
    )
    calls = spy_on_git(monkeypatch)
    res = read(archive)
    assert len(res.items) == 3
    assert [w for w, _ in res.errors] == ["odd"]
    assert reason in res.errors[0][1]
    assert len(logs(calls)) == 1


@pytest.mark.parametrize("end", ["\n", "\r\n", "\n\n", ""])
def test_gitdir_file_with_trailing_newlines_is_read(tmp_path: Path, end: str) -> None:
    archive = tmp_path / "archive"
    repo = acme(archive)
    (archive / "same").mkdir()
    (archive / "same" / ".git").write_text(
        f"gitdir: {repo / '.git'}{end}", encoding="utf-8", newline=""
    )
    res = read(archive)
    assert res.errors == []
    assert {i.folder for i in res.items} == {"acme", "same"}


def test_gitdir_file_with_trailing_space_is_one_error(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    repo = acme(archive)
    (archive / "same").mkdir()
    (archive / "same" / ".git").write_text(
        f"gitdir: {repo / '.git'}  \n", encoding="utf-8"
    )
    res = read(archive)
    assert len(res.items) == 3
    assert [w for w, _ in res.errors] == ["same"]
    assert "white space at the start or the end" in res.errors[0][1]


def bad_link(res: ReadResult, where: str) -> None:
    """Assert that `res` has one error: a link in the git dir, at `where`."""
    assert res.items == []
    assert len(res.errors) == 1
    assert f"has a link: {where}" in res.errors[0][1]


def test_symlinked_head_is_one_error(tmp_path: Path) -> None:
    repo = acme(tmp_path)
    head = repo / ".git" / "HEAD"
    head.rename(repo / ".git" / "HEAD.real")
    head.symlink_to("HEAD.real")
    bad_link(read(tmp_path), "HEAD")


def test_symlinked_packed_refs_is_one_error(tmp_path: Path) -> None:
    repo = acme(tmp_path)
    git(repo, "pack-refs", "--all")
    packed = repo / ".git" / "packed-refs"
    packed.rename(repo / ".git" / "packed-refs.real")
    packed.symlink_to("packed-refs.real")
    bad_link(read(tmp_path), "packed-refs")


def test_symlink_deep_under_objects_is_one_error(tmp_path: Path) -> None:
    repo = acme(tmp_path)
    deep = repo / ".git" / "objects" / "ab" / "cd"
    deep.mkdir(parents=True)
    (deep / "x").symlink_to(repo / ".git" / "HEAD")
    bad_link(read(tmp_path), "objects/ab/cd/x")


def test_symlink_in_the_commondir_is_one_error(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    repo = acme(archive)
    git(repo, "worktree", "add", "-q", str(archive / "side"))
    (repo / ".git" / "shallow").symlink_to(repo / ".git" / "HEAD")
    res = read(archive, "side")
    bad_link(res, "shallow")


def side_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """Return the archive and the git dir of its worktree `side` of `acme`."""
    archive = tmp_path / "archive"
    repo = acme(archive)
    git(repo, "worktree", "add", "-q", str(archive / "side"))
    return archive, repo / ".git" / "worktrees" / "side"


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("../.. \n", "white space at the start or the end"),
        (" ../..\n", "white space at the start or the end"),
        ("../.. \n", "white space at the start or the end"),
        ("../ ..\n", "white space that is not ASCII"),
        ("../..\n../..\n", "second line or a control character"),
        ("../..\t\n", "second line or a control character"),
        ("\n", "is empty"),
    ],
)
def test_odd_commondir_file_is_one_error(
    tmp_path: Path, text: str, reason: str
) -> None:
    archive, gitdir = side_worktree(tmp_path)
    (gitdir / "commondir").write_text(text, encoding="utf-8", newline="")
    res = read(archive, "side")
    assert res.items == []
    assert len(res.errors) == 1
    assert "The commondir file" in res.errors[0][1]
    assert reason in res.errors[0][1]


@pytest.mark.parametrize("end", ["\n", "\r\n", ""])
def test_commondir_with_trailing_newline_is_read(tmp_path: Path, end: str) -> None:
    archive, gitdir = side_worktree(tmp_path)
    (gitdir / "commondir").write_text(f"../..{end}", encoding="utf-8", newline="")
    res = read(archive, "side")
    assert res.errors == []
    assert len(res.items) == 3


def alternates(tmp_path: Path, text: str) -> ReadResult:
    """Read an archive whose repo `other` has the alternates `text`.

    `{objects}` in `text` is the objects folder of the repo `acme`.
    """
    archive = tmp_path / "archive"
    repo = acme(archive)
    other = init(archive / "other")
    info = other / ".git" / "objects" / "info"
    info.mkdir(parents=True, exist_ok=True)
    line = text.replace("{objects}", str(repo / ".git" / "objects"))
    (info / "alternates").write_text(line, encoding="utf-8", newline="")
    # `other` has no objects of its own: its branch names a commit of `acme`.
    head = git(repo, "rev-parse", "HEAD")
    (other / ".git" / "refs" / "heads" / "main").write_text(head, encoding="utf-8")
    return read(archive, "other")


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("{objects} \n", "white space at the start or the end"),
        (" {objects}\n", "white space at the start or the end"),
        ("{objects}\r\n", "control character"),
        ("{objects}\n\n", "empty line"),
        ("\n{objects}\n", "empty line"),
        ('"{objects}"\n', "quote"),
    ],
)
def test_odd_alternates_line_is_one_error(
    tmp_path: Path, text: str, reason: str
) -> None:
    res = alternates(tmp_path, text)
    assert res.items == []
    assert len(res.errors) == 1
    assert "An alternates file" in res.errors[0][1]
    assert reason in res.errors[0][1]


@pytest.mark.parametrize("end", ["\n", ""])
def test_alternates_with_one_trailing_newline_is_read(tmp_path: Path, end: str) -> None:
    res = alternates(tmp_path, "{objects}" + end)
    assert res.errors == []
    assert len(res.items) == 3


def fake_git(tmp_path: Path, version: str) -> tuple[Path, Path]:
    """Return a fake git that prints `version` and logs its arguments."""
    calls = tmp_path / "calls.txt"
    fake = tmp_path / "fake-git"
    fake.write_text(
        f'#!/bin/sh\necho "$@" >> "{calls}"\necho "git version {version}"\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return fake, calls


@pytest.mark.parametrize("version", ["2.43.9", "1.9.0", "2.4.100", "unknown"])
def test_old_git_reads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    acme(tmp_path / "archive")
    fake, calls = fake_git(tmp_path, version)
    monkeypatch.setattr("darzi.evidence.read_git.GIT", str(fake))
    res = read(tmp_path / "archive")
    assert res.items == []
    assert len(res.errors) == 1 and "2.44" in res.errors[0][1]
    assert calls.read_text(encoding="utf-8").splitlines() == ["--version"]


def test_git_2_44_is_enough(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    acme(tmp_path / "archive")
    fake, calls = fake_git(tmp_path, "2.44.0 (Test)")
    monkeypatch.setattr("darzi.evidence.read_git.GIT", str(fake))
    read(tmp_path / "archive")
    assert len(calls.read_text(encoding="utf-8").splitlines()) > 1
