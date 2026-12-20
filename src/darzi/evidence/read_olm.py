"""The Outlook for Mac archive reader (docs/SPEC.md section 16, E-8).

An `.olm` file is a zip archive. Each message is one XML file,
`Accounts/<account>/com.microsoft.__Messages/<folder>/<name>.xml`, with the
root `<emails><email>`. The reader opens the zip read-only, unpacks nothing
to disk, reads only those message entries, and never opens an attachment
entry. Each item is the same as the item of an Apple Mail `.emlx` file.
"""

import dataclasses
import fnmatch
import os
import stat
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from xml.parsers import expat

from darzi.evidence import Item, ReadResult, extract, source_failed
from darzi.evidence.config import HoldRule, SourceConfig
from darzi.evidence.read_mail import (
    DATE_FORMAT,
    _ids,  # pyright: ignore[reportPrivateUsage]
    _strip_tags,  # pyright: ignore[reportPrivateUsage]
    _unique_ref,  # pyright: ignore[reportPrivateUsage]
    _unopened,  # pyright: ignore[reportPrivateUsage]
    utc_day,
)
from darzi.evidence.rules import Decision, apply, match_rule

OLM_SUFFIX = ".olm"
ACCOUNTS = "Accounts"
MESSAGES = "com.microsoft.__Messages"
ATTACHMENTS = "com.microsoft.__Attachments"
FIX_ENTRY = "Export the archive again, or leave this message out of it."
FIX_ARCHIVE = "Fix the source path, or export the archive again."

_CHUNK = 1024 * 1024
_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class _BadEntry(Exception):
    """A message entry that the reader cannot read."""


class _HasDoctype(Exception):
    """An XML entry has a DOCTYPE or an entity declaration."""


def is_olm(path: Path) -> bool:
    """Return True when the mail source `path` names an Outlook for Mac archive."""
    return path.name.lower().endswith(OLM_SUFFIX)


def _message_folder(name: str) -> str | None:
    """Return `<account>/<folder>` of a message entry, else None.

    A message entry is `Accounts/<account>/com.microsoft.__Messages/<folder>/
    <name>.xml`, not under `com.microsoft.__Attachments`. The folder can have
    more than one part.
    """
    parts = name.split("/")
    if len(parts) < 5 or parts[0] != ACCOUNTS or parts[2] != MESSAGES:
        return None
    if not parts[-1].endswith(".xml") or ATTACHMENTS in parts:
        return None
    if any(p in ("", ".", "..") for p in parts):
        return None
    return "/".join([parts[1], *parts[3:-1]])


def _entries(
    archive: zipfile.ZipFile, include: Sequence[str]
) -> list[tuple[str, zipfile.ZipInfo]]:
    """Return (folder, entry) of each included message entry, in path order.

    A folder entry ends in "/", so it is not a message entry.
    """
    found: list[tuple[str, zipfile.ZipInfo]] = []
    for info in archive.infolist():
        folder = _message_folder(info.filename)
        if folder is None:
            continue
        if any(fnmatch.fnmatchcase(folder, glob) for glob in include):
            found.append((folder, info))
    found.sort(key=lambda f: f[1].filename)
    return found


