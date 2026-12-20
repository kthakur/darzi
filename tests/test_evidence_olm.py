"""Tests of the Outlook for Mac archive reader (docs/SPEC.md section 16, E-8).

Each test builds a synthetic `.olm` file in `tmp_path` with `zipfile`: message
XML files from example.com senders, in the layout
`Accounts/<account>/com.microsoft.__Messages/<folder>/message_NNNNN.xml`.
"""

from __future__ import annotations

import os
import struct
import zipfile
from datetime import date
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import pytest

from darzi.evidence import Item, ReadResult
from darzi.evidence import extract as extract_module
from darzi.evidence.config import HoldRule, SourceConfig
from darzi.evidence.read_mail import read_mail
from darzi.evidence.rules import Decision

OWNER = "test.person@example.com"
ACCOUNT = "Accounts/test.person@example.com"
MESSAGES = f"{ACCOUNT}/com.microsoft.__Messages"
INBOX = f"{MESSAGES}/Inbox"
CUT = date(2020, 1, 1)
PAY = HoldRule("pay", ("salary", "payslip"), ("subject", "body", "name"), False)


def addresses(tag: str, *pairs: tuple[str, str]) -> str:
    """Return an address list element with one `emailAddress` per pair."""
    inner = "".join(
        f"<emailAddress OPFContactEmailAddressAddress={quoteattr(addr)} "
        f"OPFContactEmailAddressName={quoteattr(name)} "
        'OPFContactEmailAddressType="0"/>'
        for name, addr in pairs
    )
    return f"<{tag}>{inner}</{tag}>"


def message_xml(
    *,
    msgid: str | None = "<m1@example.com>",
    sender: tuple[str, str] = ("Acme Team", "team@example.com"),
    to: tuple[str, str] = ("Test Person", OWNER),
    cc: tuple[str, str] | None = None,
    subject: str = "Install flow",
    sent: str | None = "2026-01-15T10:00:00",
    received: str | None = None,
    body: str | None = "The pgwidget install flow is ready.",
    html: str | None = None,
    attachments: tuple[str, ...] = (),
    references: str | None = None,
    in_reply_to: str | None = None,
) -> bytes:
    """Return one Outlook for Mac message XML file. None leaves a field out."""
    parts = [
        f'<OPFMessageCopySubject xml:space="preserve">{escape(subject)}'
        "</OPFMessageCopySubject>"
    ]
    if sent is not None:
        parts.append(f"<OPFMessageCopySentTime>{sent}</OPFMessageCopySentTime>")
    if received is not None:
        parts.append(
            f"<OPFMessageCopyReceivedTime>{received}</OPFMessageCopyReceivedTime>"
        )
    if msgid is not None:
        parts.append(
            f"<OPFMessageCopyMessageID>{escape(msgid)}</OPFMessageCopyMessageID>"
        )
    parts.append(addresses("OPFMessageCopyFromAddresses", sender))
    parts.append(addresses("OPFMessageCopyToAddresses", to))
    if cc is not None:
        parts.append(addresses("OPFMessageCopyCCAddresses", cc))
    if references is not None:
        parts.append(
            f"<OPFMessageCopyReferences>{escape(references)}</OPFMessageCopyReferences>"
        )
    if in_reply_to is not None:
        parts.append(
            f"<OPFMessageCopyInReplyTo>{escape(in_reply_to)}</OPFMessageCopyInReplyTo>"
        )
    if body is not None:
        parts.append(
            f'<OPFMessageCopyBody xml:space="preserve">{escape(body)}'
            "</OPFMessageCopyBody>"
        )
    if html is not None:
        parts.append(
            f'<OPFMessageCopyHTMLBody xml:space="preserve">{escape(html)}'
            "</OPFMessageCopyHTMLBody>"
        )
    if attachments:
        inner = "".join(
            f"<messageAttachment OPFAttachmentName={quoteattr(name)} "
            'OPFAttachmentContentType="application/pdf" '
            f"OPFAttachmentURL={quoteattr('com.microsoft.__Attachments/' + name)}/>"
            for name in attachments
        )
        parts.append(
            f"<OPFMessageCopyAttachmentList>{inner}</OPFMessageCopyAttachmentList>"
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<emails><email>'
        + "".join(parts)
        + "</email></emails>\n"
    )
    return xml.encode()


def olm(root: Path, entries: dict[str, bytes], name: str = "Archive.olm") -> Path:
    """Write `entries` (entry path: bytes) as the zip `<root>/<name>`."""
    path = root / name
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for entry, data in entries.items():
            archive.writestr(entry, data)
    return path


