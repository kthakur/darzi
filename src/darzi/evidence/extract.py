"""Text extraction for the file-tree reader (docs/SPEC.md section 16, E-5).

Each file is hostile: it can come from a download or an attachment. The
extraction opens no link, reads at most MAX_FILE_BYTES of a file, refuses a
zip with more than MAX_ZIP_ENTRIES entries or more than MAX_UNZIPPED_BYTES
when unzipped, refuses each XML part with a DTD (so no entity is expanded and
no external entity is read), and returns at most `limit` characters of text.
It runs no program and makes no network call.
"""

import io
import os
import re
import stat
import sys
import xml.etree.ElementTree as ET
import zipfile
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
# The `limit` that gives the full text: the hold rules see all of it. The
# limits above bound the text.
FULL_TEXT = sys.maxsize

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
    """Collect lines of text up to `limit` characters."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.lines: list[str] = []
        self.size = 0

    @property
    def full(self) -> bool:
        return self.size >= self.limit

    def add(self, line: str) -> None:
        if line and not self.full:
            self.lines.append(line)
            self.size += len(line) + 1

    def text(self) -> str:
        return "\n".join(self.lines)[: self.limit]


def _pptx(archive: zipfile.ZipFile, limit: int) -> str:
    """Return the text of the `a:t` elements of the slides, in slide order."""
    slides: list[tuple[int, str]] = []
    for name in archive.namelist():
        found = _SLIDE.match(name)
        if found:
            slides.append((int(found.group(1)), name))
    out = _Text(limit)
    for _, name in sorted(slides):
        if out.full:
            break
        root = ET.fromstring(archive.read(name))
        for para in root.iter(f"{_A}p"):
            out.add("".join(t.text or "" for t in para.iter(f"{_A}t")))
    return out.text()


def _xlsx(archive: zipfile.ZipFile, limit: int) -> str:
    """Return the shared strings of the workbook, one on each line."""
    name = "xl/sharedStrings.xml"
    if name not in archive.namelist():
        return ""
    out = _Text(limit)
    for item in ET.fromstring(archive.read(name)).iter(f"{_S}si"):
        out.add("".join(t.text or "" for t in item.iter(f"{_S}t")))
    return out.text()


def _docx(data: bytes, limit: int) -> str:
    """Return the paragraphs and table cells of the document, in order.

    python-docx parses with `resolve_entities=False`, and `_open_zip` has
    refused each part with a DTD before.
    """
    out = _Text(limit)
    for block in docx.Document(io.BytesIO(data)).iter_inner_content():
        if out.full:
            break
        if isinstance(block, Table):
            for row in block.rows:
                for cell in row.cells:
                    out.add(cell.text)
        else:
            out.add(block.text)
    return out.text()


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


def _pdf(data: bytes, limit: int) -> tuple[str, dict[str, str]]:
    """Return the text and the metadata of a PDF, within the pypdf limits.

    The limits apply only for this call; pypdf restores its settings after.
    A PDF over a limit raises ExtractError.
    """
    try:
        with pypdf.apply_configuration(**_pdf_limits()):
            return _pdf_read(data, limit)
    except LimitReachedError as exc:
        raise ExtractError(
            "is over a size limit of the reader for PDF streams. The reader refuses it"
        ) from exc


def _pdf_read(data: bytes, limit: int) -> tuple[str, dict[str, str]]:
    """Return the text of the pages, and the metadata.

    The reader reads up to MAX_PDF_PAGES pages. It stops after
    MAX_EMPTY_PDF_PAGES pages in a row with no text (a scan, for example)
    and keeps the text it has.
    """
    reader = pypdf.PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise ExtractError("is an encrypted PDF. The reader cannot read it")
    out = _Text(limit)
    empty = 0
    for number, page in enumerate(reader.pages):
        if out.full or number >= MAX_PDF_PAGES or empty >= MAX_EMPTY_PDF_PAGES:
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
    return out.text(), meta


def _text(data: bytes, limit: int) -> str:
    """Return up to `limit` characters of the UTF-8 text `data`."""
    head = data[: limit * 4 + 3]
    return head.decode("utf-8-sig", errors="replace")[:limit]


def extract_data(name: str, data: bytes, limit: int) -> tuple[str, dict[str, str]]:
    """Return the text (at most `limit` characters) and metadata of `data`.

    `name` gives the type. Raises ExtractError for a corrupt file or a file
    over a limit.
    """
    suffix = PurePosixPath(name).suffix.lower()
    try:
        if suffix in TEXT_SUFFIXES:
            return _text(data, limit), {}
        if suffix == ".pdf":
            return _pdf(data, limit)
        archive = _open_zip(data)
        with archive:
            meta = _core(archive)
            if suffix == ".pptx":
                return _pptx(archive, limit), meta
            if suffix == ".xlsx":
                return _xlsx(archive, limit), meta
        return _docx(data, limit), meta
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
    return extract_data(path.name, read_bytes(str(path)), limit)
