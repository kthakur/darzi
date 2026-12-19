"""Tests of the Apple Mail reader (docs/SPEC.md section 16, E-3).

Each test builds a synthetic Apple Mail tree in `tmp_path`: `.mbox` folders
with `.emlx` files from example.com senders.
"""

from __future__ import annotations

import os
import tomllib
from datetime import date
from pathlib import Path

import pytest

from darzi.evidence import Item, ReadResult
from darzi.evidence import extract as extract_module
from darzi.evidence.config import HoldRule, SourceConfig
from darzi.evidence.read_mail import read_mail
from darzi.evidence.rules import Decision
from darzi.evidence.store import open_index, replace_source, search

OWNER = "test.person@example.com"
INBOX = "Acme.mbox/INBOX.mbox"
PAY = HoldRule("pay", ("salary", "payslip"), ("subject", "body", "name"), False)
PLIST = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<plist version="1.0"><dict><key>flags</key><integer>0</integer></dict>'
    b"</plist>\n"
)


def message(
    *,
    msgid: str | None = "<m1@example.com>",
    sender: str = "Acme Team <team@example.com>",
    to: str = f"Test Person <{OWNER}>",
    subject: str = "Install flow",
    date: str | None = "Thu, 15 Jan 2026 10:00:00 +0000",
    body: str = "The pgwidget install flow is ready.",
    extra: str = "",
) -> bytes:
    """Return a plain-text RFC 822 message. `date=None` leaves out `Date`."""
    lines = [f"From: {sender}", f"To: {to}", f"Subject: {subject}"]
    if date is not None:
        lines.append(f"Date: {date}")
    if msgid is not None:
        lines.append(f"Message-ID: {msgid}")
    if extra:
        lines.append(extra)
    lines += ["MIME-Version: 1.0", "Content-Type: text/plain; charset=utf-8", ""]
    return ("\r\n".join(lines) + "\r\n" + body + "\r\n").encode()


def emlx(raw: bytes) -> bytes:
    """Return `raw` as an .emlx file: byte count, message, plist."""
    return str(len(raw)).encode() + b"\n" + raw + PLIST


def put(root: Path, folder: str, name: str, data: bytes) -> Path:
    """Write the .emlx `data` as `<root>/<folder>/Messages/<name>`."""
    path = root / folder / "Messages" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def source(root: Path, *include: str, before: date | None = None) -> SourceConfig:
    return SourceConfig(
        id="mail-test",
        kind="mail",
        path=root,
        include=include or ("Acme.mbox/INBOX.mbox",),
        owner_addresses=(OWNER,),
        before=before,
    )


def read(
    root: Path,
    *include: str,
    rules: tuple[HoldRule, ...] = (),
    decisions: tuple[Decision, ...] = (),
    text_limit: int = 20000,
    before: date | None = None,
) -> ReadResult:
    src = source(root, *include, before=before)
    return read_mail(src, rules, decisions, text_limit)


def only(res: ReadResult) -> Item:
    assert res.errors == []
    assert len(res.items) == 1
    return res.items[0]


def test_reads_one_message(tmp_path: Path) -> None:
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(message()))
    item = only(read(tmp_path))
    assert item.source == "mail-test"
    assert item.kind == "mail"
    assert item.ref == "m1@example.com"
    assert item.thread == "m1@example.com"
    assert item.date == "2026-01-15T10:00:00Z"
    assert item.title == "Install flow"
    assert item.folder == "Acme.mbox/INBOX.mbox"
    assert item.path == "Acme.mbox/INBOX.mbox/Messages/1.emlx"
    assert "team@example.com" in item.people
    assert OWNER in item.people
    assert item.status == "indexed"
    assert item.text.strip() == "The pgwidget install flow is ready."
    assert item.sent_by_owner is False
    assert item.error == ""