def source(path: Path, *include: str, before: date | None = None) -> SourceConfig:
    return SourceConfig(
        id="olm-test",
        kind="mail",
        path=path,
        include=include or ("*/Inbox",),
        owner_addresses=(OWNER,),
        before=before,
    )


def read(
    path: Path,
    *include: str,
    rules: tuple[HoldRule, ...] = (),
    decisions: tuple[Decision, ...] = (),
    text_limit: int = 20000,
    before: date | None = None,
) -> ReadResult:
    return read_mail(
        source(path, *include, before=before), rules, decisions, text_limit
    )


def only(res: ReadResult) -> Item:
    assert res.errors == []
    assert len(res.items) == 1
    return res.items[0]


def test_reads_one_message_with_a_plain_body(tmp_path: Path) -> None:
    entry = f"{INBOX}/message_00001.xml"
    path = olm(tmp_path, {entry: message_xml(cc=("Acme Desk", "desk@example.com"))})
    item = only(read(path))
    assert item.source == "olm-test"
    assert item.kind == "mail"
    assert item.ref == "m1@example.com"
    assert item.thread == "m1@example.com"
    assert item.date == "2026-01-15T10:00:00Z"
    assert item.title == "Install flow"
    assert item.folder == "test.person@example.com/Inbox"
    assert item.path == entry
    assert item.people == f"team@example.com, {OWNER}, desk@example.com"
    assert item.status == "indexed"
    assert item.text == "The pgwidget install flow is ready."
    assert item.attachments == ""
    assert item.sent_by_owner is False
    assert item.error == ""


def test_received_time_is_the_date_when_there_is_no_sent_time(
    tmp_path: Path,
) -> None:
    xml = message_xml(sent=None, received="2025-06-01T08:30:00")
    item = only(read(olm(tmp_path, {f"{INBOX}/message_00001.xml": xml})))
    assert item.date == "2025-06-01T08:30:00Z"


def test_html_only_body_is_stripped(tmp_path: Path) -> None:
    html = "<html><head><style>p {}</style></head><body><p>Acme <b>plan</b></p>"
    xml = message_xml(body=None, html=html + "</body></html>")
    item = only(read(olm(tmp_path, {f"{INBOX}/message_00001.xml": xml})))
    assert item.text == "Acme plan"


def test_plain_body_wins_over_html(tmp_path: Path) -> None:
    xml = message_xml(body="Plain words.", html="<p>HTML words.</p>")
    item = only(read(olm(tmp_path, {f"{INBOX}/message_00001.xml": xml})))
    assert item.text == "Plain words."


def test_attachment_names_are_listed_and_never_opened(tmp_path: Path) -> None:
    xml = message_xml(attachments=("plan.pdf", "budget.xlsx"))
    path = olm(
        tmp_path,
        {
            f"{INBOX}/message_00001.xml": xml,
            # An attachment entry: an open would give an error.
            f"{ACCOUNT}/com.microsoft.__Attachments/plan.pdf": b"<broken",
            f"{INBOX}/com.microsoft.__Attachments/x.xml": b"<broken",
        },
    )
    item = only(read(path))
    assert item.attachments == "plan.pdf, budget.xlsx"


def test_missing_message_id_uses_the_entry_path(tmp_path: Path) -> None:
    entry = f"{INBOX}/message_00007.xml"
    item = only(read(olm(tmp_path, {entry: message_xml(msgid=None)})))
    assert item.ref == entry
    assert item.thread == entry


def test_repeated_message_id_gets_a_unique_ref_in_entry_order(
    tmp_path: Path,
) -> None:
    copy = message_xml(msgid="<same@example.com>")
    path = olm(
        tmp_path,
        {
            f"{INBOX}/message_00002.xml": copy,
            f"{MESSAGES}/Archive/message_00009.xml": copy,
            f"{INBOX}/message_00001.xml": copy,
        },
    )
    first = read(path, "*/*")
    assert first.errors == []
    assert [(i.ref, i.path) for i in first.items] == [
        ("same@example.com", f"{MESSAGES}/Archive/message_00009.xml"),
        ("same@example.com#2", f"{INBOX}/message_00001.xml"),
        ("same@example.com#3", f"{INBOX}/message_00002.xml"),
    ]
    assert first == read(path, "*/*")
    assert all(i.thread == "same@example.com" for i in first.items)


