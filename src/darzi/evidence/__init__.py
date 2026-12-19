"""The evidence index: the types that the store and the readers share.

docs/SPEC.md section 16. The index lives outside every git repo; the readers
never change a source.
"""

from dataclasses import dataclass, field
from typing import Literal

ItemKind = Literal["mail", "file", "commit"]
ItemStatus = Literal["indexed", "held", "metadata"]


@dataclass(frozen=True)
class Item:
    """One row of the evidence index.

    `date` is ISO 8601 in UTC. `text` is empty for each status other than
    `indexed`. `rule` is the hold rule that matched, or "". `error` is the
    reason when the reader could not read the text, or "".
    """

    source: str
    kind: ItemKind
    ref: str
    date: str
    title: str
    people: str
    folder: str
    path: str
    thread: str
    attachments: str
    sent_by_owner: bool
    status: ItemStatus
    rule: str
    text: str
    error: str


@dataclass(frozen=True)
class ReadResult:
    """The result of one reader: the items, and one (path, reason) per error.

    `failed` is True when the source failed as a whole (a wrong kind, a
    missing folder, a git that is too old): the reader read nothing, and the
    index keeps the old rows of the source. `skipped` names the folders (git
    repos) that the reader refused or could not read: the index keeps their
    old rows. `skipped_by_date` and `undated` count the messages that the
    `before` cut of a mail source skipped; with no `before` they are 0.
    """

    items: list[Item] = field(default_factory=lambda: list[Item]())
    errors: list[tuple[str, str]] = field(
        default_factory=lambda: list[tuple[str, str]]()
    )
    failed: bool = False
    skipped: list[str] = field(default_factory=lambda: list[str]())
    skipped_by_date: int = 0
    undated: int = 0


def source_failed(where: str, reason: str) -> ReadResult:
    """Return the result of a source that failed as a whole: one error entry."""
    return ReadResult(errors=[(where, reason)], failed=True)
