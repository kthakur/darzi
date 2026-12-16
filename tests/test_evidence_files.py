"""Tests of the file-tree reader and the text extraction (docs/SPEC.md 16, E-5).

Each test builds synthetic files in `tmp_path`: docx with python-docx, pptx and
xlsx as minimal zip files, pdf with `tests/pdf_fakes.py`. Each file is treated
as hostile: the reader follows no link, reads no byte outside the source
folder, and bounds the bytes, the zip entries and the text it reads.
"""

from __future__ import annotations

import io
import logging
import os
import zipfile
import zlib
from datetime import UTC, datetime
from pathlib import Path

import docx
import pypdf
import pytest

from darzi.evidence import Item, ReadResult
from darzi.evidence import extract as extract_module
from darzi.evidence import read_files as read_files_module
from darzi.evidence.config import HoldRule, SourceConfig
from darzi.evidence.extract import ExtractError, extract_text
from darzi.evidence.read_files import read_files
from darzi.evidence.rules import Decision
from tests.pdf_fakes import pdf_bytes

CREDS = HoldRule("creds", ("passwords",), ("name",), True)
PAY = HoldRule("pay", ("salary",), ("name", "body"), False)
HR = HoldRule("hr", ("hr",), ("folder",), False)

P = "http://schemas.openxmlformats.org/presentationml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
CORE = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    "<cp:coreProperties "
    'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/'
    'core-properties" '
    'xmlns:dc="http://purl.org/dc/elements/1.1/" '
    'xmlns:dcterms="http://purl.org/dc/terms/" '
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
    "<dc:creator>Test Person</dc:creator>"
    "<cp:lastModifiedBy>Acme Editor</cp:lastModifiedBy>"
    '<dcterms:created xsi:type="dcterms:W3CDTF">2025-01-02T03:04:05Z'
    "</dcterms:created>"
    '<dcterms:modified xsi:type="dcterms:W3CDTF">2025-02-03T04:05:06Z'
    "</dcterms:modified>"
    "</cp:coreProperties>"
)
BOMB_DTD = (
    '<?xml version="1.0"?>\n'
    '<!DOCTYPE lol [<!ENTITY lol "lol">'
    '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
)