def test_thread_from_references_then_in_reply_to(tmp_path: Path) -> None:
    path = olm(
        tmp_path,
        {
            f"{INBOX}/message_00001.xml": message_xml(msgid="<m1@example.com>"),
            f"{INBOX}/message_00002.xml": message_xml(
                msgid="<m2@example.com>",
                references="<m1@example.com> <m9@example.com>",
                in_reply_to="<m9@example.com>",
            ),
            f"{INBOX}/message_00003.xml": message_xml(
                msgid="<m3@example.com>", in_reply_to="<m2@example.com>"
            ),
        },
    )
    assert [(i.ref, i.thread) for i in read(path).items] == [
        ("m1@example.com", "m1@example.com"),
        ("m2@example.com", "m1@example.com"),
        ("m3@example.com", "m2@example.com"),
    ]


def test_folder_not_in_include_is_not_read(tmp_path: Path) -> None:
    path = olm(
        tmp_path,
        {
            f"{INBOX}/message_00001.xml": message_xml(),
            f"{MESSAGES}/Deleted Items/message_00002.xml": message_xml(
                msgid="<m2@example.com>"
            ),
        },
    )
    assert only(read(path)).ref == "m1@example.com"
    both = read(path, "*/Inbox", "*/Deleted Items")
    assert [i.folder for i in both.items] == [
        "test.person@example.com/Deleted Items",
        "test.person@example.com/Inbox",
    ]


def test_calendar_contacts_and_local_entries_are_skipped(tmp_path: Path) -> None:
    broken = b"<broken"
    path = olm(
        tmp_path,
        {
            f"{INBOX}/message_00001.xml": message_xml(),
            f"{ACCOUNT}/com.microsoft.__Calendars/Calendar/event_00001.xml": broken,
            f"{ACCOUNT}/com.microsoft.__Contacts/Contacts/contact_00001.xml": broken,
            f"{ACCOUNT}/com.microsoft.__Tasks/Tasks/task_00001.xml": broken,
            f"{ACCOUNT}/com.microsoft.__Notes/Notes/note_00001.xml": broken,
            "Local/com.microsoft.__Messages/Inbox/message_00001.xml": broken,
            f"{INBOX}/readme.txt": broken,
            f"{INBOX}/": b"",
        },
    )
    assert only(read(path, "*/*", "*")).ref == "m1@example.com"


def test_doctype_is_refused_as_one_error(tmp_path: Path) -> None:
    bomb = (
        b'<?xml version="1.0"?>\n<!DOCTYPE emails [<!ENTITY a "Acme">]>\n'
        b"<emails><email><OPFMessageCopySubject>&a;</OPFMessageCopySubject>"
        b"</email></emails>"
    )
    path = olm(
        tmp_path,
        {
            f"{INBOX}/message_00001.xml": message_xml(),
            f"{INBOX}/message_00002.xml": bomb,
        },
    )
    res = read(path)
    assert [i.ref for i in res.items] == ["m1@example.com"]
    assert [p for p, _ in res.errors] == [f"{INBOX}/message_00002.xml"]
    assert "DOCTYPE" in res.errors[0][1]


def test_doctype_without_entities_is_refused_too(tmp_path: Path) -> None:
    xml = b'<?xml version="1.0"?>\n<!DOCTYPE emails>\n<emails><email/></emails>'
    res = read(olm(tmp_path, {f"{INBOX}/message_00001.xml": xml}))
    assert res.items == []
    assert len(res.errors) == 1 and "DOCTYPE" in res.errors[0][1]


def test_broken_xml_is_one_error(tmp_path: Path) -> None:
    path = olm(
        tmp_path,
        {
            f"{INBOX}/message_00001.xml": b"<emails><email><OPFMessageCopySubject>",
            f"{INBOX}/message_00002.xml": message_xml(msgid="<m2@example.com>"),
        },
    )
    res = read(path)
    assert [i.ref for i in res.items] == ["m2@example.com"]
    assert [p for p, _ in res.errors] == [f"{INBOX}/message_00001.xml"]
    assert "not valid XML" in res.errors[0][1]


def test_xml_that_is_not_an_email_is_one_error(tmp_path: Path) -> None:
    xml = b'<?xml version="1.0"?>\n<contacts><contact/></contacts>'
    res = read(olm(tmp_path, {f"{INBOX}/message_00001.xml": xml}))
    assert res.items == []
    assert [p for p, _ in res.errors] == [f"{INBOX}/message_00001.xml"]


def test_entry_over_the_size_limit_is_one_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small = message_xml()
    big = message_xml(msgid="<m2@example.com>", body="x" * 500)
    monkeypatch.setattr(extract_module, "MAX_FILE_BYTES", len(small) + 10)
    path = olm(
        tmp_path,
        {f"{INBOX}/message_00001.xml": small, f"{INBOX}/message_00002.xml": big},
    )
    res = read(path)
    assert [i.ref for i in res.items] == ["m1@example.com"]
    assert [p for p, _ in res.errors] == [f"{INBOX}/message_00002.xml"]
    assert "too large" in res.errors[0][1]


