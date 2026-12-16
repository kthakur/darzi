"""The file-tree reader (docs/SPEC.md section 16, E-5).

The reader reads the files of the folders that match the `include` globs of
the source. It never changes a file. Each file is hostile: the reader follows
no link (to a file or a folder) under the source folder, opens each file
relative to its open parent folder, and opens only regular files. A link is
one error entry and is not read.
"""

import dataclasses
import fnmatch
import os
import stat
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from darzi.evidence import Item, ReadResult, source_failed
from darzi.evidence.config import HoldRule, SourceConfig
from darzi.evidence.extract import (
    UNREADABLE_NOTES,
    ExtractError,
    can_extract,
    extract_data,
    read_bytes,
)
from darzi.evidence.rules import (
    TEXT_TOO_LONG,
    UNREADABLE_TEXT,
    Decision,
    apply,
    match_rule,
)
from darzi.paths import is_dir

# The hold rules check at most this many characters of a file. A file whose
# extraction stopped early (more text, or a PDF page limit) and that no rule
# matches is held with the rule `text-too-long`. A file whose text does not
# decode cleanly and that no rule matches is held with `unreadable-text`.
HOLD_TEXT_LIMIT = 16_000_000

FIX_FILE = "Fix or remove the file."
FIX_LINK = "Put the real file or folder there in place of the link."
FIX_FOLDER = "Check the permissions of the folder."


def _included(folder: str, include: Sequence[str]) -> bool:
    """Return True when `folder` matches one of the globs in `include`."""
    return any(fnmatch.fnmatchcase(folder, glob) for glob in include)


def _join(folder: str, name: str) -> str:
    return f"{folder}/{name}" if folder else name


def _date(info: os.stat_result) -> str:
    """Return the modified time of `info` as ISO 8601 in UTC."""
    when = datetime.fromtimestamp(info.st_mtime, UTC)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _item(src: SourceConfig, folder: str, name: str, info: os.stat_result) -> Item:
    """Return the item of a file with no data from inside the file."""
    rel = _join(folder, name)
    return Item(
        source=src.id,
        kind="file",
        ref=rel,
        date=_date(info),
        title=name,
        people="",
        folder=folder,
        path=rel,
        thread=rel,
        attachments="",
        sent_by_owner=False,
        status="indexed",
        rule="",
        text="",
        error="",
    )


def _people(meta: dict[str, str]) -> str:
    """Return the creator and the last editor, each one time."""
    names: list[str] = []
    for key in ("creator", "last_modified_by"):
        value = meta.get(key, "")
        if value and value not in names:
            names.append(value)
    return ", ".join(names)


