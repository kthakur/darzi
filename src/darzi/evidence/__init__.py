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
    """The result of one reader: the items, and one (path, reason) per error."""

    items: list[Item] = field(default_factory=lambda: list[Item]())
    errors: list[tuple[str, str]] = field(
        default_factory=lambda: list[tuple[str, str]]()
    )
