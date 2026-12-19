"""Tests of the `facts evidence` commands (docs/SPEC.md section 16, E-6).

Each test builds a synthetic data root, a synthetic Apple Mail tree and an
index file in `tmp_path`, outside every git repo.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml

from darzi.cli import main
from darzi.evidence import read_files as read_files_module
from darzi.evidence import read_git as read_git_module
from darzi.evidence.read_git import GIT
from tests.test_evidence_files import docx_bytes
from tests.test_evidence_files import put as files_put
from tests.test_evidence_git import acme, commit, git, init, record
from tests.test_evidence_mail import emlx, message, put

INBOX = "Acme.mbox/INBOX.mbox"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """Return a data root with one mail source and one hold rule."""
    data = tmp_path / "root"
    data.mkdir()
    (data / "master.yaml").write_text("{}\n", encoding="utf-8")
    (tmp_path / "mail").mkdir()
    (data / "facts.toml").write_text(
        "[evidence]\n"
        f"index = '{tmp_path / 'store' / 'evidence.db'}'\n\n"
        "[[evidence.source]]\n"
        'id = "mail-test"\n'
        'kind = "mail"\n'
        f"path = '{tmp_path / 'mail'}'\n"
        f'include = ["{INBOX}"]\n'
        'owner_addresses = ["test.person@example.com"]\n\n'
        "[[evidence.hold]]\n"
        'rule = "pay"\n'
        'words = ["salary", "payslip"]\n'
        'fields = ["subject", "body"]\n',
        encoding="utf-8",
    )
    return data


def mail_root(root: Path) -> Path:
    return root.parent / "mail"


def add_mail(root: Path, n: int, **fields: str) -> None:
    raw = message(msgid=f"<m{n}@example.com>", **fields)
    put(mail_root(root), INBOX, f"{n}.emlx", emlx(raw))


def add_pay(root: Path, count: int) -> None:
    for n in range(1, count + 1):
        add_mail(
            root,
            100 + n,
            subject=f"Payslip month {n}",
            date=f"Thu, {n:02d} Jan 2026 10:00:00 +0000",
            body="Your salary statement.",
        )


def run(root: Path, *args: str) -> int:
    return main(["evidence", *args, "--repo", str(root)])


def found(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    """Return the items of the `search --json` output; check its envelope."""
    data = json.loads(capsys.readouterr().out)
    assert data["schema_version"] == 1
    assert data["command"] == "evidence search"
    return data["items"]


def add_hold(root: Path, rule: str, word: str) -> None:
    """Add a hold rule on the body to facts.toml of `root`."""
    toml = root / "facts.toml"
    text = toml.read_text(encoding="utf-8")
    toml.write_text(
        f'{text}\n[[evidence.hold]]\nrule = "{rule}"\n'
        f'words = ["{word}"]\nfields = ["body"]\n',
        encoding="utf-8",
    )


def test_index_then_search_end_to_end(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1)
    assert run(root, "index", "mail-test") == 0
    out = capsys.readouterr().out
    assert "indexed 1, held 0, metadata 0, dropped 0, errors 0" in out
    assert run(root, "search", "pgwidget") == 0
    out = capsys.readouterr().out
    assert "2026-01-15" in out
    assert "mail-test" in out
    assert "Install flow" in out
    assert "team@example.com" in out
    assert "m1@example.com" in out
    assert "The pgwidget install flow is ready." in out


def test_held_groups_with_examples(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1)
    add_pay(root, 3)
    assert run(root, "index", "mail-test") == 0
    assert "indexed 1, held 3," in capsys.readouterr().out
    assert run(root, "held") == 0
    out = capsys.readouterr().out
    assert "mail-test" in out
    assert "pay  3" in out
    assert "2026-01-01" in out
    assert "2026-01-03" in out
    for n in (1, 2, 3):
        assert f"Payslip month {n}" in out
    assert "Install flow" not in out


def test_held_shows_at_most_five_examples(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pay(root, 7)
    run(root, "index", "mail-test")
    capsys.readouterr()
    assert run(root, "held", "--source", "mail-test") == 0
    out = capsys.readouterr().out
    assert "pay  7" in out
    assert out.count("Payslip month") == 5


def test_held_with_no_held_rows(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    add_mail(root, 1)
    run(root, "index", "mail-test")
    capsys.readouterr()
    assert run(root, "held") == 0
    assert "No held items." in capsys.readouterr().out


def test_decide_then_reindex_reads_text(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pay(root, 1)
    run(root, "index", "mail-test")
    assert "held 1," in capsys.readouterr().out
    assert run(root, "search", "salary") == 0
    assert "Payslip" not in capsys.readouterr().out
    assert run(root, "decide", "mail-test", "pay", "read") == 0
    decisions = yaml.safe_load((root / "evidence-decisions.yaml").read_text())
    assert decisions == [
        {"action": "read", "ref": "*", "rule": "pay", "source": "mail-test"}
    ]
    assert run(root, "index", "mail-test") == 0
    assert "indexed 1, held 0," in capsys.readouterr().out
    assert run(root, "search", "salary") == 0
    out = capsys.readouterr().out
    assert "Payslip month 1" in out
    assert "Your salary statement." in out


def test_decide_replaces_a_decision_with_the_same_key(root: Path) -> None:
    assert run(root, "decide", "mail-test", "pay", "read", "--ref", "m1") == 0
    assert run(root, "decide", "mail-test", "pay", "drop", "--ref", "m1") == 0
    decisions = yaml.safe_load((root / "evidence-decisions.yaml").read_text())
    assert decisions == [
        {"action": "drop", "ref": "m1", "rule": "pay", "source": "mail-test"}
    ]


def test_decide_metadata_and_drop_counts(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1)
    add_pay(root, 3)
    run(root, "decide", "mail-test", "pay", "drop")
    run(root, "decide", "mail-test", "pay", "metadata", "--ref", "m102@example.com")
    capsys.readouterr()
    assert run(root, "index", "mail-test") == 0
    out = capsys.readouterr().out
    assert "indexed 1, held 0, metadata 1, dropped 2, errors 0" in out


def test_decide_unknown_rule_exit_2(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(root, "decide", "mail-test", "nope", "read") == 2
    assert "rule nope" in capsys.readouterr().err
    assert not (root / "evidence-decisions.yaml").exists()


def test_decide_unknown_source_exit_2(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(root, "decide", "nope", "pay", "read") == 2
    assert "source nope" in capsys.readouterr().err


def test_decide_unknown_action_exit_2(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(root, "decide", "mail-test", "pay", "keep") == 2
    assert "read, metadata or drop" in capsys.readouterr().err


def test_index_unknown_source_exit_2(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(root, "index", "nope") == 2
    assert "source nope" in capsys.readouterr().err


def test_index_counts_each_error_once_and_exits_1(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1)
    put(mail_root(root), INBOX, "9.emlx", b"not a mail file")
    assert run(root, "index", "mail-test") == 1
    captured = capsys.readouterr()
    assert "indexed 1, held 0, metadata 0, dropped 0, errors 1" in captured.out
    assert "9.emlx" in captured.err


def test_index_inside_git_repo_exit_2(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "store" / ".git").mkdir(parents=True)
    assert run(root, "index", "mail-test") == 2
    assert "outside every git repo" in capsys.readouterr().err


def test_index_missing_source_folder_keeps_the_old_rows(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1)
    assert run(root, "index", "mail-test") == 0
    mail_root(root).rename(tmp_path / "moved")
    capsys.readouterr()
    assert run(root, "index", "mail-test") == 1
    captured = capsys.readouterr()
    assert "does not exist" in captured.err
    assert "The old rows stay" in captured.out
    assert run(root, "search", "pgwidget", "--json") == 0
    assert [r["ref"] for r in found(capsys)] == ["m1@example.com"]


def test_kept_rows_are_checked_against_a_new_hold_rule(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1)
    assert run(root, "index", "mail-test") == 0
    mail_root(root).rename(tmp_path / "moved")
    add_hold(root, "widgets", "pgwidget")
    capsys.readouterr()
    assert run(root, "index", "mail-test") == 1
    capsys.readouterr()
    assert run(root, "search", "pgwidget", "--json") == 0
    assert found(capsys) == []
    assert run(root, "search", "Install", "--json") == 0
    assert found(capsys) == []
    assert run(root, "held") == 0
    assert "- Install flow  ref: m1@example.com" in capsys.readouterr().out


def test_kept_rows_follow_a_new_drop_decision(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1)
    add_pay(root, 1)
    assert run(root, "index", "mail-test") == 0
    mail_root(root).rename(tmp_path / "moved")
    assert run(root, "decide", "mail-test", "pay", "drop") == 0
    capsys.readouterr()
    assert run(root, "index", "mail-test") == 1
    capsys.readouterr()
    assert run(root, "held") == 0
    assert "No held items." in capsys.readouterr().out
    assert run(root, "search", "Payslip OR Install", "--json") == 0
    assert [r["ref"] for r in found(capsys)] == ["m1@example.com"]


def set_before(root: Path, value: str) -> None:
    """Add `before = value` to the mail source in facts.toml of `root`."""
    toml = root / "facts.toml"
    text = toml.read_text(encoding="utf-8")
    line = 'owner_addresses = ["test.person@example.com"]\n'
    assert line in text
    toml.write_text(text.replace(line, f"{line}before = {value}\n"), "utf-8")


def add_dated(root: Path) -> None:
    """Add four mails: before the cut, on it, after it, and with no Date."""
    add_mail(root, 1, date="Tue, 31 Dec 2019 10:00:00 +0000")
    add_mail(root, 2, date="Wed, 01 Jan 2020 10:00:00 +0000")
    add_mail(root, 3, date="Tue, 31 Dec 2019 20:00:00 -0500")
    raw = message(msgid="<m4@example.com>", date=None)
    put(mail_root(root), INBOX, "4.emlx", emlx(raw))


def test_index_with_before_prints_the_two_new_counts(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_dated(root)
    set_before(root, "2020-01-01")
    assert run(root, "index", "mail-test") == 0
    out = capsys.readouterr().out
    assert (
        "mail-test: indexed 1, held 0, metadata 0, dropped 0, "
        "skipped by date 2, undated 1, errors 0.\n"
    ) in out
    assert run(root, "search", "Install", "--json") == 0
    assert [r["ref"] for r in found(capsys)] == ["m1@example.com"]


def test_index_with_before_gives_the_same_rows_on_a_second_run(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_dated(root)
    set_before(root, '"2020-01-01"')
    assert run(root, "index", "mail-test") == 0
    capsys.readouterr()
    assert run(root, "search", "Install", "--json") == 0
    first = found(capsys)
    assert run(root, "index", "mail-test") == 0
    assert "skipped by date 2, undated 1," in capsys.readouterr().out
    assert run(root, "search", "Install", "--json") == 0
    assert found(capsys) == first


def test_index_without_before_changes_nothing(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_dated(root)
    assert run(root, "index", "mail-test") == 0
    out = capsys.readouterr().out
    assert "mail-test: indexed 4, held 0, metadata 0, dropped 0, errors 0.\n" in out
    assert "skipped by date" not in out and "undated" not in out
    assert run(root, "search", "Install", "--json") == 0
    refs = sorted(r["ref"] for r in found(capsys))
    assert refs == [f"m{n}@example.com" for n in (1, 2, 3, 4)]


def test_before_cuts_the_old_rows_of_a_failed_run(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_dated(root)
    assert run(root, "index", "mail-test") == 0
    mail_root(root).rename(tmp_path / "moved")
    set_before(root, "2020-01-01")
    capsys.readouterr()
    assert run(root, "index", "mail-test") == 1
    assert capsys.readouterr().out == (
        "mail-test: not indexed. The old rows stay, checked again against the "
        "hold rules and decisions: cut by date 3, dropped 0. errors 1.\n"
    )
    assert run(root, "search", "Install", "--json") == 0
    assert [r["ref"] for r in found(capsys)] == ["m1@example.com"]


def test_before_cuts_an_old_row_whose_date_is_not_in_the_reader_form(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for n in (1, 2, 3):
        add_mail(root, n, date="Tue, 10 Dec 2019 10:00:00 +0000")
    assert run(root, "index", "mail-test") == 0
    with sqlite3.connect(tmp_path / "store" / "evidence.db") as conn:
        for ref, stored in (
            ("m1@example.com", "2019-12-31garbage"),
            ("m2@example.com", "2019-12-31T23:00:00-05:00"),
        ):
            conn.execute("UPDATE items SET date = ? WHERE ref = ?", (stored, ref))
    conn.close()
    mail_root(root).rename(tmp_path / "moved")
    set_before(root, "2020-01-01")
    capsys.readouterr()
    assert run(root, "index", "mail-test") == 1
    assert "cut by date 2, dropped 0." in capsys.readouterr().out
    assert run(root, "search", "Install", "--json") == 0
    rows = found(capsys)
    assert [(r["ref"], r["date"]) for r in rows] == [
        ("m3@example.com", "2019-12-10T10:00:00Z")
    ]


def test_without_before_the_failure_line_is_unchanged(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_dated(root)
    assert run(root, "index", "mail-test") == 0
    mail_root(root).rename(tmp_path / "moved")
    capsys.readouterr()
    assert run(root, "index", "mail-test") == 1
    assert capsys.readouterr().out == (
        "mail-test: not indexed. The old rows stay, checked again against the "
        "hold rules and decisions: dropped 0. errors 1.\n"
    )


def test_before_on_a_git_source_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = git_root(tmp_path)
    toml = data / "facts.toml"
    toml.write_text(toml.read_text("utf-8") + "before = 2020-01-01\n", "utf-8")
    assert run(data, "index", "git-test") == 2
    assert "before is only for a mail source" in capsys.readouterr().err


def test_an_invalid_before_is_exit_2(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    set_before(root, "2020-01-01T10:00:00")
    assert run(root, "index", "mail-test") == 2
    err = capsys.readouterr().err
    assert "YYYY-MM-DD" in err
    assert "Write a date such as 2020-01-01." in err
    assert "Fix the before." not in err


def test_decide_accepts_the_text_too_long_rule(root: Path) -> None:
    assert run(root, "decide", "mail-test", "text-too-long", "read") == 0


def test_decide_accepts_the_unreadable_text_rule(root: Path) -> None:
    assert run(root, "decide", "mail-test", "unreadable-text", "read") == 0


def git_root(tmp_path: Path) -> Path:
    """Return a data root with one git source of two repos."""
    data = tmp_path / "groot"
    data.mkdir()
    (data / "master.yaml").write_text("{}\n", encoding="utf-8")
    (data / "facts.toml").write_text(
        "[evidence]\n"
        f"index = '{tmp_path / 'store' / 'evidence.db'}'\n\n"
        "[[evidence.source]]\n"
        'id = "git-test"\n'
        'kind = "git"\n'
        f"path = '{tmp_path / 'repos'}'\n"
        'include = ["*"]\n',
        encoding="utf-8",
    )
    return data


@pytest.mark.skipif(not Path(GIT).exists(), reason=f"no {GIT}")
def test_index_refused_repo_keeps_its_old_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = git_root(tmp_path)
    acme(tmp_path / "repos")
    other = init(tmp_path / "repos" / "other")
    commit(other, "a.txt", "First pgwidget change")
    assert run(data, "index", "git-test") == 0
    config = tmp_path / "repos" / "acme" / ".git" / "config"
    with config.open("a", encoding="utf-8") as f:
        f.write("[include]\n\tpath = elsewhere\n")
    commit(other, "b.txt", "Second pgwidget change")
    capsys.readouterr()
    assert run(data, "index", "git-test") == 1
    captured = capsys.readouterr()
    assert "include" in captured.err
    assert "acme" in captured.out
    assert run(data, "search", "widget OR typo OR install", "--json") == 0
    titles = {r["title"] for r in found(capsys)}
    assert {"Add the widget", "Fix a typo", "Write the install notes"} <= titles
    assert run(data, "search", "pgwidget", "--json") == 0
    titles = {r["title"] for r in found(capsys)}
    assert titles == {"First pgwidget change", "Second pgwidget change"}


@pytest.mark.skipif(not Path(GIT).exists(), reason=f"no {GIT}")
def test_index_repo_with_a_broken_record_keeps_its_old_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    data = git_root(tmp_path)
    acme(tmp_path / "repos")
    assert run(data, "index", "git-test") == 0

    def short_hash(gitdir: Path, repo: Path) -> str:
        return record(sha="abc1234")

    monkeypatch.setattr(read_git_module, "_log", short_hash)
    capsys.readouterr()
    assert run(data, "index", "git-test") == 1
    assert "not a whole commit record" in capsys.readouterr().err
    assert run(data, "search", "widget OR typo OR install", "--json") == 0
    rows = found(capsys)
    assert {r["title"] for r in rows} == {
        "Add the widget",
        "Fix a typo",
        "Write the install notes",
    }
    assert all(len(r["ref"]) == len("acme@") + 40 for r in rows)


@pytest.mark.skipif(not Path(GIT).exists(), reason=f"no {GIT}")
@pytest.mark.parametrize("key", ["i18n.logOutputEncoding", "i18n.commitEncoding"])
@pytest.mark.parametrize("fields", ['["subject", "body"]', '["subject"]'])
def test_index_repo_with_another_log_encoding_holds_pay_commits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], key: str, fields: str
) -> None:
    data = git_root(tmp_path)
    toml = data / "facts.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8")
        + f'\n[[evidence.hold]]\nrule = "pay"\nwords = ["salary"]\nfields = {fields}\n',
        encoding="utf-8",
    )
    repo = init(tmp_path / "repos" / "acme")
    git(repo, "config", key, "utf-16")
    first = commit(repo, "a.txt", "Salary review\n\nThe new amount is 4242")
    second = commit(repo, "b.txt", "Add the widget")
    assert run(data, "index", "git-test") == 0
    # A commit that names utf-16 in its header is held, whatever its bytes.
    other = key == "i18n.commitEncoding"
    counts = "indexed 0, held 2," if other else "indexed 1, held 1,"
    assert counts in capsys.readouterr().out
    assert run(data, "search", "4242", "--json") == 0
    assert found(capsys) == []
    assert run(data, "held") == 0
    out = capsys.readouterr().out
    assert f"acme@{first}" in out and "Salary review" in out
    assert run(data, "search", "widget", "--json") == 0
    # A held row is not found by its title.
    rows = found(capsys)
    expected = [] if other else [(f"acme@{second}", "indexed")]
    assert [(r["ref"], r["status"]) for r in rows] == expected


QUOKKA = ("Quokka Example", "quokka@example.com")


def add_pay_rule(data: Path, fields: str) -> None:
    """Add the hold rule `pay` (word "salary") on `fields` to facts.toml."""
    toml = data / "facts.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8")
        + f'\n[[evidence.hold]]\nrule = "pay"\nwords = ["salary"]\nfields = {fields}\n',
        encoding="utf-8",
    )


def test_held_mail_is_not_found_by_its_title_or_people(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1)
    add_mail(
        root,
        5,
        subject="Zebranote review",
        sender=f"{QUOKKA[0]} <{QUOKKA[1]}>",
        body="Your salary statement.",
    )
    assert run(root, "index", "mail-test") == 0
    assert "indexed 1, held 1," in capsys.readouterr().out
    for word in ("Zebranote", "Quokka"):
        assert run(root, "search", word, "--json") == 0
        assert found(capsys) == []
    assert run(root, "held") == 0
    assert "- Zebranote review  ref: m5@example.com" in capsys.readouterr().out


def test_read_decision_makes_the_title_searchable_and_a_hold_removes_it(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(
        root,
        5,
        subject="Zebranote review",
        sender=f"{QUOKKA[0]} <{QUOKKA[1]}>",
        body="Your salary statement.",
    )
    run(root, "index", "mail-test")
    assert (
        run(root, "decide", "mail-test", "pay", "read", "--ref", "m5@example.com") == 0
    )
    assert run(root, "index", "mail-test") == 0
    capsys.readouterr()
    for word in ("Zebranote", "Quokka"):
        assert run(root, "search", word, "--json") == 0
        assert [(r["ref"], r["status"]) for r in found(capsys)] == [
            ("m5@example.com", "indexed")
        ]
    # The owner takes the decision back: the row is held again.
    (root / "evidence-decisions.yaml").write_text("[]\n", encoding="utf-8")
    assert run(root, "index", "mail-test") == 0
    assert "held 1," in capsys.readouterr().out
    for word in ("Zebranote", "Quokka"):
        assert run(root, "search", word, "--json") == 0
        assert found(capsys) == []


@pytest.mark.skipif(not Path(GIT).exists(), reason=f"no {GIT}")
def test_held_commit_is_not_found_by_its_title_or_people(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = git_root(tmp_path)
    add_pay_rule(data, '["subject", "body"]')
    repo = init(tmp_path / "repos" / "acme")
    held = commit(repo, "notes.txt", "Zebranote salary notes", author=QUOKKA)
    commit(repo, "a.txt", "Add the widget")
    assert run(data, "index", "git-test") == 0
    assert "indexed 1, held 1," in capsys.readouterr().out
    for word in ("Zebranote", "Quokka", "salary"):
        assert run(data, "search", word, "--json") == 0
        assert found(capsys) == []
    assert run(data, "held") == 0
    assert f"- Zebranote salary notes  ref: acme@{held}" in capsys.readouterr().out


def files_root(tmp_path: Path) -> Path:
    """Return a data root with one files source on `<tmp_path>/tree/work`."""
    data = tmp_path / "froot"
    data.mkdir()
    (data / "master.yaml").write_text("{}\n", encoding="utf-8")
    (data / "facts.toml").write_text(
        "[evidence]\n"
        f"index = '{tmp_path / 'store' / 'evidence.db'}'\n\n"
        "[[evidence.source]]\n"
        'id = "files-test"\n'
        'kind = "files"\n'
        f"path = '{tmp_path / 'tree'}'\n"
        'include = ["work"]\n',
        encoding="utf-8",
    )
    add_pay_rule(data, '["body"]')
    return data


def test_held_files_are_not_found_by_their_title_or_people(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    data = files_root(tmp_path)
    tree = tmp_path / "tree"
    monkeypatch.setattr(read_files_module, "HOLD_TEXT_LIMIT", 100)
    # Held by the rule pay, by unreadable-text and by text-too-long.
    files_put(tree, "work/zebranote.docx", docx_bytes("Your salary", author=QUOKKA[0]))
    files_put(tree, "work/yaknote.txt", b"Acme\x00notes")
    files_put(tree, "work/gnunote.txt", b"a" * 101)
    files_put(tree, "work/plain.txt", b"Acme notes")
    assert run(data, "index", "files-test") == 0
    assert "indexed 1, held 3," in capsys.readouterr().out
    for word in ("zebranote", "Quokka", "yaknote", "gnunote"):
        assert run(data, "search", word, "--json") == 0
        assert found(capsys) == []
    assert run(data, "held") == 0
    out = capsys.readouterr().out
    assert "pay  1" in out and "unreadable-text  1" in out
    assert "text-too-long  1" in out
    for name in ("zebranote.docx", "yaknote.txt", "gnunote.txt"):
        assert f"- {name}  ref: work/{name}" in out


def test_held_shows_the_ref_of_each_example(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pay(root, 1)
    run(root, "index", "mail-test")
    capsys.readouterr()
    assert run(root, "held") == 0
    out = capsys.readouterr().out
    assert "- Payslip month 1  ref: m101@example.com" in out


def test_search_filters_and_json(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1, date="Thu, 15 Jan 2026 10:00:00 +0000")
    add_mail(root, 2, date="Sun, 15 Mar 2026 10:00:00 +0000", body="pgwidget " * 60)
    run(root, "index", "mail-test")
    capsys.readouterr()
    assert run(root, "search", "pgwidget", "--from", "2026-02", "--json") == 0
    rows = found(capsys)
    assert [r["ref"] for r in rows] == ["m2@example.com"]
    assert len(rows[0]["text"]) == 200
    assert rows[0]["source"] == "mail-test"
    assert run(root, "search", "pgwidget", "--to", "2026-01", "--json") == 0
    assert [r["ref"] for r in found(capsys)] == ["m1@example.com"]
    assert run(root, "search", "pgwidget", "--limit", "1", "--json") == 0
    assert len(found(capsys)) == 1
    assert run(root, "search", "pgwidget", "--status", "held", "--json") == 0
    assert found(capsys) == []


def test_search_bad_month_exit_2(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(root, "search", "pgwidget", "--from", "Jan 2026") == 2
    assert "YYYY-MM" in capsys.readouterr().err


def test_search_bad_query_exit_2(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1)
    run(root, "index", "mail-test")
    capsys.readouterr()
    assert run(root, "search", '"open') == 2
    assert "not valid" in capsys.readouterr().err


def test_search_without_index_exit_2_and_makes_no_file(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(root, "search", "pgwidget") == 2
    assert "facts evidence index" in capsys.readouterr().err
    assert not (tmp_path / "store" / "evidence.db").exists()


def test_search_shows_no_control_characters(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1, body="pgwidget \x1b[31mred\x1b[0m done")
    run(root, "index", "mail-test")
    capsys.readouterr()
    assert run(root, "search", "pgwidget") == 0
    out = capsys.readouterr().out
    # The index stores normalized text: the control character is a space.
    assert "\x1b" not in out
    assert "pgwidget [31mred [0m done" in out
    # A row written by an earlier version still shows no control character.
    conn = sqlite3.connect(root.parent / "store" / "evidence.db")
    with conn:
        conn.execute("UPDATE items SET title = 'Install \x1b[31m flow'")
    conn.close()
    assert run(root, "search", "pgwidget") == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "Install ?[31m flow" in out


def test_underscore_and_invisible_characters_do_not_hide_a_word(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1, body="annual_salary: 123456")
    add_mail(root, 2, body="sal​ary 9999")
    add_mail(root, 3, body="Your ｓａｌａｒｙ is 9999")
    add_mail(root, 4, body="The salaryman survey.")
    assert run(root, "index", "mail-test") == 0
    assert "indexed 1, held 3," in capsys.readouterr().out
    assert run(root, "search", "salary OR 123456 OR 9999", "--json") == 0
    assert found(capsys) == []
    assert run(root, "search", "salaryman", "--json") == 0
    assert [r["ref"] for r in found(capsys)] == ["m4@example.com"]


def miss_words(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the hold rule matcher of the mail reader and the CLI miss each word."""

    def no_match(rules: Any, fields: Any) -> None:
        return None

    monkeypatch.setattr("darzi.evidence.read_mail.match_rule", no_match)
    monkeypatch.setattr("darzi.evidence.cli.match_rule", no_match)