class _Reader:
    """The state of one run of `read_files`."""

    def __init__(
        self,
        src: SourceConfig,
        rules: Sequence[HoldRule],
        decisions: Sequence[Decision],
        text_limit: int,
    ) -> None:
        self.src = src
        self.rules = rules
        self.closed = [r for r in rules if r.never_open]
        self.decisions = decisions
        self.text_limit = text_limit
        self.result = ReadResult()

    def error(self, where: str, reason: str) -> None:
        self.result.errors.append((where, reason))

    def keep(self, item: Item, rule: HoldRule | None) -> None:
        """Add `item` as the owner's decisions for `rule` keep it."""
        kept = apply(item, rule, self.decisions)
        if kept is not None:
            self.result.items.append(kept)

    def links(self, folder: str, dirs: list[str], dir_fd: int) -> None:
        """Take each link out of `dirs`, so the walk does not enter it.

        A link in a folder that the reader reads, or a link whose own path
        matches `include`, is one error entry.
        """
        for name in list(dirs):
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                dirs.remove(name)
                rel = _join(folder, name)
                if _included(folder, self.src.include) or _included(
                    rel, self.src.include
                ):
                    self.error(
                        rel,
                        f"The folder {rel} is a link. The reader does not "
                        f"follow links. {FIX_LINK}",
                    )

    def file(self, folder: str, name: str, dir_fd: int) -> None:
        """Read the file `name` in the open folder `dir_fd`."""
        rel = _join(folder, name)
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError as exc:
            self.error(
                rel,
                f"The file {rel} cannot be read: {exc.strerror}. "
                "Check the permissions of the file.",
            )
            return
        if stat.S_ISLNK(info.st_mode):
            self.error(
                rel,
                f"The file {rel} is a link. The reader does not follow links. "
                f"{FIX_LINK}",
            )
            return
        if not stat.S_ISREG(info.st_mode):
            self.error(
                rel,
                f"The file {rel} is not a regular file. The reader skips it. "
                "Remove it from the folder.",
            )
            return
        item = _item(self.src, folder, name, info)
        fields = {"name": name, "folder": folder}
        closed = match_rule(self.closed, fields)
        if closed is not None:
            # A never_open rule is checked before any open.
            self.keep(item, closed)
            return
        if not can_extract(name):
            # An other type has no text, so it is not opened either.
            self.keep(item, match_rule(self.rules, fields))
            return
        try:
            # The hold rules see up to HOLD_TEXT_LIMIT characters; the item
            # keeps text_limit.
            data = read_bytes(name, dir_fd=dir_fd)
            text, meta, stop = extract_data(name, data, HOLD_TEXT_LIMIT)
        except ExtractError as exc:
            self.error(rel, f"The file {rel} {exc}. {FIX_FILE}")
            item = dataclasses.replace(item, error=str(exc))
            self.keep(item, match_rule(self.rules, fields))
            return
        item = dataclasses.replace(
            item, people=_people(meta), text=text[: self.text_limit]
        )
        rule = match_rule(self.rules, {**fields, "body": text})
        if rule is None and stop:
            # Fail closed: no rule matched, but the extraction stopped early
            # or could not decode the text, so the rules did not see all of
            # the text. A rule that matched wins, so its decisions apply.
            held = UNREADABLE_TEXT if stop in UNREADABLE_NOTES else TEXT_TOO_LONG
            self.keep(dataclasses.replace(item, error=stop), held)
            return
        self.keep(item, rule)

    def walk(self, root: Path) -> None:
        """Walk `root` in a stable order. No link is followed."""

        def unreadable(exc: OSError) -> None:
            where = str(exc.filename) if exc.filename else str(root)
            self.error(
                where,
                f"The folder {where} cannot be read: {exc.strerror}. {FIX_FOLDER}",
            )

        for here, dirs, files, dir_fd in os.fwalk(
            root, onerror=unreadable, follow_symlinks=False
        ):
            rel = Path(here).relative_to(root).as_posix()
            folder = "" if rel == "." else rel
            dirs.sort()
            try:
                self.links(folder, dirs, dir_fd)
            except OSError as exc:
                why = exc.strerror
                self.error(
                    folder, f"The folder {folder} cannot be read: {why}. {FIX_FOLDER}"
                )
                dirs.clear()
                continue
            if not _included(folder, self.src.include):
                continue
            for name in sorted(files):
                self.file(folder, name, dir_fd)


def read_files(
    src: SourceConfig,
    rules: Sequence[HoldRule],
    decisions: Sequence[Decision],
    text_limit: int,
) -> ReadResult:
    """Read the file-tree source `src` and return its items and errors.

    Only the files of the folders that match a glob in `src.include` are
    read. `ref` is the path relative to the source folder. A `never_open`
    rule is checked on the name and the folder before the file is opened. A
    file that cannot be read or is corrupt gives an item with `error` set and
    no text, and one error entry. A link or a file that is not a regular file
    is one error entry and no item. The text of an item goes into the item
    only through the owner's decisions (`apply`).
    """
    reader = _Reader(src, rules, decisions, text_limit)
    where = str(src.path)
    if src.kind != "files":
        return source_failed(
            where,
            f"The source {src.id} is of kind {src.kind}, not files. "
            "Fix the kind in facts.toml.",
        )
    if not is_dir(src.path):
        return source_failed(
            where, f"The files folder {where} does not exist. Fix the source path."
        )
    # The source path is the owner's setting: a link there is followed one
    # time. Under it, no link is followed.
    reader.walk(src.path.resolve())
    return reader.result
