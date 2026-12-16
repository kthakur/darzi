"""Text extraction for the file-tree reader (docs/SPEC.md section 16, E-5).

Each file is hostile: it can come from a download or an attachment. The
extraction opens no link, reads at most MAX_FILE_BYTES of a file, refuses a
zip with more than MAX_ZIP_ENTRIES entries or more than MAX_UNZIPPED_BYTES
when unzipped, refuses each XML part with a DTD (so no entity is expanded and
no external entity is read), and returns at most `limit` characters of text.
It runs no program and makes no network call.
"""

import codecs
import contextlib
import io
import logging
import os
import re
import stat
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from xml.parsers import expat

import docx
import pypdf
from docx.table import Table
from pypdf.errors import LimitReachedError

from darzi.evidence.config import DEFAULT_TEXT_LIMIT

MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_ZIP_ENTRIES = 5000
MAX_UNZIPPED_BYTES = 256 * 1024 * 1024
MAX_PDF_PAGES = 2000
MAX_EMPTY_PDF_PAGES = 50

# The notes of an early stop. The file-tree reader holds a file with one of
# them (when no hold rule matches) and puts the note in `error`.
TOO_LONG_NOTE = "text too long to check hold rules; decide to release"
PDF_PAGES_NOTE = (
    "PDF has more pages than the reader reads; the hold rules did not check "
    "the rest; decide to release"
)
PDF_EMPTY_NOTE = (
    "PDF reading stopped after too many empty pages in a row; the hold rules "
    "did not check the rest; decide to release"
)
# The notes of text that the hold rules cannot check. The file-tree reader
# holds a file with one of them (when no hold rule matches) with the rule
# `unreadable-text`, and keeps no text of it.
DECODE_NOTE = (
    "text does not decode as UTF-8, or as UTF-16 or UTF-32 with a byte-order "
    "mark, so the hold rules cannot check it; save it as UTF-8 or decide to "
    "release"
)
NUL_NOTE = (
    "text has a NUL character (a wrong encoding, or not a text file), so the "
    "hold rules cannot check it; save it as UTF-8 or decide to release"
)
BOM_NOTE = (
    "text has a UTF-16 or UTF-32 byte-order mark, but its bytes also read as "
    "UTF-8 text, or most of its characters are unassigned or private use, so "
    "the hold rules cannot check it; save it as UTF-8 or decide to release"
)
UNREADABLE_NOTES = (DECODE_NOTE, NUL_NOTE, BOM_NOTE)

_BOMS = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)

# The pypdf settings that bound bytes. Each one gets at most MAX_UNZIPPED_BYTES.
_PDF_BYTE_LIMITS = (
    "maximum_declared_stream_length",
    "array_based_stream_maximum_output_length",
    "jbig2_maximum_output_length",
    "lzw_maximum_output_length",
    "run_length_maximum_output_length",
    "zlib_maximum_output_length",
    "brotli_maximum_output_length",
    "image_maximum_buffer_size",
    "stream_decoding_work_maximum_length",
    "xmp_maximum_input_length",
    "xfa_decoding_work_maximum_length",
)

TEXT_SUFFIXES = (".txt", ".md")
ZIP_SUFFIXES = (".docx", ".pptx", ".xlsx")
SUFFIXES = (*TEXT_SUFFIXES, *ZIP_SUFFIXES, ".pdf")

_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_CHUNK = 1024 * 1024
_XML_PARTS = (".xml", ".rels")
_SLIDE = re.compile(r"^ppt/slides/slide(\d+)\.xml$")
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_CORE = "docProps/core.xml"
_CORE_KEYS = (
    ("creator", "{http://purl.org/dc/elements/1.1/}creator"),
    (
        "last_modified_by",
        "{http://schemas.openxmlformats.org/package/2006/metadata/core-properties}"
        "lastModifiedBy",
    ),
    ("created", "{http://purl.org/dc/terms/}created"),
    ("modified", "{http://purl.org/dc/terms/}modified"),
)


class ExtractError(Exception):
    """A file that cannot be read, is corrupt, or is over a limit.

    The message completes the sentence "The file <path> ...".
    """


class _HasDtd(Exception):
    """An XML part has a DTD."""


def can_extract(name: str) -> bool:
    """Return True when the type of the file `name` gives text."""
    return PurePosixPath(name).suffix.lower() in SUFFIXES