def slide(text: str) -> str:
    return (
        f'<p:sld xmlns:p="{P}" xmlns:a="{A}"><p:cSld><p:spTree><p:sp><p:txBody>'
        f"<a:p><a:r><a:t>{text}</a:t></a:r></a:p>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )


def zip_bytes(parts: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)
    return buf.getvalue()


def pptx(slides: dict[int, str], core: str | None = CORE) -> bytes:
    parts: dict[str, str | bytes] = {
        f"ppt/slides/slide{n}.xml": slide(t) for n, t in slides.items()
    }
    if core is not None:
        parts["docProps/core.xml"] = core
    return zip_bytes(parts)


def xlsx(strings: list[str]) -> bytes:
    items = "".join(f"<si><t>{s}</t></si>" for s in strings)
    return zip_bytes(
        {
            "xl/sharedStrings.xml": f'<sst xmlns="{S}">{items}</sst>',
            "docProps/core.xml": CORE,
        }
    )


def docx_bytes(text: str, author: str = "Test Person") -> bytes:
    document = docx.Document()
    for para in text.split("\n\n"):
        document.add_paragraph(para)
    document.core_properties.author = author
    document.core_properties.last_modified_by = "Acme Editor"
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


def put(root: Path, rel: str, data: bytes) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def source(root: Path, *include: str, kind: str = "files") -> SourceConfig:
    return SourceConfig(
        id="files-test",
        kind=kind,  # type: ignore[arg-type]
        path=root,
        include=include or ("work", "work/*"),
        owner_addresses=("test.person@example.com",),
    )


def read(
    root: Path,
    rules: tuple[HoldRule, ...] = (),
    decisions: tuple[Decision, ...] = (),
    text_limit: int = 20000,
    include: tuple[str, ...] = (),
) -> ReadResult:
    return read_files(source(root, *include), rules, decisions, text_limit)


def by_ref(res: ReadResult) -> dict[str, Item]:
    return {i.ref: i for i in res.items}


# --- extract_text -------------------------------------------------------------


def test_pptx_text_in_slide_order(tmp_path: Path) -> None:
    f = put(tmp_path, "deck.pptx", pptx({2: "B", 10: "C", 1: "A"}))
    text, _ = extract_text(f)
    assert text.split() == ["A", "B", "C"]


def test_docx_creator_metadata(tmp_path: Path) -> None:
    f = put(tmp_path, "plan.docx", docx_bytes("The Acme widget plan."))
    text, meta = extract_text(f)
    assert "The Acme widget plan." in text
    assert meta["creator"] == "Test Person"
    assert meta["last_modified_by"] == "Acme Editor"


def test_pptx_and_xlsx_metadata_from_core_xml(tmp_path: Path) -> None:
    f = put(tmp_path, "deck.pptx", pptx({1: "A"}))
    _, meta = extract_text(f)
    assert meta == {
        "creator": "Test Person",
        "last_modified_by": "Acme Editor",
        "created": "2025-01-02T03:04:05Z",
        "modified": "2025-02-03T04:05:06Z",
    }


def test_xlsx_shared_strings(tmp_path: Path) -> None:
    f = put(tmp_path, "sheet.xlsx", xlsx(["Region", "Acme West"]))
    text, meta = extract_text(f)
    assert text.splitlines() == ["Region", "Acme West"]
    assert meta["creator"] == "Test Person"


def test_pdf_text(tmp_path: Path) -> None:
    f = put(tmp_path, "report.pdf", pdf_bytes(["Acme quarterly report"]))
    text, _ = extract_text(f)
    assert "Acme quarterly report" in text


def test_txt_and_md_text(tmp_path: Path) -> None:
    t = put(tmp_path, "notes.txt", "Café notes".encode())
    m = put(tmp_path, "readme.md", b"# Acme\n")
    assert extract_text(t) == ("Café notes", {})
    assert extract_text(m) == ("# Acme\n", {})


def test_other_type_is_not_read(tmp_path: Path) -> None:
    f = put(tmp_path, "design.sketch", b"x")
    f.chmod(0)
    assert extract_text(f) == ("", {})


def test_text_is_cut_to_the_limit(tmp_path: Path) -> None:
    f = put(tmp_path, "long.txt", b"a" * 5000)
    text, _ = extract_text(f, limit=100)
    assert text == "a" * 100


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("broken.docx", b"PK\x03\x04 not a zip"),
        ("broken.pptx", b"not a zip"),
        ("broken.xlsx", zip_bytes({"xl/sharedStrings.xml": "<sst><si>"})),
        ("broken.pdf", b"%PDF-1.4 broken"),
    ],
)
def test_corrupt_file_raises_extract_error(
    tmp_path: Path, name: str, data: bytes
) -> None:
    f = put(tmp_path, name, data)
    with pytest.raises(ExtractError):
        extract_text(f)


# --- read_files ---------------------------------------------------------------


def test_reads_included_folders_with_ref_title_folder_date(tmp_path: Path) -> None:
    put(tmp_path, "work/a.txt", b"alpha")
    put(tmp_path, "work/sub/b.md", b"beta")
    put(tmp_path, "private/c.txt", b"gamma")
    stamp = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
    os.utime(tmp_path / "work/a.txt", (stamp, stamp))
    res = read(tmp_path)
    assert res.errors == []
    items = by_ref(res)
    assert sorted(items) == ["work/a.txt", "work/sub/b.md"]
    a = items["work/a.txt"]
    assert (a.kind, a.title, a.folder, a.path) == (
        "file",
        "a.txt",
        "work",
        "work/a.txt",
    )
    assert a.date == "2026-01-01T00:00:00Z"
    assert (a.status, a.text, a.source) == ("indexed", "alpha", "files-test")
    assert items["work/sub/b.md"].folder == "work/sub"


def test_people_are_creator_and_last_modified_by(tmp_path: Path) -> None:
    put(tmp_path, "work/plan.docx", docx_bytes("Plan"))
    (item,) = read(tmp_path).items
    assert item.people == "Test Person, Acme Editor"


def test_never_open_file_is_held_without_reading(tmp_path: Path) -> None:
    f = tmp_path / "work" / "passwords.txt"
    f.parent.mkdir()
    f.write_text("x")
    f.chmod(0)
    res = read(tmp_path, rules=(CREDS,))
    assert res.items[0].status == "held" and res.errors == []
    assert res.items[0].text == "" and res.items[0].rule == "creds"


