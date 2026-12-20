"""The Apple Mail reader (docs/SPEC.md section 16, E-3).

The reader reads the `.emlx` files of the `.mbox` folders that match the
`include` globs of the source. It never changes a file.

An `.emlx` file is a decimal byte count on line 1, then that many bytes of an
RFC 822 message, then an XML plist. The reader reads only the message.
"""

import dataclasses
import email
import email.policy
import fnmatch
import os
import re
import stat
from collections.abc import Sequence
from datetime import UTC, date, datetime
from email.message import EmailMessage, MIMEPart
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath

from darzi.evidence import Item, ReadResult, source_failed
from darzi.evidence.config import HoldRule, SourceConfig
from darzi.evidence.extract import ExtractError, read_bytes
from darzi.evidence.rules import Decision, apply, match_rule
from darzi.paths import is_dir

DATE_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_DATE_FORM = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")

MBOX_SUFFIX = ".mbox"
EMLX_SUFFIX = ".emlx"
FIX_FILE = "Fix or remove the file."
FIX_LINK = "Put the real file or folder there in place of the link."

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY


class _BadEmlx(Exception):
    """An `.emlx` file that the reader cannot read."""


def _mbox_folder(rel: PurePosixPath) -> str | None:
    """Return the nearest `.mbox` folder at or above `rel`, or None."""
    parts = rel.parts
    mbox = [i for i, p in enumerate(parts) if p.endswith(MBOX_SUFFIX)]
    if not mbox:
        return None
    return PurePosixPath(*parts[: mbox[-1] + 1]).as_posix()


def _included(folder: str, here: str, include: Sequence[str]) -> bool:
    """Return True when a glob in `include` matches `folder` or `here`.

    `folder` is the `.mbox` folder of a mail file and `here` is the folder
    that holds the file. So `Acme.mbox/*` reads the nested layout
    (`Acme.mbox/INBOX.mbox/Messages`) and the flat layout
    (`Acme.mbox/Messages`).
    """
    return any(
        fnmatch.fnmatchcase(folder, glob) or fnmatch.fnmatchcase(here, glob)
        for glob in include
    )