def test_reads_allowed_folder_only(tmp_path: Path) -> None:
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(message()))
    put(
        tmp_path,
        "Acme.mbox/Personal.mbox",
        "2.emlx",
        emlx(message(msgid="<m2@example.com>")),
    )
    put(tmp_path, "Loose", "3.emlx", emlx(message(msgid="<m3@example.com>")))
    item = only(read(tmp_path))
    assert item.ref == "m1@example.com"


def test_include_glob_reads_nested_folders(tmp_path: Path) -> None:
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(message()))
    put(
        tmp_path,
        "Acme.mbox/Sent.mbox/ABC-123/Data/0",
        "2.emlx",
        emlx(message(msgid="<m2@example.com>")),
    )
    res = read(tmp_path, "Acme.mbox/*")
    assert res.errors == []
    assert [(i.ref, i.folder) for i in res.items] == [
        ("m1@example.com", "Acme.mbox/INBOX.mbox"),
        ("m2@example.com", "Acme.mbox/Sent.mbox"),
    ]


def spec_include() -> tuple[str, ...]:
    """Return the `include` of the mail source in the SPEC section 16 example."""
    spec = (Path(__file__).parents[1] / "docs" / "SPEC.md").read_text("utf-8")
    line = 'include = ["Acme.mbox/*"]'
    assert line in spec
    return tuple(tomllib.loads(line)["include"])


def test_spec_include_reads_a_flat_mbox(tmp_path: Path) -> None:
    put(tmp_path, "Acme.mbox", "1.emlx", emlx(message()))
    item = only(read(tmp_path, *spec_include()))
    assert item.ref == "m1@example.com"
    assert item.folder == "Acme.mbox"
    assert item.path == "Acme.mbox/Messages/1.emlx"


def test_spec_include_reads_a_nested_mbox(tmp_path: Path) -> None:
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(message()))
    assert only(read(tmp_path, *spec_include())).folder == "Acme.mbox/INBOX.mbox"


def test_spec_include_does_not_read_another_mbox(tmp_path: Path) -> None:
    put(tmp_path, "Other.mbox", "1.emlx", emlx(message()))
    assert read(tmp_path, *spec_include()) == ReadResult()


# --- hostile mail files ---------------------------------------------------------


def test_linked_mail_file_is_refused_and_not_read(tmp_path: Path) -> None:
    outside = tmp_path / "outside.emlx"
    outside.write_bytes(emlx(message(body="outside secret")))
    root = tmp_path / "mail"
    box = root / "Acme.mbox" / "INBOX.mbox" / "Messages"
    box.mkdir(parents=True)
    (box / "1.emlx").symlink_to(outside)
    res = read(root)
    assert res.items == []
    assert [p for p, _ in res.errors] == ["Acme.mbox/INBOX.mbox/Messages/1.emlx"]
    assert "link" in res.errors[0][1]


def test_linked_mail_folder_is_refused_and_not_walked(tmp_path: Path) -> None:
    put(tmp_path, "outside", "1.emlx", emlx(message(body="outside secret")))
    root = tmp_path / "mail"
    (root / "Acme.mbox").mkdir(parents=True)
    (root / "Acme.mbox" / "INBOX.mbox").symlink_to(tmp_path / "outside")
    res = read(root, "Acme.mbox/*")
    assert res.items == []
    assert [p for p, _ in res.errors] == ["Acme.mbox/INBOX.mbox"]
    assert "link" in res.errors[0][1]


def test_never_open_is_checked_on_the_real_folder(tmp_path: Path) -> None:
    secrets = HoldRule("credentials", ("passwords",), ("folder",), True)
    put(tmp_path, "real/Passwords.mbox", "1.emlx", emlx(message()))
    root = tmp_path / "mail"
    (root / "Acme.mbox").mkdir(parents=True)
    (root / "Acme.mbox" / "Work.mbox").symlink_to(tmp_path / "real/Passwords.mbox")
    res = read(root, "Acme.mbox/*", rules=(secrets,))
    assert res.items == []
    assert [p for p, _ in res.errors] == ["Acme.mbox/Work.mbox"]