def test_never_open_with_read_decision_still_does_not_open(tmp_path: Path) -> None:
    f = put(tmp_path, "work/passwords.txt", b"secret")
    f.chmod(0)
    decision = Decision("files-test", "creds", "*", "read")
    res = read(tmp_path, rules=(CREDS,), decisions=(decision,))
    assert res.errors == []
    assert (res.items[0].status, res.items[0].text) == ("indexed", "")


def test_never_open_rule_wins_over_an_earlier_rule(tmp_path: Path) -> None:
    f = put(tmp_path, "work/salary passwords.txt", b"secret")
    f.chmod(0)
    read_pay = Decision("files-test", "pay", "*", "read")
    res = read(tmp_path, rules=(PAY, CREDS), decisions=(read_pay,))
    assert res.errors == []
    assert (res.items[0].status, res.items[0].rule) == ("held", "creds")


def test_body_rule_holds_and_decisions_apply(tmp_path: Path) -> None:
    put(tmp_path, "work/letter.txt", b"Your salary is 100.")
    put(tmp_path, "work/other.txt", b"Plain notes.")
    res = read(tmp_path, rules=(PAY,))
    items = by_ref(res)
    assert (items["work/letter.txt"].status, items["work/letter.txt"].text) == (
        "held",
        "",
    )
    assert items["work/other.txt"].status == "indexed"
    drop = Decision("files-test", "pay", "*", "drop")
    assert [i.ref for i in read(tmp_path, (PAY,), (drop,)).items] == ["work/other.txt"]


def test_folder_rule(tmp_path: Path) -> None:
    put(tmp_path, "work/hr/review.txt", b"notes")
    (item,) = read(tmp_path, rules=(HR,)).items
    assert (item.status, item.rule) == ("held", "hr")


def test_corrupt_files_give_error_rows(tmp_path: Path) -> None:
    put(tmp_path, "work/broken.docx", b"PK\x03\x04 broken")
    put(tmp_path, "work/broken.pptx", b"not a zip")
    put(tmp_path, "work/broken.pdf", b"%PDF-1.4 broken")
    put(tmp_path, "work/good.txt", b"fine")
    res = read(tmp_path)
    items = by_ref(res)
    assert len(items) == 4
    broken = [i for i in res.items if i.ref != "work/good.txt"]
    assert len(broken) == 3
    assert all(i.error and i.text == "" for i in broken)
    assert sorted(path for path, _ in res.errors) == [
        "work/broken.docx",
        "work/broken.pdf",
        "work/broken.pptx",
    ]
    assert items["work/good.txt"].text == "fine"
    assert all(r.endswith("Fix or remove the file.") for _, r in res.errors)


def test_unreadable_file_is_an_error_not_a_crash(tmp_path: Path) -> None:
    f = put(tmp_path, "work/locked.txt", b"x")
    f.chmod(0)
    res = read(tmp_path)
    assert [p for p, _ in res.errors] == ["work/locked.txt"]
    assert res.items[0].error and res.items[0].text == ""


def test_unknown_type_is_metadata_only_indexed(tmp_path: Path) -> None:
    f = put(tmp_path, "work/design.sketch", b"x")
    f.chmod(0)
    res = read(tmp_path)
    assert res.errors == []
    (item,) = res.items
    assert (item.status, item.text, item.title) == ("indexed", "", "design.sketch")


def test_text_limit_cuts_text(tmp_path: Path) -> None:
    put(tmp_path, "work/long.txt", b"b" * 500)
    (item,) = read(tmp_path, text_limit=10).items
    assert item.text == "b" * 10


def test_hold_rule_sees_text_after_the_limit(tmp_path: Path) -> None:
    put(tmp_path, "work/long.txt", b"plain words " * 3000 + b"salary")
    put(tmp_path, "work/deck.pptx", pptx({1: "plain " * 5000, 2: "salary"}))
    res = read(tmp_path, rules=(PAY,))
    assert res.errors == []
    for item in res.items:
        assert (item.status, item.rule, item.text) == ("held", "pay", "")