def _lie_about_size(path: Path, entry: str, size: int) -> None:
    """Set the uncompressed size of `entry` in the central directory to `size`."""
    data = bytearray(path.read_bytes())
    name = entry.encode()
    at = data.find(b"PK\x01\x02")
    while at != -1:
        name_len = struct.unpack_from("<H", data, at + 28)[0]
        if bytes(data[at + 46 : at + 46 + name_len]) == name:
            struct.pack_into("<I", data, at + 24, size)
            path.write_bytes(bytes(data))
            return
        at = data.find(b"PK\x01\x02", at + 4)
    raise AssertionError(f"{entry} is not in the zip")


def test_entry_with_a_false_size_in_the_header_is_one_error(
    tmp_path: Path,
) -> None:
    # The header says 10 bytes; the entry has more. The read stops and the
    # entry is an error, not an item.
    entry = f"{INBOX}/message_00001.xml"
    path = tmp_path / "Archive.olm"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr(entry, message_xml())
    _lie_about_size(path, entry, 10)
    res = read(path)
    assert res.items == []
    assert [p for p, _ in res.errors] == [entry]


def test_path_that_is_not_a_zip_is_a_source_error(tmp_path: Path) -> None:
    path = tmp_path / "Archive.olm"
    path.write_bytes(b"not a zip file")
    res = read(path)
    assert res.failed is True
    assert res.items == []
    assert len(res.errors) == 1 and "not a zip" in res.errors[0][1]


def test_missing_archive_is_a_source_error(tmp_path: Path) -> None:
    res = read(tmp_path / "Missing.olm")
    assert res.failed is True
    assert len(res.errors) == 1 and "does not exist" in res.errors[0][1]


def test_linked_archive_is_a_source_error(tmp_path: Path) -> None:
    real = olm(tmp_path, {f"{INBOX}/message_00001.xml": message_xml()})
    link = tmp_path / "Link.olm"
    os.symlink(real, link)
    res = read(link)
    assert res.failed is True
    assert res.items == []
    assert len(res.errors) == 1 and "link" in res.errors[0][1]


def test_folder_named_olm_is_a_source_error(tmp_path: Path) -> None:
    (tmp_path / "Folder.olm").mkdir()
    res = read(tmp_path / "Folder.olm")
    assert res.failed is True
    assert len(res.errors) == 1


def test_never_open_rule_holds_without_opening(tmp_path: Path) -> None:
    secrets = HoldRule("credentials", ("passwords",), ("folder",), True)
    entry = f"{MESSAGES}/Passwords/message_00001.xml"
    # Broken XML: an open would give an error, not an item.
    item = only(read(olm(tmp_path, {entry: b"<broken"}), "*/*", rules=(secrets,)))
    assert item.status == "held" and item.rule == "credentials"
    assert item.ref == entry
    assert item.folder == "test.person@example.com/Passwords"
    assert (item.title, item.people, item.text, item.date) == ("", "", "", "")


def test_never_open_rule_on_the_entry_name(tmp_path: Path) -> None:
    secrets = HoldRule("odd", ("message_00002",), ("name",), True)
    path = olm(
        tmp_path,
        {
            f"{INBOX}/message_00001.xml": message_xml(),
            f"{INBOX}/message_00002.xml": b"<broken",
        },
    )
    res = read(path, rules=(secrets,))
    assert res.errors == []
    assert [(i.ref, i.status) for i in res.items] == [
        ("m1@example.com", "indexed"),
        (f"{INBOX}/message_00002.xml", "held"),
    ]


def test_owner_address_gives_sent_by_owner(tmp_path: Path) -> None:
    xml = message_xml(
        sender=("Test Person", "Test.Person@Example.com"), to=("A", "a@example.com")
    )
    item = only(read(olm(tmp_path, {f"{INBOX}/message_00001.xml": xml})))
    assert item.sent_by_owner is True


def test_hold_rule_on_body_text_keeps_metadata_only(tmp_path: Path) -> None:
    xml = message_xml(
        subject="Acme review", body="Your payslip is ready.", attachments=("a.pdf",)
    )
    item = only(read(olm(tmp_path, {f"{INBOX}/message_00001.xml": xml}), rules=(PAY,)))
    assert item.status == "held" and item.rule == "pay"
    assert item.text == ""
    assert item.title == "Acme review"
    assert item.attachments == "a.pdf"