def test_mail_fifo_is_refused_without_a_hang(tmp_path: Path) -> None:
    box = tmp_path / "Acme.mbox" / "INBOX.mbox" / "Messages"
    box.mkdir(parents=True)
    os.mkfifo(box / "1.emlx")
    res = read(tmp_path)
    assert res.items == []
    assert [p for p, _ in res.errors] == ["Acme.mbox/INBOX.mbox/Messages/1.emlx"]
    assert "not a regular file" in res.errors[0][1]


def test_too_large_mail_file_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small = emlx(message())
    monkeypatch.setattr(extract_module, "MAX_FILE_BYTES", len(small))
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", small)
    big = emlx(message(msgid="<m2@example.com>", body="x" * 50))
    put(tmp_path, "Acme.mbox/INBOX.mbox", "2.emlx", big)
    res = read(tmp_path)
    assert [i.ref for i in res.items] == ["m1@example.com"]
    assert [p for p, _ in res.errors] == ["Acme.mbox/INBOX.mbox/Messages/2.emlx"]
    assert "too large" in res.errors[0][1]
    assert res.errors[0][1].endswith("Fix or remove the file.")


def test_error_entries_say_how_to_correct(tmp_path: Path) -> None:
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", b"not a mail file")
    (reason,) = [r for _, r in read(tmp_path).errors]
    assert reason.endswith("Fix or remove the file.")
    src = SourceConfig("git-test", "git", tmp_path, ("Acme.mbox/*",), ())
    (reason,) = [r for _, r in read_mail(src, (), (), 100).errors]
    assert reason.endswith("Fix the kind in facts.toml.")


def mime(subject: str, parts: list[tuple[str, str, bytes]]) -> bytes:
    """Return a multipart message; each part is (headers, encoding, payload)."""
    head = (
        "From: Acme Team <team@example.com>\r\n"
        f"To: {OWNER}\r\n"
        f"Subject: {subject}\r\n"
        "Date: Fri, 16 Jan 2026 09:30:00 +0100\r\n"
        "Message-ID: <mm@example.com>\r\n"
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/mixed; boundary="XX"\r\n\r\n'
    ).encode()
    out = head
    for headers, encoding, payload in parts:
        out += b"--XX\r\n" + headers.encode() + b"\r\n"
        out += f"Content-Transfer-Encoding: {encoding}\r\n\r\n".encode()
        out += payload + b"\r\n"
    return out + b"--XX--\r\n"


def test_rfc2047_subject_and_latin1_body(tmp_path: Path) -> None:
    raw = mime(
        "=?utf-8?q?Caf=C3=A9_plan?=",
        [
            (
                "Content-Type: text/plain; charset=iso-8859-1",
                "8bit",
                "naïve".encode("latin-1"),
            )
        ],
    )
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(raw))
    item = only(read(tmp_path))
    assert item.title == "Café plan" and "naïve" in item.text
    assert item.date == "2026-01-16T08:30:00Z"


def test_html_only_body_is_stripped(tmp_path: Path) -> None:
    html = b"<html><head><style>p {color: red}</style></head><p>Hello</p></html>"
    raw = mime("Hi", [("Content-Type: text/html; charset=utf-8", "8bit", html)])
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(raw))
    assert only(read(tmp_path)).text.strip() == "Hello"


def test_plain_part_wins_over_html(tmp_path: Path) -> None:
    raw = mime(
        "Hi",
        [
            ("Content-Type: text/html; charset=utf-8", "8bit", b"<p>From html</p>"),
            ("Content-Type: text/plain; charset=utf-8", "8bit", b"From plain"),
        ],
    )
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(raw))
    assert only(read(tmp_path)).text.strip() == "From plain"