def test_text_too_long_to_check_holds_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(read_files_module, "HOLD_TEXT_LIMIT", 100)
    put(tmp_path, "work/long.txt", b"a" * 101)
    put(tmp_path, "work/short.txt", b"a" * 99)
    res = read(tmp_path, rules=(PAY,))
    assert res.errors == []
    items = by_ref(res)
    long = items["work/long.txt"]
    assert (long.status, long.rule, long.text) == ("held", "text-too-long", "")
    assert "decide to release" in long.error
    assert items["work/short.txt"].status == "indexed"
    release = Decision("files-test", "text-too-long", "*", "read")
    released = by_ref(read(tmp_path, (PAY,), (release,), text_limit=10))
    assert released["work/long.txt"].status == "indexed"
    assert released["work/long.txt"].text == "a" * 10


def test_a_real_rule_wins_over_text_too_long(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(read_files_module, "HOLD_TEXT_LIMIT", 100)
    put(tmp_path, "work/long.txt", b"salary " + b"a" * 200)
    release = Decision("files-test", "text-too-long", "*", "read")
    for decisions in ((), (release,)):
        (item,) = read(tmp_path, (PAY,), decisions).items
        assert (item.status, item.rule, item.text) == ("held", "pay", "")


def test_early_stop_one_character_short_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The collector counts one line break for each line, so it stops with 99
    # characters of text at a limit of 100. The hold word comes after the cut.
    monkeypatch.setattr(read_files_module, "HOLD_TEXT_LIMIT", 100)
    put(tmp_path, "work/edge.xlsx", xlsx(["a" * 99, "Your salary is 9999"]))
    put(tmp_path, "work/fit.xlsx", xlsx(["a" * 99]))
    put(tmp_path, "work/deck.pptx", pptx({1: "a" * 99, 2: "Your salary is 9999"}))
    put(tmp_path, "work/plan.docx", docx_bytes("a" * 99 + "\n\nYour salary is 9999"))
    res = read(tmp_path, rules=(PAY,))
    assert res.errors == []
    items = by_ref(res)
    for ref in ("work/edge.xlsx", "work/deck.pptx", "work/plan.docx"):
        item = items[ref]
        assert (item.status, item.rule, item.text) == ("held", "text-too-long", "")
        assert "decide to release" in item.error
    assert items["work/fit.xlsx"].status == "indexed"


def test_bom_and_wide_characters_cut_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A BOM and `limit` 4-byte characters fill the bytes that are decoded
    # exactly, so the hold word after them is never decoded.
    monkeypatch.setattr(read_files_module, "HOLD_TEXT_LIMIT", 100)
    wide = b"\xef\xbb\xbf" + "\U0001f600".encode() * 100
    put(tmp_path, "work/wide.txt", wide + b" salary")
    put(tmp_path, "work/fit.txt", wide)
    items = by_ref(read(tmp_path, rules=(PAY,)))
    cut = items["work/wide.txt"]
    assert (cut.status, cut.rule, cut.text) == ("held", "text-too-long", "")
    assert "decide to release" in cut.error
    assert items["work/fit.txt"].status == "indexed"


PAY_TEXT = "Your salary is 9999 at Acme"


@pytest.mark.parametrize(
    "encoding", ["utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-8-sig"]
)
def test_text_with_a_bom_decodes(tmp_path: Path, encoding: str) -> None:
    # Python writes a BOM for "utf-16", "utf-32" and "utf-8-sig". For the
    # "-le" and "-be" names, the test adds the BOM itself.
    bom = {"utf-16-le": b"\xff\xfe", "utf-16-be": b"\xfe\xff"}.get(encoding, b"")
    f = put(tmp_path, "note.txt", bom + "Café notes".encode(encoding))
    assert extract_text(f) == ("Café notes", {})


@pytest.mark.parametrize(
    ("bom", "encoding"),
    [
        (b"\xff\xfe", "utf-16-le"),
        (b"\xfe\xff", "utf-16-be"),
        (b"\xff\xfe\x00\x00", "utf-32-le"),
        (b"\x00\x00\xfe\xff", "utf-32-be"),
    ],
)
def test_wide_text_with_a_bom_is_held_by_the_real_rule(
    tmp_path: Path, bom: bytes, encoding: str
) -> None:
    put(tmp_path, "work/note.txt", bom + PAY_TEXT.encode(encoding))
    put(tmp_path, "work/plain.txt", bom + "Acme notes".encode(encoding))
    res = read(tmp_path, rules=(PAY,))
    assert res.errors == []
    items = by_ref(res)
    note = items["work/note.txt"]
    assert (note.status, note.rule, note.text) == ("held", "pay", "")
    plain = items["work/plain.txt"]
    assert (plain.status, plain.text) == ("indexed", "Acme notes")


@pytest.mark.parametrize(
    "data",
    [
        PAY_TEXT.encode("utf-16-le"),
        PAY_TEXT.encode("utf-16-be"),
        b"Your salary \xff\xfe is 9999",
        b"Acme \xc3 notes",
        b"Acme\x00notes",
    ],
    ids=["utf16-le-no-bom", "utf16-be-no-bom", "bad-utf8", "cut-utf8", "nul"],
)
def test_text_that_does_not_decode_is_held_as_unreadable(
    tmp_path: Path, data: bytes
) -> None:
    put(tmp_path, "work/note.txt", data)
    res = read(tmp_path, rules=(PAY,))
    assert res.errors == []
    (item,) = res.items
    assert (item.status, item.rule, item.text) == ("held", "unreadable-text", "")
    assert "decide to release" in item.error
    release = Decision("files-test", "unreadable-text", "*", "read")
    (released,) = read(tmp_path, (PAY,), (release,)).items
    assert (released.status, released.rule) == ("indexed", "unreadable-text")
    assert "\x00" not in released.text and "salary" not in released.text


def test_a_real_rule_wins_over_unreadable_text(tmp_path: Path) -> None:
    put(tmp_path, "work/salary.txt", PAY_TEXT.encode("utf-16-le"))
    put(tmp_path, "work/hr/note.txt", b"Acme \xff notes")
    release = Decision("files-test", "unreadable-text", "*", "read")
    for decisions in ((), (release,)):
        items = by_ref(read(tmp_path, (PAY, HR), decisions))
        pay = items["work/salary.txt"]
        assert (pay.status, pay.rule, pay.text) == ("held", "pay", "")
        hr = items["work/hr/note.txt"]
        assert (hr.status, hr.rule, hr.text) == ("held", "hr", "")


AMBIGUOUS = "Salary slip for Test Person, café naïve résumé".encode()


@pytest.mark.parametrize(
    "data",
    [
        b"\xff\xfe" + AMBIGUOUS,
        b"\xfe\xff" + AMBIGUOUS,
        b"\xff\xfeAcme notes\r\n",
        b"\xff\xfe" + " ab".encode("utf-16-le"),
        b"\xff\xfe\x00\x00" + "\U000f0000\U000f0001\U000f0002".encode("utf-32-le"),
    ],
    ids=["utf16-le-bom-utf8", "utf16-be-bom-utf8", "short", "private-use", "utf32"],
)
def test_ambiguous_bom_text_is_held_as_unreadable(tmp_path: Path, data: bytes) -> None:
    assert len(AMBIGUOUS) % 2 == 0
    put(tmp_path, "work/note.txt", data)
    res = read(tmp_path, rules=(PAY,))
    assert res.errors == []
    (item,) = res.items
    assert (item.status, item.rule, item.text) == ("held", "unreadable-text", "")
    assert "decide to release" in item.error


@pytest.mark.parametrize(
    ("bom", "encoding"),
    [
        (b"\xff\xfe", "utf-16-le"),
        (b"\xfe\xff", "utf-16-be"),
        (b"\xff\xfe\x00\x00", "utf-32-le"),
        (b"\x00\x00\xfe\xff", "utf-32-be"),
    ],
)
@pytest.mark.parametrize(
    "text",
    [
        "Acme notes\nTest Person, 555-0100\n",
        "Café naïve résumé at Acme",
        "Przegląd łączy w Acme",
        "Заметки Acme",
        "Acme 会议记录",
    ],
)
def test_real_wide_text_with_a_bom_is_still_indexed(
    tmp_path: Path, bom: bytes, encoding: str, text: str
) -> None:
    put(tmp_path, "work/note.txt", bom + text.encode(encoding))
    (item,) = read(tmp_path, rules=(PAY,)).items
    assert (item.status, item.rule, item.text) == ("indexed", "", text)


def test_plain_utf8_is_still_indexed(tmp_path: Path) -> None:
    put(tmp_path, "work/note.txt", "Café notes at Acme".encode())
    (item,) = read(tmp_path, rules=(PAY,)).items
    assert (item.status, item.rule, item.text) == ("indexed", "", "Café notes at Acme")


@pytest.mark.parametrize(
    ("bom", "encoding"),
    [
        (b"\xff\xfe", "utf-16-le"),
        (b"\xfe\xff", "utf-16-be"),
        (b"\xff\xfe\x00\x00", "utf-32-le"),
        (b"\x00\x00\xfe\xff", "utf-32-be"),
    ],
)
def test_wide_text_cut_at_the_limit_is_held(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bom: bytes,
    encoding: str,
) -> None:
    # 100 characters fit; the hold word after them is never decoded. In
    # UTF-16, the cut of "split.txt" falls inside a surrogate pair: that must
    # not fail open, and it is not a decode error.
    monkeypatch.setattr(read_files_module, "HOLD_TEXT_LIMIT", 100)
    smile = "\U0001f600"
    texts = {
        "fit": "a" * 100,
        "fit-wide": smile * 100,
        "words": "a" * 100 + " salary",
        "wide": smile * 101 + " salary",
        "split": "a" + smile * 100 + " salary",
    }
    for name, text in texts.items():
        put(tmp_path, f"work/{name}.txt", bom + text.encode(encoding))
    items = by_ref(read(tmp_path, rules=(PAY,)))
    assert items["work/fit.txt"].status == "indexed"
    assert items["work/fit-wide.txt"].status == "indexed"
    for name in ("words", "wide", "split"):
        cut = items[f"work/{name}.txt"]
        assert (cut.status, cut.rule, cut.text) == ("held", "text-too-long", "")
        assert "decide to release" in cut.error


def test_nul_in_pdf_text_is_held_as_unreadable(tmp_path: Path) -> None:
    put(tmp_path, "work/nul.pdf", pdf_bytes(["s\x00a\x00l\x00a\x00r\x00y"]))
    # pypdf gives the NUL bytes of this PDF string as NUL characters.
    (item,) = read(tmp_path, rules=(PAY,)).items
    assert (item.status, item.rule, item.text) == ("held", "unreadable-text", "")
    assert "NUL" in item.error and "decide to release" in item.error


@pytest.mark.parametrize("nul", ["&#0;", "\x00"])
def test_nul_in_xml_text_is_refused(tmp_path: Path, nul: str) -> None:
    # XML 1.0 has no NUL character: the reader refuses the part as not valid.
    put(tmp_path, "sheet.xlsx", xlsx([f"Acme{nul}notes"]))
    with pytest.raises(ExtractError, match="not valid XML"):
        extract_text(tmp_path / "sheet.xlsx")


def test_pdf_page_limit_stop_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(extract_module, "MAX_PDF_PAGES", 2)
    lines = [f"Acme line {n}" for n in range(5)]
    put(tmp_path, "work/pages.pdf", pdf_bytes(lines, lines_per_page=1))
    put(tmp_path, "work/two.pdf", pdf_bytes(lines[:2], lines_per_page=1))
    pay = ["Your salary is 9999", *lines]
    put(tmp_path, "work/pay.pdf", pdf_bytes(pay, lines_per_page=1))
    res = read(tmp_path, rules=(PAY,))
    assert res.errors == []
    items = by_ref(res)
    stop = items["work/pages.pdf"]
    assert (stop.status, stop.rule, stop.text) == ("held", "text-too-long", "")
    assert "page" in stop.error and "decide to release" in stop.error
    assert items["work/two.pdf"].status == "indexed"
    assert (items["work/pay.pdf"].status, items["work/pay.pdf"].rule) == (
        "held",
        "pay",
    )
    release = Decision("files-test", "text-too-long", "*", "read")
    released = by_ref(read(tmp_path, (PAY,), (release,)))
    assert released["work/pages.pdf"].status == "indexed"
    assert "Acme line 1" in released["work/pages.pdf"].text


def test_pdf_empty_page_stop_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(extract_module, "MAX_EMPTY_PDF_PAGES", 2)
    put(tmp_path, "work/scan.pdf", pdf_bytes([" ", " ", "Acme"], lines_per_page=1))
    put(tmp_path, "work/blank.pdf", pdf_bytes([" ", " "], lines_per_page=1))
    items = by_ref(read(tmp_path, rules=(PAY,)))
    scan = items["work/scan.pdf"]
    assert (scan.status, scan.rule) == ("held", "text-too-long")
    assert "empty pages" in scan.error and "decide to release" in scan.error
    assert items["work/blank.pdf"].status == "indexed"


def test_broken_pdf_writes_no_pypdf_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    put(tmp_path, "work/broken.pdf", b"%PDF-1.4 broken")
    put(tmp_path, "work/cut.pdf", pdf_bytes(["Acme"])[:-20])
    res = read(tmp_path)
    assert len(res.items) == 2
    assert [r.name for r in caplog.records if r.name.startswith("pypdf")] == []
    captured = capsys.readouterr()
    assert "EOF" not in captured.err and "EOF" not in captured.out
    assert logging.getLogger("pypdf").propagate is True


def test_text_after_a_read_decision_is_cut_for_storage(tmp_path: Path) -> None:
    put(tmp_path, "work/long.txt", b"plain words " * 3000 + b"salary")
    read_all = Decision("files-test", "pay", "*", "read")
    (item,) = read(tmp_path, (PAY,), (read_all,), text_limit=100).items
    assert (item.status, item.rule) == ("indexed", "pay")
    assert item.text == ("plain words " * 10)[:100]


def test_missing_folder_and_wrong_kind_are_errors(tmp_path: Path) -> None:
    res = read(tmp_path / "nope")
    assert res.items == [] and len(res.errors) == 1
    assert res.failed is True
    wrong = read_files(source(tmp_path, kind="mail"), (), (), 100)
    assert wrong.items == [] and "not files" in wrong.errors[0][1]
    assert wrong.failed is True
    assert wrong.errors[0][1].endswith("Fix the kind in facts.toml.")


def test_refs_are_unique_and_order_is_stable(tmp_path: Path) -> None:
    for name in ("b.txt", "a.txt", "c/z.txt", "c/a.txt"):
        put(tmp_path, f"work/{name}", b"x")
    first = [i.ref for i in read(tmp_path).items]
    assert first == [i.ref for i in read(tmp_path).items]
    assert len(first) == len(set(first)) == 4


# --- hostile files --------------------------------------------------------------


def test_linked_file_is_refused_and_not_read(tmp_path: Path) -> None:
    outside = put(tmp_path, "outside/secret.txt", b"outside text")
    root = tmp_path / "src"
    (root / "work").mkdir(parents=True)
    (root / "work" / "link.txt").symlink_to(outside)
    res = read(root)
    assert res.items == []
    assert [p for p, _ in res.errors] == ["work/link.txt"]
    assert "link" in res.errors[0][1]


def test_extract_text_does_not_open_a_link(tmp_path: Path) -> None:
    outside = put(tmp_path, "outside/secret.txt", b"outside text")
    link = tmp_path / "link.txt"
    link.symlink_to(outside)
    with pytest.raises(ExtractError, match="cannot be opened"):
        extract_text(link)


def test_linked_folder_is_refused_and_not_walked(tmp_path: Path) -> None:
    put(tmp_path, "outside/secret.txt", b"outside text")
    root = tmp_path / "src"
    (root / "work").mkdir(parents=True)
    (root / "work" / "sub").symlink_to(tmp_path / "outside")
    res = read(root)
    assert res.items == []
    assert [p for p, _ in res.errors] == ["work/sub"]


def test_fifo_is_refused_without_a_hang(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    os.mkfifo(tmp_path / "work" / "pipe.txt")
    res = read(tmp_path)
    assert res.items == []
    assert [p for p, _ in res.errors] == ["work/pipe.txt"]


def test_too_large_file_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(extract_module, "MAX_FILE_BYTES", 100)
    put(tmp_path, "work/big.txt", b"c" * 101)
    put(tmp_path, "work/small.txt", b"c" * 100)
    res = read(tmp_path)
    assert [p for p, _ in res.errors] == ["work/big.txt"]
    assert "too large" in res.errors[0][1]
    assert by_ref(res)["work/small.txt"].text == "c" * 100


def test_zip_bomb_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extract_module, "MAX_UNZIPPED_BYTES", 10_000)
    big = slide("A" * 20_000)
    put(tmp_path, "work/bomb.pptx", zip_bytes({"ppt/slides/slide1.xml": big}))
    res = read(tmp_path)
    assert [p for p, _ in res.errors] == ["work/bomb.pptx"]
    assert "unzipped" in res.errors[0][1]


def test_zip_with_too_many_entries_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(extract_module, "MAX_ZIP_ENTRIES", 5)
    parts: dict[str, str | bytes] = {f"x/{n}.bin": b"" for n in range(6)}
    put(tmp_path, "work/many.xlsx", zip_bytes(parts))
    res = read(tmp_path)
    assert [p for p, _ in res.errors] == ["work/many.xlsx"]
    assert "entries" in res.errors[0][1]


@pytest.mark.parametrize("name", ["deck.pptx", "sheet.xlsx", "plan.docx"])
def test_xml_with_a_dtd_is_refused(tmp_path: Path, name: str) -> None:
    if name == "plan.docx":
        with zipfile.ZipFile(io.BytesIO(docx_bytes("Plan"))) as z:
            parts: dict[str, str | bytes] = {n: z.read(n) for n in z.namelist()}
        body = parts["word/document.xml"]
        assert isinstance(body, bytes)
        head, _, rest = body.partition(b"?>")
        parts["word/document.xml"] = BOMB_DTD.encode() + rest.lstrip()
        assert head
        data = zip_bytes(parts)
    elif name == "deck.pptx":
        data = zip_bytes({"ppt/slides/slide1.xml": BOMB_DTD + slide("&lol2;")})
    else:
        data = zip_bytes({"xl/sharedStrings.xml": BOMB_DTD + "<sst/>"})
    f = put(tmp_path, name, data)
    with pytest.raises(ExtractError, match="DTD"):
        extract_text(f)


def flate_pdf(content: bytes) -> bytes:
    """Return a one-page PDF whose content stream is `content`, compressed."""
    packed = zlib.compress(content, 9)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 3 0 R >> >> /Contents 5 0 R >>",
        f"<< /Length {len(packed)} /Filter /FlateDecode >>\nstream\n".encode()
        + packed
        + b"\nendstream",
    ]
    out = b"%PDF-1.4\n"
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return out