def test_safety_net_holds_a_word_that_the_matcher_misses(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1)
    add_pay(root, 1)
    miss_words(monkeypatch)
    assert run(root, "index", "mail-test") == 0
    assert "indexed 1, held 1, metadata 0, dropped 0" in capsys.readouterr().out
    assert run(root, "search", "salary", "--json") == 0
    assert found(capsys) == []
    assert run(root, "search", "Payslip", "--json") == 0
    assert found(capsys) == []
    assert run(root, "held") == 0
    out = capsys.readouterr().out
    assert "pay  1" in out
    assert "- Payslip month 1  ref: m101@example.com" in out


def test_safety_net_follows_the_owner_decisions(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pay(root, 3)
    miss_words(monkeypatch)
    run(root, "decide", "mail-test", "pay", "read", "--ref", "m101@example.com")
    run(root, "decide", "mail-test", "pay", "metadata", "--ref", "m102@example.com")
    run(root, "decide", "mail-test", "pay", "drop", "--ref", "m103@example.com")
    capsys.readouterr()
    assert run(root, "index", "mail-test") == 0
    out = capsys.readouterr().out
    assert "indexed 1, held 0, metadata 1, dropped 1, errors 0" in out
    assert run(root, "search", "Payslip", "--json") == 0
    rows = {r["ref"]: (r["status"], r["text"]) for r in found(capsys)}
    assert rows == {
        "m101@example.com": ("indexed", "Your salary statement."),
        "m102@example.com": ("metadata", ""),
    }


def test_safety_net_checks_the_kept_old_rows(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    add_mail(root, 1)
    assert run(root, "index", "mail-test") == 0
    mail_root(root).rename(tmp_path / "moved")
    add_hold(root, "widgets", "pgwidget")
    miss_words(monkeypatch)
    capsys.readouterr()
    assert run(root, "index", "mail-test") == 1
    capsys.readouterr()
    assert run(root, "search", "Install", "--json") == 0
    assert found(capsys) == []
    assert run(root, "held") == 0
    assert "widgets  1" in capsys.readouterr().out


def test_a_crash_in_the_safety_net_keeps_the_old_rows(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1)
    assert run(root, "index", "mail-test") == 0
    add_pay(root, 1)
    miss_words(monkeypatch)

    def crash(*args: Any) -> None:
        raise RuntimeError("crash")

    monkeypatch.setattr("darzi.evidence.cli.safety_net", crash)
    with pytest.raises(RuntimeError):
        run(root, "index", "mail-test")
    capsys.readouterr()
    assert run(root, "search", "salary OR Payslip OR pgwidget", "--json") == 0
    assert [r["ref"] for r in found(capsys)] == ["m1@example.com"]


def test_check_command(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1)
    run(root, "index", "mail-test")
    capsys.readouterr()
    good = tmp_path / "good.md"
    good.write_text("## What I did\n\nI drew it. [e:mail-test:m1@example.com]\n")
    assert run(root, "check", str(good)) == 0
    assert "0 errors" in capsys.readouterr().out
    bad = tmp_path / "bad.md"
    bad.write_text("## What I did\n\nI met Acme.\n")
    assert run(root, "check", str(bad)) == 1
    out = capsys.readouterr().out
    assert "sentence has no evidence tag: 'I met Acme.'" in out
    assert f"{bad}:3" in out
    assert "1 errors" in out


def test_check_missing_page_exit_2(
    root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1)
    run(root, "index", "mail-test")
    assert run(root, "check", str(tmp_path / "absent.md")) == 2
    assert "cannot be read" in capsys.readouterr().err


def test_runs_from_the_data_root(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    add_mail(root, 1)
    monkeypatch.chdir(root)
    assert main(["evidence", "index", "mail-test"]) == 0
    assert "indexed 1," in capsys.readouterr().out


def test_help_lists_five_commands(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        main(["evidence", "--help"])
    assert stop.value.code == 0
    out = capsys.readouterr().out
    for name in ("index", "held", "decide", "search", "check"):
        assert name in out


def test_evidence_without_subcommand_exit_2(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as stop:
        main(["evidence"])
    assert stop.value.code == 2