def test_attachment_names(tmp_path: Path) -> None:
    raw = mime(
        "Files",
        [
            ("Content-Type: text/plain; charset=utf-8", "8bit", b"See the files."),
            (
                "Content-Type: application/pdf\r\n"
                'Content-Disposition: attachment; filename="plan.pdf"',
                "base64",
                b"JVBERi0=",
            ),
            (
                "Content-Type: text/csv\r\n"
                'Content-Disposition: attachment; filename="figures.csv"',
                "8bit",
                b"a,b",
            ),
        ],
    )
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(raw))
    item = only(read(tmp_path))
    assert item.attachments == "plan.pdf, figures.csv"
    assert item.text.strip() == "See the files."


def test_text_is_cut_to_the_limit(tmp_path: Path) -> None:
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(message(body="x" * 50)))
    assert only(read(tmp_path, text_limit=10)).text == "x" * 10


def test_partial_and_bad_count_are_errors(tmp_path: Path) -> None:
    good = emlx(message())
    partial = emlx(message(msgid="<m2@example.com>"))[:60]
    bad_count = b"twelve\n" + message(msgid="<m3@example.com>") + PLIST
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", good)
    put(tmp_path, "Acme.mbox/INBOX.mbox", "2.emlx", partial)
    put(tmp_path, "Acme.mbox/INBOX.mbox", "3.emlx", bad_count)
    res = read(tmp_path)
    assert len(res.items) == 1 and len(res.errors) == 2
    assert [path for path, _ in res.errors] == [
        "Acme.mbox/INBOX.mbox/Messages/2.emlx",
        "Acme.mbox/INBOX.mbox/Messages/3.emlx",
    ]
    assert "partial" in res.errors[0][1]
    assert "byte count" in res.errors[1][1]


def test_missing_source_folder_is_one_error(tmp_path: Path) -> None:
    res = read(tmp_path / "absent")
    assert res.items == []
    assert len(res.errors) == 1
    assert res.errors[0][0] == str(tmp_path / "absent")


def test_held_mail_keeps_metadata_only(tmp_path: Path) -> None:
    raw = mime(
        "Salary revision",
        [
            ("Content-Type: text/plain; charset=utf-8", "8bit", b"The new figure."),
            (
                "Content-Type: application/pdf\r\n"
                'Content-Disposition: attachment; filename="letter.pdf"',
                "base64",
                b"JVBERi0=",
            ),
        ],
    )
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(raw))
    item = only(read(tmp_path, rules=(PAY,)))
    assert item.status == "held" and item.rule == "pay"
    assert item.text == ""
    assert item.title == "Salary revision"
    assert item.attachments == "letter.pdf"


def test_rule_matches_body_attachment_name_folder_and_sender(tmp_path: Path) -> None:
    rules = (
        HoldRule("pay", ("payslip",), ("body",), False),
        HoldRule("tax", ("w2",), ("name",), False),
        HoldRule("family", ("Family",), ("folder",), False),
        HoldRule("bank", ("bank",), ("from",), False),
    )
    inbox = "Acme.mbox/INBOX.mbox"
    put(tmp_path, inbox, "1.emlx", emlx(message(msgid="<a@x>", body="My payslip")))
    named = mime(
        "Forms",
        [
            ("Content-Type: text/plain", "8bit", b"Here."),
            ('Content-Type: application/pdf; name="w2.pdf"', "base64", b"JVBERi0="),
        ],
    )
    put(tmp_path, inbox, "2.emlx", emlx(named))
    put(tmp_path, "Acme.mbox/Family.mbox", "3.emlx", emlx(message(msgid="<c@x>")))
    bank = message(msgid="<d@x>", sender="Bank <alerts@example.com>")
    put(tmp_path, inbox, "4.emlx", emlx(bank))
    res = read(tmp_path, "Acme.mbox/*", rules=rules)
    assert res.errors == []
    assert {i.ref: i.rule for i in res.items} == {
        "c@x": "family",
        "a@x": "pay",
        "mm@example.com": "tax",
        "d@x": "bank",
    }