def _mail_files(
    root: Path, include: Sequence[str], errors: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    """Return (folder, relative path) of each included `.emlx` file, sorted.

    The folder is the path of the nearest `.mbox` folder above the file,
    relative to `root`. A file with no `.mbox` folder above it is not mail.
    The walk does not follow links: a link to a folder in an `.mbox` folder
    that `include` reads, or a link that is such an `.mbox` folder, adds one
    entry to `errors`. A folder that cannot be listed adds one entry too.
    """

    def unreadable(exc: OSError) -> None:
        where = str(exc.filename) if exc.filename else str(root)
        errors.append(
            (
                where,
                f"The mail folder {where} cannot be read: {exc.strerror}. "
                "Check the permissions of the folder.",
            )
        )

    found: list[tuple[str, str]] = []
    for here, dirs, files in os.walk(root, onerror=unreadable):
        dirs.sort()
        rel = PurePosixPath(Path(here).relative_to(root).as_posix())
        for name in list(dirs):
            if not os.path.islink(os.path.join(here, name)):
                continue
            dirs.remove(name)
            link = rel / name
            folder = _mbox_folder(link)
            if folder is not None and _included(folder, link.as_posix(), include):
                errors.append(
                    (
                        link.as_posix(),
                        f"The mail folder {link.as_posix()} is a link. The "
                        f"reader does not follow links. {FIX_LINK}",
                    )
                )
        folder = _mbox_folder(rel)
        if folder is None or not _included(folder, rel.as_posix(), include):
            continue
        for name in sorted(files):
            if name.endswith(EMLX_SUFFIX):
                found.append((folder, (rel / name).as_posix()))
    found.sort(key=lambda f: f[1])
    return found


def _read_under(root: Path, rel: str) -> bytes:
    """Return the bytes of the file `rel` under `root`, or raise _BadEmlx.

    Each folder on the way is opened relative to the one before it, with no
    link followed. The file must be a regular file of at most MAX_FILE_BYTES;
    the open does not follow a link and does not wait for a pipe.
    """
    *folders, name = rel.split("/")
    try:
        fd = os.open(root, _DIR_FLAGS)
    except OSError as exc:
        raise _BadEmlx(f"cannot be read: {exc.strerror}") from exc
    try:
        for part in folders:
            try:
                next_fd = os.open(part, _DIR_FLAGS | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                raise _BadEmlx(f"cannot be read: {exc.strerror}") from exc
            os.close(fd)
            fd = next_fd
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError as exc:
            raise _BadEmlx(f"cannot be read: {exc.strerror}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise _BadEmlx("is a link. The reader does not follow links")
        try:
            return read_bytes(name, dir_fd=fd)
        except ExtractError as exc:
            raise _BadEmlx(str(exc)) from exc
    finally:
        os.close(fd)


def _message(root: Path, rel: str) -> EmailMessage:
    """Return the message of the `.emlx` file `rel`, or raise _BadEmlx."""
    data = _read_under(root, rel)
    first, newline, rest = data.partition(b"\n")
    count = first.strip()
    if not newline or not count.isdigit():
        raise _BadEmlx("line 1 is not a byte count; this is not an .emlx file")
    size = int(count)
    if len(rest) < size:
        raise _BadEmlx(
            f"has {len(rest)} bytes of message, not {size}; the file is partial"
        )
    return email.message_from_bytes(rest[:size], policy=email.policy.default)


def _header(msg: EmailMessage, name: str) -> str:
    value = msg.get(name)
    return "" if value is None else " ".join(str(value).split())


def _utc(msg: EmailMessage) -> datetime | None:
    """Return the `Date` of `msg` in UTC, or None when it has none that parses."""
    text = _header(msg, "Date")
    if not text:
        return None
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(UTC)


def _date(msg: EmailMessage) -> str:
    """Return the `Date` of `msg` as ISO 8601 in UTC, or "" when it has none."""
    when = _utc(msg)
    return "" if when is None else when.strftime(DATE_FORMAT)


def utc_day(text: str) -> date | None:
    """Return the UTC day of a date in the reader's form, else None (undated).

    The reader's form is `YYYY-MM-DDTHH:MM:SSZ`. Each other text, also a
    date with an offset or with more text after it, gives None.
    """
    if not _DATE_FORM.fullmatch(text):
        return None
    try:
        return datetime.strptime(text, DATE_FORMAT).date()
    except ValueError:
        return None


def _cut_day(msg: EmailMessage) -> date | None:
    """Return the UTC day of `msg` for the `before` cut, else None (undated).

    A message with more than one `Date`, or with a `Date` that has no UTC
    form (a year after 9999), is undated.
    """
    if len(msg.get_all("Date", [])) != 1:
        return None
    try:
        text = _date(msg)
    except OverflowError:
        return None
    return utc_day(text)


def _addresses(msg: EmailMessage, name: str) -> list[str]:
    """Return the mail addresses in the header `name`, in lower case."""
    pairs = getaddresses([str(v) for v in msg.get_all(name, [])])
    return [addr.lower() for _, addr in pairs if addr]


def _ids(text: str) -> list[str]:
    """Return the message ids in `text`, without the angle brackets."""
    return [i.strip("<>") for i in text.split() if i.strip("<>")]


def _thread(msg: EmailMessage, ref: str) -> str:
    """Return the first id of References, else In-Reply-To, else `ref`."""
    for name in ("References", "In-Reply-To"):
        ids = _ids(_header(msg, name))
        if ids:
            return ids[0]
    return ref


class _TextOfHtml(HTMLParser):
    """Collect the text of an HTML document: no tags, scripts or styles."""

    _HIDDEN = ("script", "style", "head", "title")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._HIDDEN:
            self._hidden += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self._HIDDEN and self._hidden:
            self._hidden -= 1

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.parts.append(data)


def _strip_tags(html: str) -> str:
    """Return the text of `html` with the tags removed."""
    parser = _TextOfHtml()
    parser.feed(html)
    parser.close()
    return " ".join(" ".join(parser.parts).split())


def _content(part: MIMEPart) -> str:
    """Return the text of `part`. An unknown charset is read as UTF-8."""
    try:
        content = part.get_content()
    except LookupError:
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            return ""
        return payload.decode("utf-8", errors="replace")
    return content if isinstance(content, str) else ""


def _body(msg: EmailMessage) -> str:
    """Return the text/plain part, else the text/html part without tags."""
    part = msg.get_body(preferencelist=("plain",))
    if part is not None:
        return _content(part)
    part = msg.get_body(preferencelist=("html",))
    return "" if part is None else _strip_tags(_content(part))


def _attachments(msg: EmailMessage) -> list[str]:
    """Return the file names of the parts of `msg`, in message order."""
    names: list[str] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        name = part.get_filename()
        if name:
            names.append(" ".join(name.split()))
    return names


def _unique_ref(ref: str, taken: set[str]) -> str:
    """Return `ref`, or `ref#N` with the lowest N from 2 that is not taken.

    The reader reads the files in the order of their relative paths, so the
    same files give the same refs. `taken` gets the returned ref.
    """
    unique = ref
    n = 1
    while unique in taken:
        n += 1
        unique = f"{ref}#{n}"
    taken.add(unique)
    return unique


def _unopened(src: SourceConfig, folder: str, rel: str, ref: str) -> Item:
    """Return the item of a mail file that a `never_open` rule keeps closed.

    The reader knows only the folder and the path: the ref is the path.
    """
    return Item(
        source=src.id,
        kind="mail",
        ref=ref,
        date="",
        title="",
        people="",
        folder=folder,
        path=rel,
        thread=ref,
        attachments="",
        sent_by_owner=False,
        status="indexed",
        rule="",
        text="",
        error="",
    )


def _item(
    src: SourceConfig,
    folder: str,
    rel: str,
    msg: EmailMessage,
    owners: frozenset[str],
    text_limit: int,
) -> tuple[Item, dict[str, str]]:
    """Return the item of `msg` (status `indexed`) and the fields for the rules.

    The item has the text; `apply` decides if the text stays.
    """
    ref = _header(msg, "Message-ID").strip("<>") or rel
    sender = _header(msg, "From")
    people = ", ".join(v for v in (sender, _header(msg, "To"), _header(msg, "Cc")) if v)
    body = _body(msg)
    names = ", ".join(_attachments(msg))
    item = Item(
        source=src.id,
        kind="mail",
        ref=ref,
        date=_date(msg),
        title=_header(msg, "Subject"),
        people=people,
        folder=folder,
        path=rel,
        thread=_thread(msg, ref),
        attachments=names,
        sent_by_owner=bool(set(_addresses(msg, "From")) & owners),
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


def read_mail(
    src: SourceConfig,
    rules: Sequence[HoldRule],
    decisions: Sequence[Decision],
    text_limit: int,
) -> ReadResult:
    """Read the Apple Mail source `src` and return its items and errors.

    A `path` that ends in `.olm` is an Outlook for Mac archive: `read_olm`
    reads it. Only the `.mbox` folders that match a glob in `src.include` are read. A
    file that the reader cannot read is one error entry. The text of an item
    goes into the item only through the owner's decisions (`apply`).

    With `src.before`, a message whose UTC date is on or after that day is
    skipped (`skipped_by_date`), and a message with no date that parses is
    skipped too (`undated`), before it becomes an item. A file that a
    `never_open` rule matches stays closed and counts as `undated`.
    """
    where = str(src.path)
    if src.kind != "mail":
        return source_failed(
            where,
            f"The source {src.id} is of kind {src.kind}, not mail. "
            "Fix the kind in facts.toml.",
        )
    # Imported here: read_olm imports the helpers of this module.
    from darzi.evidence.read_olm import is_olm, read_olm

    if is_olm(src.path):
        return read_olm(src, rules, decisions, text_limit)
    if not is_dir(src.path):
        return source_failed(
            where, f"The mail folder {where} does not exist. Fix the source path."
        )
    result = ReadResult()
    owners = frozenset(a.lower() for a in src.owner_addresses)
    taken: set[str] = set()
    closed = [r for r in rules if r.never_open]
    cut = src.before
    by_date = undated = 0
    # The source path is the owner's setting: a link there is followed one
    # time. Under it, no link is followed.
    root = src.path.resolve()
    for folder, rel in _mail_files(root, src.include, result.errors):
        rule = match_rule(closed, {"folder": folder, "name": PurePosixPath(rel).name})
        if rule is not None:
            if cut is not None:
                # The file stays closed, so its date is unknown.
                undated += 1
                continue
            item = _unopened(src, folder, rel, _unique_ref(rel, taken))
            kept = apply(item, rule, decisions)
            if kept is not None:
                result.items.append(kept)
            continue
        try:
            msg = _message(root, rel)
            if cut is not None:
                day = _cut_day(msg)
                if day is None:
                    undated += 1
                    continue
                if day >= cut:
                    by_date += 1
                    continue
            item, fields = _item(src, folder, rel, msg, owners, text_limit)
        except _BadEmlx as exc:
            result.errors.append((rel, f"The mail file {rel} {exc}. {FIX_FILE}"))
            continue
        except Exception as exc:  # noqa: BLE001 - one bad mail is one error
            result.errors.append(
                (
                    rel,
                    f"The mail file {rel} cannot be parsed: "
                    f"{type(exc).__name__}. {FIX_FILE}",
                )
            )
            continue
        item = dataclasses.replace(item, ref=_unique_ref(item.ref, taken))
        kept = apply(item, match_rule(rules, fields), decisions)
        if kept is not None:
            result.items.append(kept)
    return dataclasses.replace(result, skipped_by_date=by_date, undated=undated)