def _read_fd(fd: int) -> bytes:
    """Return the bytes of the open file `fd`, or raise ExtractError.

    Only a regular file is read, and only up to MAX_FILE_BYTES.
    """
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise ExtractError("is not a regular file. The reader does not read it")
    limit = MAX_FILE_BYTES
    if info.st_size > limit:
        raise ExtractError(f"is too large: more than {limit} bytes")
    chunks: list[bytes] = []
    size = 0
    while size <= limit:
        chunk = os.read(fd, min(_CHUNK, limit + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    if size > limit:
        raise ExtractError(f"is too large: more than {limit} bytes")
    return b"".join(chunks)


def read_bytes(name: str, dir_fd: int | None = None) -> bytes:
    """Return the bytes of the file `name`, or raise ExtractError.

    `name` is relative to the open folder `dir_fd` when it is given. The open
    does not follow a link in the last part of the path, and does not wait
    for a pipe.
    """
    try:
        fd = os.open(name, _OPEN_FLAGS, dir_fd=dir_fd)
    except OSError as exc:
        raise ExtractError(f"cannot be opened: {exc.strerror}") from exc
    try:
        return _read_fd(fd)
    except OSError as exc:
        raise ExtractError(f"cannot be read: {exc.strerror}") from exc
    finally:
        os.close(fd)


def _doctype(name: str, sysid: str | None, pubid: str | None, subset: bool) -> None:
    raise _HasDtd


def _refuse_dtd(part: str, data: bytes) -> None:
    """Raise ExtractError when the XML `data` has a DTD or is not valid XML.

    Entities are declared only in a DTD: with no DTD, no entity is expanded
    and no external entity is read.
    """
    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = _doctype
    try:
        parser.Parse(data, True)
    except _HasDtd as exc:
        raise ExtractError(
            f"has the XML part {part} with a DTD. The reader refuses it"
        ) from exc
    except expat.ExpatError as exc:
        raise ExtractError(f"has the XML part {part} that is not valid XML") from exc


def _open_zip(data: bytes) -> zipfile.ZipFile:
    """Return the checked zip of `data`, or raise ExtractError.

    The output of each entry is at most its declared size, so the sum of the
    declared sizes bounds what the zip gives when unzipped.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError) as exc:
        raise ExtractError("is corrupt: it is not a zip file") from exc
    infos = archive.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        raise ExtractError(
            f"has more than {MAX_ZIP_ENTRIES} zip entries. The reader refuses it"
        )
    if sum(i.file_size for i in infos) > MAX_UNZIPPED_BYTES:
        raise ExtractError(
            f"is more than {MAX_UNZIPPED_BYTES} bytes unzipped. The reader refuses it"
        )
    for info in infos:
        if info.filename.lower().endswith(_XML_PARTS):
            _refuse_dtd(info.filename, archive.read(info))
    return archive


def _core(archive: zipfile.ZipFile) -> dict[str, str]:
    """Return the metadata in `docProps/core.xml`, if the zip has it."""
    if _CORE not in archive.namelist():
        return {}
    root = ET.fromstring(archive.read(_CORE))
    meta: dict[str, str] = {}
    for key, tag in _CORE_KEYS:
        found = root.find(tag)
        value = " ".join((found.text or "").split()) if found is not None else ""
        if value:
            meta[key] = value
    return meta


class _Text:
    """Collect lines of text up to `limit` characters.

    `stop` is the note of an early stop: "" when the collector kept all the
    text it was given, else the reason that some text was not read.
    """

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.lines: list[str] = []
        self.size = 0
        self.stop = ""

    @property
    def full(self) -> bool:
        return self.size >= self.limit

    def stop_early(self, note: str = TOO_LONG_NOTE) -> None:
        """Record that the text goes on past the part that was read."""
        if not self.stop:
            self.stop = note

    def add(self, line: str) -> None:
        if not line:
            return
        if self.full:
            self.stop_early()
            return
        self.lines.append(line)
        self.size += len(line) + 1

    def result(self) -> tuple[str, str]:
        """Return the text (at most `limit` characters) and the stop note."""
        text = "\n".join(self.lines)
        if len(text) > self.limit:
            self.stop_early()
        return text[: self.limit], self.stop


def _pptx(archive: zipfile.ZipFile, limit: int) -> tuple[str, str]:
    """Return the text of the `a:t` elements of the slides, in slide order."""
    slides: list[tuple[int, str]] = []
    for name in archive.namelist():
        found = _SLIDE.match(name)
        if found:
            slides.append((int(found.group(1)), name))
    out = _Text(limit)
    for _, name in sorted(slides):
        if out.full:
            # Fail closed: the slides after this one are not read.
            out.stop_early()
            break
        root = ET.fromstring(archive.read(name))
        for para in root.iter(f"{_A}p"):
            out.add("".join(t.text or "" for t in para.iter(f"{_A}t")))
    return out.result()


def _xlsx(archive: zipfile.ZipFile, limit: int) -> tuple[str, str]:
    """Return the shared strings of the workbook, one on each line."""
    name = "xl/sharedStrings.xml"
    if name not in archive.namelist():
        return "", ""
    out = _Text(limit)
    for item in ET.fromstring(archive.read(name)).iter(f"{_S}si"):
        out.add("".join(t.text or "" for t in item.iter(f"{_S}t")))
    return out.result()


def _docx(data: bytes, limit: int) -> tuple[str, str]:
    """Return the paragraphs and table cells of the document, in order.

    python-docx parses with `resolve_entities=False`, and `_open_zip` has
    refused each part with a DTD before.
    """
    out = _Text(limit)
    for block in docx.Document(io.BytesIO(data)).iter_inner_content():
        if out.full:
            # Fail closed: the blocks after this one are not read.
            out.stop_early()
            break
        if isinstance(block, Table):
            for row in block.rows:
                for cell in row.cells:
                    out.add(cell.text)
        else:
            out.add(block.text)
    return out.result()


def _iso(when: datetime | None) -> str:
    if when is None:
        return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pdf_limits() -> dict[str, Any]:
    """Return the pypdf settings for one PDF: no limit above MAX_UNZIPPED_BYTES.

    pypdf checks each limit for each stream. A pypdf default that is lower
    stays. pypdf may not run the external `jbig2dec` program.
    """
    cap = max(1, MAX_UNZIPPED_BYTES)
    default = pypdf.Configuration()
    limits: dict[str, Any] = {
        name: min(cap, getattr(default, name)) for name in _PDF_BYTE_LIMITS
    }
    limits["jbig2dec_binary"] = None
    return limits


@contextlib.contextmanager
def _quiet_pypdf() -> Generator[None]:
    """Keep the log messages of pypdf off the terminal for this block.

    pypdf logs warnings with text from the file (a hostile file can put
    control characters there). Python writes a log message with no handler
    to stderr. In the block, the `pypdf` logger has only a NullHandler and
    does not pass messages up. A corrupt file is still one ExtractError.
    """
    logger = logging.getLogger("pypdf")
    quiet = logging.NullHandler()
    propagate = logger.propagate
    logger.addHandler(quiet)
    logger.propagate = False
    try:
        yield
    finally:
        logger.removeHandler(quiet)
        logger.propagate = propagate


def _pdf(data: bytes, limit: int) -> tuple[str, dict[str, str], str]:
    """Return the text, the metadata and the stop note of a PDF.

    The pypdf limits apply only for this call; pypdf restores its settings
    after. A PDF over a limit raises ExtractError.
    """
    try:
        with _quiet_pypdf(), pypdf.apply_configuration(**_pdf_limits()):
            return _pdf_read(data, limit)
    except LimitReachedError as exc:
        raise ExtractError(
            "is over a size limit of the reader for PDF streams. The reader refuses it"
        ) from exc


def _pdf_read(data: bytes, limit: int) -> tuple[str, dict[str, str], str]:
    """Return the text of the pages, the metadata and the stop note.

    The reader reads up to MAX_PDF_PAGES pages. It stops after
    MAX_EMPTY_PDF_PAGES pages in a row with no text (a scan, for example)
    and keeps the text it has. A stop with pages left gives a stop note.
    """
    reader = pypdf.PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise ExtractError("is an encrypted PDF. The reader cannot read it")
    out = _Text(limit)
    empty = 0
    for number, page in enumerate(reader.pages):
        if out.full:
            out.stop_early()
            break
        if number >= MAX_PDF_PAGES:
            out.stop_early(PDF_PAGES_NOTE)
            break
        if empty >= MAX_EMPTY_PDF_PAGES:
            out.stop_early(PDF_EMPTY_NOTE)
            break
        text = page.extract_text()
        empty = 0 if text.strip() else empty + 1
        out.add(text)
    meta: dict[str, str] = {}
    info = reader.metadata
    if info is not None:
        values = {"creator": info.author or ""}
        for key, attr in (
            ("created", "creation_date"),
            ("modified", "modification_date"),
        ):
            try:
                values[key] = _iso(getattr(info, attr))
            except Exception:  # noqa: BLE001 - a bad date is no date
                values[key] = ""
        meta = {k: " ".join(v.split()) for k, v in values.items() if v.strip()}
    text, stop = out.result()
    return text, meta, stop


def _encoding(data: bytes) -> tuple[str, int]:
    """Return the encoding of the text `data` and the length of its BOM.

    The byte-order mark gives UTF-8, UTF-16 or UTF-32 (little or big
    endian). With no BOM, the text is UTF-8. The UTF-32 LE mark starts with
    the UTF-16 LE mark, so it is checked first.
    """
    for bom, encoding in _BOMS:
        if data.startswith(bom):
            return encoding, len(bom)
    return "utf-8", 0


def _text(data: bytes, limit: int) -> tuple[str, str]:
    """Return up to `limit` characters of the text `data`, and the note.

    Each character of UTF-8, UTF-16 and UTF-32 has at most 4 bytes, so the
    first `limit * 4` bytes after the BOM (`head`) hold at least `limit`
    characters when the file is longer. The text is cut when bytes after
    `head` were not decoded, or when `head` decodes to more than `limit`
    characters. A cut can fall inside a character: those last bytes are not
    a decode error. Text that does not decode gives no text and DECODE_NOTE.
    Wide text (a UTF-16 or UTF-32 mark) whose bytes also read as UTF-8 text,
    or whose characters are mostly unassigned or private use, is ambiguous:
    it gives no text and BOM_NOTE.
    """
    encoding, start = _encoding(data)
    head = data[start : start + limit * 4]
    more = len(data) > start + len(head)
    decoder = codecs.getincrementaldecoder(encoding)(errors="strict")
    try:
        text = decoder.decode(head, final=not more)
    except UnicodeDecodeError:
        return "", DECODE_NOTE
    if encoding != "utf-8" and (
        _also_utf8_text(head, not more, text) or _mostly_unassigned(text)
    ):
        return "", BOM_NOTE
    cut = more or len(text) > limit
    return text[:limit], (TOO_LONG_NOTE if cut else "")


def _also_utf8_text(head: bytes, final: bool, text: str) -> bool:
    """Return True when the wide-text bytes `head` also read as other UTF-8 text.

    `text` is what the UTF-16 or UTF-32 byte-order mark gives. The bytes
    read as UTF-8 text when they decode as UTF-8 and fewer than a quarter of
    those characters are NUL or other control characters (tab, newline and
    carriage return do not count). Real wide text has a NUL or a control
    character in most of its UTF-8 characters, or reads as the same text
    once the NULs are removed. Then the hold rules would check one text
    while the index stores another, so the file is unreadable.
    """
    try:
        other = codecs.getincrementaldecoder("utf-8")(errors="strict").decode(
            head, final=final
        )
    except UnicodeDecodeError:
        return False
    if other.replace("\x00", "") == text:
        return False
    controls = sum(1 for c in other if _is_control(c))
    return controls * 4 < len(other)


def _is_control(char: str) -> bool:
    return char not in "\t\n\r" and (char < " " or "\x7f" <= char <= "\x9f")


def _mostly_unassigned(text: str) -> bool:
    """Return True when most characters of `text` are unassigned or private use.

    White space does not count. Unassigned and private-use code points are
    the Unicode categories Cn and Co.
    """
    shown = [c for c in text if not c.isspace()]
    odd = sum(1 for c in shown if unicodedata.category(c) in ("Cn", "Co"))
    return odd * 2 > len(shown)


def extract_data(name: str, data: bytes, limit: int) -> tuple[str, dict[str, str], str]:
    """Return the text (at most `limit` characters), metadata and stop note.

    `name` gives the type. The stop note is "" when the extraction read all
    of the text. Else it says why it stopped early (the text limit, or a PDF
    page limit), so text that nobody checked is left, or why the hold rules
    cannot check the text (one of UNREADABLE_NOTES; then the text is "").
    Text with a NUL character, of any type, is such text. Raises
    ExtractError for a corrupt file or a file over a limit.
    """
    text, meta, stop = _extract(name, data, limit)
    if "\x00" in text:
        return "", meta, NUL_NOTE
    return text, meta, stop


def _extract(name: str, data: bytes, limit: int) -> tuple[str, dict[str, str], str]:
    """Return the text, the metadata and the stop note: see `extract_data`."""
    suffix = PurePosixPath(name).suffix.lower()
    try:
        if suffix in TEXT_SUFFIXES:
            text, stop = _text(data, limit)
            return text, {}, stop
        if suffix == ".pdf":
            return _pdf(data, limit)
        archive = _open_zip(data)
        with archive:
            meta = _core(archive)
            if suffix == ".pptx":
                text, stop = _pptx(archive, limit)
                return text, meta, stop
            if suffix == ".xlsx":
                text, stop = _xlsx(archive, limit)
                return text, meta, stop
        text, stop = _docx(data, limit)
        return text, meta, stop
    except ExtractError:
        raise
    except Exception as exc:  # noqa: BLE001 - a corrupt file is one error
        raise ExtractError(
            f"is corrupt or not a {suffix} file: {type(exc).__name__}"
        ) from exc


def extract_text(
    path: Path, *, limit: int = DEFAULT_TEXT_LIMIT
) -> tuple[str, dict[str, str]]:
    """Return the text and the metadata of the file `path`.

    Text comes from `.docx`, `.pdf`, `.pptx`, `.xlsx`, `.txt` and `.md`; each
    other type gives `("", {})` and is not opened. The metadata has the keys
    `creator`, `last_modified_by`, `created` and `modified` when the file has
    them. The text has at most `limit` characters. Raises ExtractError for a
    file that cannot be read, is corrupt, or is over a limit.
    """
    if not can_extract(path.name):
        return "", {}
    text, meta, _ = extract_data(path.name, read_bytes(str(path)), limit)
    return text, meta