def test_hold_rule_on_attachment_name_and_sender(tmp_path: Path) -> None:
    rules = (
        HoldRule("tax", ("w2",), ("name",), False),
        HoldRule("bank", ("bank",), ("from",), False),
    )
    path = olm(
        tmp_path,
        {
            f"{INBOX}/message_00001.xml": message_xml(
                msgid="<a@x>", attachments=("w2.pdf",)
            ),
            f"{INBOX}/message_00002.xml": message_xml(
                msgid="<b@x>", sender=("Bank", "alerts@example.com")
            ),
        },
    )
    res = read(path, rules=rules)
    assert res.errors == []
    assert {i.ref: i.rule for i in res.items} == {"a@x": "tax", "b@x": "bank"}


def test_decisions_are_followed(tmp_path: Path) -> None:
    entries = {
        f"{INBOX}/message_0000{n}.xml": message_xml(
            msgid=f"<p{n}@example.com>", subject="Salary", body=f"b{n}"
        )
        for n in (1, 2, 3)
    }
    decisions = (
        Decision("olm-test", "pay", "*", "drop"),
        Decision("olm-test", "pay", "p1@example.com", "read"),
        Decision("olm-test", "pay", "p2@example.com", "metadata"),
    )
    res = read(olm(tmp_path, entries), rules=(PAY,), decisions=decisions)
    assert [(i.ref, i.status, i.text) for i in res.items] == [
        ("p1@example.com", "indexed", "b1"),
        ("p2@example.com", "metadata", ""),
    ]


def test_text_is_cut_to_the_limit(tmp_path: Path) -> None:
    xml = message_xml(body="abcdefghij")
    item = only(read(olm(tmp_path, {f"{INBOX}/message_00001.xml": xml}), text_limit=4))
    assert item.text == "abcd"


# --- the date cut: before -----------------------------------------------------


def dated(n: int, sent: str | None, received: str | None = None) -> bytes:
    return message_xml(
        msgid=f"<d{n}@example.com>", sent=sent, received=received, body=f"Body {n}."
    )


def test_before_keeps_and_skips_by_the_sent_date(tmp_path: Path) -> None:
    path = olm(
        tmp_path,
        {
            f"{INBOX}/message_00001.xml": dated(1, "2019-12-31T23:59:59"),
            f"{INBOX}/message_00002.xml": dated(2, "2020-01-01T00:00:00"),
            f"{INBOX}/message_00003.xml": dated(3, "2021-03-15T09:00:00"),
            f"{INBOX}/message_00004.xml": dated(4, None, "2019-06-01T09:00:00"),
        },
    )
    res = read(path, before=CUT)
    assert res.errors == []
    assert [i.ref for i in res.items] == ["d1@example.com", "d4@example.com"]
    assert (res.skipped_by_date, res.undated) == (2, 0)
    assert res == read(path, before=CUT)


def test_before_counts_no_or_a_bad_date_as_undated(tmp_path: Path) -> None:
    path = olm(
        tmp_path,
        {
            f"{INBOX}/message_00001.xml": dated(1, None),
            f"{INBOX}/message_00002.xml": dated(2, "not a date"),
            f"{INBOX}/message_00003.xml": dated(3, "2019-12-31T10:00:00"),
        },
    )
    res = read(path, before=CUT)
    assert [i.ref for i in res.items] == ["d3@example.com"]
    assert (res.skipped_by_date, res.undated) == (0, 2)


def test_before_never_opens_a_never_open_entry_and_counts_it_undated(
    tmp_path: Path,
) -> None:
    secrets = HoldRule("credentials", ("passwords",), ("folder",), True)
    entry = f"{MESSAGES}/Passwords/message_00001.xml"
    res = read(olm(tmp_path, {entry: b"<broken"}), "*/*", rules=(secrets,), before=CUT)
    assert (res.items, res.errors) == ([], [])
    assert (res.skipped_by_date, res.undated) == (0, 1)


def test_no_before_keeps_every_date(tmp_path: Path) -> None:
    path = olm(
        tmp_path,
        {
            f"{INBOX}/message_00001.xml": dated(1, "2019-12-31T10:00:00"),
            f"{INBOX}/message_00002.xml": dated(2, "2020-01-01T10:00:00"),
            f"{INBOX}/message_00003.xml": dated(3, None),
        },
    )
    res = read(path)
    assert [(i.ref, i.date) for i in res.items] == [
        ("d1@example.com", "2019-12-31T10:00:00Z"),
        ("d2@example.com", "2020-01-01T10:00:00Z"),
        ("d3@example.com", ""),
    ]
    assert (res.skipped_by_date, res.undated) == (0, 0)