def test_decisions_are_followed(tmp_path: Path) -> None:
    inbox = "Acme.mbox/INBOX.mbox"
    for n in (1, 2, 3):
        raw = message(msgid=f"<p{n}@example.com>", subject="Salary", body=f"b{n}")
        put(tmp_path, inbox, f"{n}.emlx", emlx(raw))
    decisions = (
        Decision("mail-test", "pay", "*", "drop"),
        Decision("mail-test", "pay", "p1@example.com", "read"),
        Decision("mail-test", "pay", "p2@example.com", "metadata"),
    )
    res = read(tmp_path, rules=(PAY,), decisions=decisions)
    assert [(i.ref, i.status, i.text.strip()) for i in res.items] == [
        ("p1@example.com", "indexed", "b1"),
        ("p2@example.com", "metadata", ""),
    ]


def test_missing_message_id_uses_the_relative_path(tmp_path: Path) -> None:
    put(tmp_path, "Acme.mbox/INBOX.mbox", "7.emlx", emlx(message(msgid=None)))
    item = only(read(tmp_path))
    assert item.ref == "Acme.mbox/INBOX.mbox/Messages/7.emlx"
    assert item.thread == item.ref


def test_repeated_message_id_gets_a_unique_ref(tmp_path: Path) -> None:
    copy = emlx(message(msgid="<same@example.com>"))
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", copy)
    put(tmp_path, "Acme.mbox/INBOX.mbox", "2.emlx", copy)
    put(tmp_path, "Acme.mbox/Archive.mbox", "9.emlx", copy)
    first = read(tmp_path, "Acme.mbox/*")
    again = read(tmp_path, "Acme.mbox/*")
    assert first.errors == []
    assert [(i.ref, i.path) for i in first.items] == [
        ("same@example.com", "Acme.mbox/Archive.mbox/Messages/9.emlx"),
        ("same@example.com#2", "Acme.mbox/INBOX.mbox/Messages/1.emlx"),
        ("same@example.com#3", "Acme.mbox/INBOX.mbox/Messages/2.emlx"),
    ]
    assert first == again
    assert all(i.thread == "same@example.com" for i in first.items)


def test_repeated_ref_does_not_take_a_ref_that_exists(tmp_path: Path) -> None:
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(message(msgid="<a@x>")))
    put(tmp_path, "Acme.mbox/INBOX.mbox", "2.emlx", emlx(message(msgid="<a@x>")))
    put(tmp_path, "Acme.mbox/INBOX.mbox", "3.emlx", emlx(message(msgid="<a@x#2>")))
    refs = [i.ref for i in read(tmp_path).items]
    assert len(set(refs)) == 3
    assert refs[0] == "a@x"


def test_repeated_message_ids_go_into_the_store(tmp_path: Path) -> None:
    mail = tmp_path / "mail"
    copy = emlx(message(msgid="<same@example.com>"))
    put(mail, "Acme.mbox/INBOX.mbox", "1.emlx", copy)
    put(mail, "Acme.mbox/INBOX.mbox", "2.emlx", copy)
    conn = open_index(tmp_path / "index" / "e.db")
    assert replace_source(conn, "mail-test", read(mail).items) == 2
    assert len(search(conn, "pgwidget")) == 2


def test_never_open_folder_rule_holds_without_opening(tmp_path: Path) -> None:
    secrets = HoldRule("credentials", ("passwords",), ("folder",), True)
    # Not an .emlx file: an open would give an error, not an item.
    put(tmp_path, "Acme.mbox/Passwords.mbox", "1.emlx", b"not opened")
    item = only(read(tmp_path, "Acme.mbox/*", rules=(secrets,)))
    assert item.status == "held" and item.rule == "credentials"
    assert item.ref == "Acme.mbox/Passwords.mbox/Messages/1.emlx"
    assert item.folder == "Acme.mbox/Passwords.mbox"
    assert (item.title, item.people, item.text, item.date) == ("", "", "", "")