def test_pdf_flate_stream_is_read(tmp_path: Path) -> None:
    f = put(tmp_path, "small.pdf", flate_pdf(b"BT /F1 10 Tf 50 760 Td (Acme) Tj ET"))
    assert "Acme" in extract_text(f)[0]


def test_pdf_stream_that_inflates_past_the_limit_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(extract_module, "MAX_UNZIPPED_BYTES", 100_000)
    content = b"BT /F1 10 Tf 50 760 Td (Acme) Tj ET\n" + b" " * 2_000_000
    data = flate_pdf(content)
    assert len(data) < 10_000
    put(tmp_path, "work/bomb.pdf", data)
    put(tmp_path, "work/good.txt", b"fine")
    res = read(tmp_path)
    assert [p for p, _ in res.errors] == ["work/bomb.pdf"]
    assert "limit" in res.errors[0][1]
    assert by_ref(res)["work/good.txt"].text == "fine"


def test_pdf_limits_are_restored_after_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = pypdf.Configuration()
    monkeypatch.setattr(extract_module, "MAX_UNZIPPED_BYTES", 100_000)
    f = put(tmp_path, "bomb.pdf", flate_pdf(b" " * 2_000_000))
    with pytest.raises(ExtractError):
        extract_text(f)
    from pypdf._configuration import get_configuration

    assert get_configuration() == before


def test_pdf_stops_after_50_empty_pages(tmp_path: Path) -> None:
    lines = [" "] * 50 + ["Acme late text"]
    f = put(tmp_path, "scan.pdf", pdf_bytes(lines, lines_per_page=1))
    text, _ = extract_text(f)
    assert "Acme late text" not in text
    lines = [" "] * 49 + ["Acme late text"]
    f = put(tmp_path, "scan2.pdf", pdf_bytes(lines, lines_per_page=1))
    assert "Acme late text" in extract_text(f)[0]


def test_pdf_reads_no_more_than_max_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(extract_module, "MAX_PDF_PAGES", 2)
    lines = [f"Acme line {n}" for n in range(5)]
    f = put(tmp_path, "pages.pdf", pdf_bytes(lines, lines_per_page=1))
    text, _ = extract_text(f)
    assert "Acme line 1" in text and "Acme line 2" not in text


def test_pdf_reads_no_more_than_the_limit(tmp_path: Path) -> None:
    lines = [f"Acme line {n}" for n in range(400)]
    f = put(tmp_path, "long.pdf", pdf_bytes(lines, lines_per_page=10))
    text, _ = extract_text(f, limit=50)
    assert len(text) <= 50