def _read_entry(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    """Return the bytes of the entry `info`, or raise _BadEntry.

    The size limit is checked from the zip header and again while reading.
    """
    limit = extract.MAX_FILE_BYTES
    if info.file_size > limit:
        raise _BadEntry(f"is too large: more than {limit} bytes")
    chunks: list[bytes] = []
    size = 0
    try:
        with archive.open(info) as stream:
            while size <= limit:
                chunk = stream.read(min(_CHUNK, limit + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError) as exc:
        raise _BadEntry(f"cannot be read from the zip: {exc}") from exc
    if size > limit:
        raise _BadEntry(f"is too large: more than {limit} bytes")
    return b"".join(chunks)


def _refuse(*_: object) -> None:
    raise _HasDoctype


def _email(data: bytes) -> ET.Element:
    """Return the `<email>` element of a message entry, or raise _BadEntry.

    A DOCTYPE or an entity declaration is refused before the XML is parsed
    into a tree, so no entity is expanded and no external entity is read.
    """
    check = expat.ParserCreate()
    check.StartDoctypeDeclHandler = _refuse
    check.EntityDeclHandler = _refuse
    try:
        check.Parse(data, True)
    except _HasDoctype as exc:
        raise _BadEntry(
            "has a DOCTYPE or an entity declaration. The reader refuses it"
        ) from exc
    except expat.ExpatError as exc:
        raise _BadEntry("is not valid XML") from exc
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise _BadEntry("is not valid XML") from exc
    found = root.find("email") if root.tag == "emails" else None
    if found is None:
        raise _BadEntry("is not an Outlook message: it has no <emails><email>")
    return found


def _texts(email: ET.Element, tag: str) -> list[str]:
    """Return the text of each `tag` element in `email`."""
    return ["".join(e.itertext()) for e in email.iter(tag)]


def _text(email: ET.Element, tag: str) -> str:
    """Return the text of the first `tag` element, with white space joined."""
    values = _texts(email, tag)
    return " ".join(values[0].split()) if values else ""


def _addresses(email: ET.Element, tag: str) -> Iterator[tuple[str, str]]:
    """Yield (name, address) of each `emailAddress` in the `tag` element."""
    for block in email.iter(tag):
        for entry in block.iter("emailAddress"):
            address = " ".join(entry.get("OPFContactEmailAddressAddress", "").split())
            if address:
                name = " ".join(entry.get("OPFContactEmailAddressName", "").split())
                yield name, address


def _when(email: ET.Element) -> str:
    """Return the sent time, else the received time, as the reader's UTC form.

    The times have no zone and are read as UTC. A time that does not parse,
    more than one time, or a time with no UTC form gives "" (undated).
    """
    for tag in ("OPFMessageCopySentTime", "OPFMessageCopyReceivedTime"):
        values = [v.strip() for v in _texts(email, tag) if v.strip()]
        if not values:
            continue
        if len(values) != 1:
            return ""
        try:
            when = datetime.fromisoformat(values[0])
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            return when.astimezone(UTC).strftime(DATE_FORMAT)
        except (ValueError, OverflowError):
            return ""
    return ""


def _body(email: ET.Element) -> str:
    """Return the plain body, else the HTML body with the tags removed."""
    plain = _texts(email, "OPFMessageCopyBody")
    if plain and plain[0].strip():
        return plain[0]
    html = _texts(email, "OPFMessageCopyHTMLBody")
    return _strip_tags(html[0]) if html else ""


def _attachments(email: ET.Element) -> list[str]:
    """Return the name of each `messageAttachment`, in message order."""
    names: list[str] = []
    for entry in email.iter("messageAttachment"):
        name = " ".join(entry.get("OPFAttachmentName", "").split())
        if name:
            names.append(name)
    return names


def _thread(email: ET.Element, ref: str) -> str:
    """Return the first id of References, else In-Reply-To, else `ref`."""
    for tag in ("OPFMessageCopyReferences", "OPFMessageCopyInReplyTo"):
        ids = _ids(_text(email, tag).replace(",", " "))
        if ids:
            return ids[0]
    return ref


def _item(
    src: SourceConfig,
    folder: str,
    name: str,
    email: ET.Element,
    owners: frozenset[str],
    text_limit: int,
) -> tuple[Item, dict[str, str]]:
    """Return the item of `email` (status `indexed`) and the fields for the rules."""
    ref = _text(email, "OPFMessageCopyMessageID").strip("<>") or name
    senders = list(_addresses(email, "OPFMessageCopyFromAddresses"))
    people = [
        address
        for tag in (
            "OPFMessageCopyFromAddresses",
            "OPFMessageCopyToAddresses",
            "OPFMessageCopyCCAddresses",
        )
        for _, address in _addresses(email, tag)
    ]
    sender = ", ".join(f"{n} <{a}>" if n else a for n, a in senders)
    body = _body(email)
    names = ", ".join(_attachments(email))
    item = Item(
        source=src.id,
        kind="mail",
        ref=ref,
        date=_when(email),
        title=_text(email, "OPFMessageCopySubject"),
        people=", ".join(people),
        folder=folder,
        path=name,
        thread=_thread(email, ref),
        attachments=names,
        sent_by_owner=any(a.lower() in owners for _, a in senders),
        status="indexed",
        rule="",
        text=body[:text_limit],
        error="",
    )
    fields = {
        "subject": item.title,
        "body": body,
        "folder": folder,
        "name": names,
        "from": sender,
    }
    return item, fields


def _open_archive(path: Path) -> BinaryIO:
    """Open the archive file `path` read-only, or raise OSError or ValueError.

    The open does not follow a link and does not wait for a pipe. The file
    must be a regular file.
    """
    fd = os.open(path, _OPEN_FLAGS)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("is not a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def read_olm(
    src: SourceConfig,
    rules: Sequence[HoldRule],
    decisions: Sequence[Decision],
    text_limit: int,
) -> ReadResult:
    """Read the Outlook for Mac archive `src.path` and return its items and errors.

    A missing file, a link, a file that is not a regular file or a file that
    is not a zip fails the source as a whole. Each message entry that cannot
    be read is one error entry. `before` and `never_open` work as for
    `.emlx` files.
    """
    where = str(src.path)
    try:
        if os.path.islink(src.path):
            return source_failed(
                where,
                f"The mail archive {where} is a link. The reader does not follow "
                f"links. {FIX_ARCHIVE}",
            )
        handle = _open_archive(src.path)
    except FileNotFoundError:
        return source_failed(
            where, f"The mail archive {where} does not exist. {FIX_ARCHIVE}"
        )
    except ValueError as exc:
        return source_failed(where, f"The mail archive {where} {exc}. {FIX_ARCHIVE}")
    except OSError as exc:
        return source_failed(
            where,
            f"The mail archive {where} cannot be opened: {exc.strerror}. {FIX_ARCHIVE}",
        )
    with handle:
        try:
            archive = zipfile.ZipFile(handle)
        except (zipfile.BadZipFile, OSError, ValueError):
            return source_failed(
                where, f"The mail archive {where} is not a zip file. {FIX_ARCHIVE}"
            )
        with archive:
            return _read_messages(archive, src, rules, decisions, text_limit)


def _read_messages(
    archive: zipfile.ZipFile,
    src: SourceConfig,
    rules: Sequence[HoldRule],
    decisions: Sequence[Decision],
    text_limit: int,
) -> ReadResult:
    """Read the included message entries of `archive`."""
    result = ReadResult()
    owners = frozenset(a.lower() for a in src.owner_addresses)
    taken: set[str] = set()
    closed = [r for r in rules if r.never_open]
    cut: date | None = src.before
    by_date = undated = 0
    for folder, info in _entries(archive, src.include):
        name = info.filename
        rule = match_rule(closed, {"folder": folder, "name": PurePosixPath(name).name})
        if rule is not None:
            if cut is not None:
                # The entry stays closed, so its date is unknown.
                undated += 1
                continue
            item = _unopened(src, folder, name, _unique_ref(name, taken))
            kept = apply(item, rule, decisions)
            if kept is not None:
                result.items.append(kept)
            continue
        try:
            email = _email(_read_entry(archive, info))
            item, fields = _item(src, folder, name, email, owners, text_limit)
        except _BadEntry as exc:
            result.errors.append((name, f"The mail entry {name} {exc}. {FIX_ENTRY}"))
            continue
        except Exception as exc:  # noqa: BLE001 - one bad entry is one error
            result.errors.append(
                (
                    name,
                    f"The mail entry {name} cannot be parsed: "
                    f"{type(exc).__name__}. {FIX_ENTRY}",
                )
            )
            continue
        if cut is not None:
            day = utc_day(item.date)
            if day is None:
                undated += 1
                continue
            if day >= cut:
                by_date += 1
                continue
        item = dataclasses.replace(item, ref=_unique_ref(item.ref, taken))
        kept = apply(item, match_rule(rules, fields), decisions)
        if kept is not None:
            result.items.append(kept)
    return dataclasses.replace(result, skipped_by_date=by_date, undated=undated)