def test_never_open_rule_on_other_fields_waits_for_the_open(tmp_path: Path) -> None:
    secrets = HoldRule("credentials", ("password",), ("subject",), True)
    raw = message(subject="Your password", body="hunter2")
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(raw))
    item = only(read(tmp_path, rules=(secrets,)))
    assert item.status == "held" and item.text == ""
    assert item.title == "Your password"


def test_unknown_charset_is_read_with_replacement(tmp_path: Path) -> None:
    raw = mime(
        "Odd", [("Content-Type: text/plain; charset=x-nothing", "8bit", b"plain words")]
    )
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(raw))
    assert only(read(tmp_path)).text.strip() == "plain words"


def test_source_of_another_kind_is_one_error(tmp_path: Path) -> None:
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(message()))
    src = SourceConfig("git-test", "git", tmp_path, ("Acme.mbox/*",), ())
    res = read_mail(src, (), (), 100)
    assert res.items == []
    assert len(res.errors) == 1 and "git-test" in res.errors[0][1]


def test_owner_sent_flag(tmp_path: Path) -> None:
    sent = message(sender="Test Person <Test.Person@Example.com>", to="a@example.com")
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(sent))
    assert only(read(tmp_path)).sent_by_owner is True


def test_thread_from_references(tmp_path: Path) -> None:
    first = message(msgid="<m1@example.com>")
    reply = message(
        msgid="<m2@example.com>",
        subject="Re: Install flow",
        extra="References: <m1@example.com> <m9@example.com>",
    )
    answer = message(msgid="<m3@example.com>", extra="In-Reply-To: <m2@example.com>")
    put(tmp_path, "Acme.mbox/INBOX.mbox", "1.emlx", emlx(first))
    put(tmp_path, "Acme.mbox/INBOX.mbox", "2.emlx", emlx(reply))
    put(tmp_path, "Acme.mbox/INBOX.mbox", "3.emlx", emlx(answer))
    res = read(tmp_path)
    assert [(i.ref, i.thread) for i in res.items] == [
        ("m1@example.com", "m1@example.com"),
        ("m2@example.com", "m1@example.com"),
        ("m3@example.com", "m2@example.com"),
    ]


# --- the date cut: before -----------------------------------------------------

CUT = date(2020, 1, 1)


def put_dated(root: Path, n: int, when: str | None, folder: str = INBOX) -> None:
    """Write message `n` with the `Date` header `when` (None: no header)."""
    raw = message(msgid=f"<d{n}@example.com>", date=when, body=f"Body {n}.")
    put(root, folder, f"{n}.emlx", emlx(raw))


def test_before_keeps_a_message_before_the_cut(tmp_path: Path) -> None:
    put_dated(tmp_path, 1, "Tue, 31 Dec 2019 23:59:59 +0000")
    res = read(tmp_path, before=CUT)
    assert only(res).ref == "d1@example.com"
    assert only(res).text.strip() == "Body 1."
    assert (res.skipped_by_date, res.undated) == (0, 0)


def test_before_skips_a_message_on_and_after_the_cut(tmp_path: Path) -> None:
    put_dated(tmp_path, 1, "Wed, 01 Jan 2020 00:00:00 +0000")
    put_dated(tmp_path, 2, "Mon, 15 Mar 2021 09:00:00 +0000")
    res = read(tmp_path, before=CUT)
    assert (res.items, res.errors) == ([], [])
    assert (res.skipped_by_date, res.undated) == (2, 0)


def test_before_compares_the_utc_date(tmp_path: Path) -> None:
    # Local date 2019-12-31, UTC date 2020-01-01: skipped.
    put_dated(tmp_path, 1, "Tue, 31 Dec 2019 20:00:00 -0500")
    # Local date 2020-01-01, UTC date 2019-12-31: kept.
    put_dated(tmp_path, 2, "Wed, 01 Jan 2020 01:00:00 +0200")
    res = read(tmp_path, before=CUT)
    assert only(res).ref == "d2@example.com"
    assert (res.skipped_by_date, res.undated) == (1, 0)


def test_before_skips_a_message_with_no_or_a_bad_date_as_undated(
    tmp_path: Path,
) -> None:
    put_dated(tmp_path, 1, None)
    put_dated(tmp_path, 2, "not a date at all")
    put_dated(tmp_path, 3, "Tue, 31 Dec 2019 10:00:00 +0000")
    res = read(tmp_path, before=CUT)
    assert only(res).ref == "d3@example.com"
    assert (res.skipped_by_date, res.undated) == (0, 2)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Tue, 31 Dec 2019 10:00:00 +0000", "Mon, 15 Mar 2021 09:00:00 +0000"),
        ("Mon, 15 Mar 2021 09:00:00 +0000", "Tue, 31 Dec 2019 10:00:00 +0000"),
    ],
)
def test_before_counts_a_message_with_two_dates_as_undated(
    tmp_path: Path, first: str, second: str
) -> None:
    raw = message(msgid="<d1@example.com>", date=first, extra=f"Date: {second}")
    put(tmp_path, INBOX, "1.emlx", emlx(raw))
    res = read(tmp_path, before=CUT)
    assert (res.items, res.errors) == ([], [])
    assert (res.skipped_by_date, res.undated) == (0, 1)


def test_before_counts_a_date_out_of_utc_range_as_undated(tmp_path: Path) -> None:
    # The date parses, but in UTC it is in the year 10000.
    put_dated(tmp_path, 1, "Fri, 31 Dec 9999 23:00:00 -0200")
    res = read(tmp_path, before=CUT)
    assert (res.items, res.errors) == ([], [])
    assert (res.skipped_by_date, res.undated) == (0, 1)


def test_before_never_opens_a_never_open_file_and_counts_it_undated(
    tmp_path: Path,
) -> None:
    secrets = HoldRule("credentials", ("passwords",), ("folder",), True)
    # Not an .emlx file: an open would give an error, not a count.
    put(tmp_path, "Acme.mbox/Passwords.mbox", "1.emlx", b"not opened")
    res = read(tmp_path, "Acme.mbox/*", rules=(secrets,), before=CUT)
    assert (res.items, res.errors) == ([], [])
    assert (res.skipped_by_date, res.undated) == (0, 1)


def test_before_gives_the_same_result_on_a_second_run(tmp_path: Path) -> None:
    put_dated(tmp_path, 1, "Tue, 31 Dec 2019 10:00:00 +0000")
    put_dated(tmp_path, 2, "Wed, 01 Jan 2020 10:00:00 +0000")
    put_dated(tmp_path, 3, None)
    first = read(tmp_path, before=CUT)
    assert first == read(tmp_path, before=CUT)
    assert [i.ref for i in first.items] == ["d1@example.com"]


def test_no_before_changes_nothing(tmp_path: Path) -> None:
    put_dated(tmp_path, 1, "Tue, 31 Dec 2019 10:00:00 +0000")
    put_dated(tmp_path, 2, "Wed, 01 Jan 2020 10:00:00 +0000")
    put_dated(tmp_path, 3, None)
    put_dated(tmp_path, 4, "not a date at all")
    res = read(tmp_path)
    assert res.errors == []
    assert [(i.ref, i.date) for i in res.items] == [
        ("d1@example.com", "2019-12-31T10:00:00Z"),
        ("d2@example.com", "2020-01-01T10:00:00Z"),
        ("d3@example.com", ""),
        ("d4@example.com", ""),
    ]
    assert (res.skipped_by_date, res.undated) == (0, 0)
