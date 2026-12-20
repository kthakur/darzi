"""Read `[evidence]` of `facts.toml` in the data root (docs/SPEC.md section 16).

A path in this section can start with `~`; a relative path is relative to the
data root. No environment variable sets or replaces a value.
"""

import re
import tomllib
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, cast

from darzi.config import FACTS_TOML
from darzi.facts.repo import InputError
from darzi.paths import is_file

DEFAULT_INDEX = "~/.local/share/darzi/evidence.db"
DEFAULT_TEXT_LIMIT = 20000

SourceKind = Literal["mail", "git", "files"]
SOURCE_KINDS: tuple[SourceKind, ...] = ("mail", "git", "files")
HOLD_FIELDS = ("subject", "body", "folder", "name", "from")

_EVIDENCE_KEYS = ("index", "text_limit", "source", "hold")
_SOURCE_KEYS = ("id", "kind", "path", "include", "owner_addresses", "before")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_HOLD_KEYS = ("rule", "words", "fields", "never_open")


@dataclass(frozen=True)
class SourceConfig:
    """One `[[evidence.source]]`: an archive that one reader reads."""

    id: str
    kind: SourceKind
    path: Path
    """A folder. For a mail source, also an Outlook for Mac archive (`.olm`)."""
    include: tuple[str, ...]
    owner_addresses: tuple[str, ...]
    before: date | None = None
    """Mail only: the reader skips each message dated on or after this day."""


@dataclass(frozen=True)
class HoldRule:
    """One `[[evidence.hold]]`.

    With `never_open`, a reader checks the rule on the name and the folder
    before it opens a file.
    """

    rule: str
    words: tuple[str, ...]
    fields: tuple[str, ...]
    never_open: bool


@dataclass(frozen=True)
class EvidenceConfig:
    """The `[evidence]` settings. `holds` keeps the order of facts.toml."""

    index: Path
    text_limit: int
    sources: tuple[SourceConfig, ...]
    holds: tuple[HoldRule, ...]


def _read(path: Path) -> dict[str, Any]:
    """Return the parsed facts.toml `path`, or {} when it does not exist."""
    try:
        if not is_file(path):
            return {}
        with path.open("rb") as f:
            return tomllib.load(f)
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise InputError(f"{path} is not valid TOML: {exc}. Fix the TOML.") from exc
    except (ValueError, RecursionError) as exc:
        raise InputError(
            f"{path} has a value that TOML cannot read, for example a very long "
            "number or a very deep nesting. Fix the TOML."
        ) from exc
    except OSError as exc:
        raise InputError(
            f"{path} cannot be read: {exc.strerror}. "
            "Check the permissions of the file and its folder."
        ) from exc


def _resolve(root: Path, text: str) -> Path:
    """Return the path `text`: `~` expanded, relative to `root` when relative."""
    value = Path(text).expanduser()
    return value if value.is_absolute() else root / value


def _check_keys(where: str, table: dict[str, Any], keys: tuple[str, ...]) -> None:
    unknown = sorted(str(k) for k in table if k not in keys)
    if unknown:
        raise InputError(
            f"{where} has the unknown key {unknown[0]}. Use only {', '.join(keys)}."
        )


def _text(where: str, key: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InputError(
            f"{where} {key} must be a text that is not empty. Fix the {key}."
        )
    return value


def _texts(where: str, key: str, value: Any, *, empty: bool) -> tuple[str, ...]:
    entries = cast(list[Any], value) if isinstance(value, list) else None
    good = entries is not None and (empty or entries)
    if not good or not all(isinstance(e, str) and e.strip() for e in entries or []):
        need = "a list of texts" if empty else "a list of one or more texts"
        raise InputError(f"{where} {key} must be {need}. Fix the {key}.")
    return tuple(cast(list[str], entries))


def _tables(path: Path, key: str, value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    entries = cast(list[Any], value) if isinstance(value, list) else None
    if entries is None or not all(isinstance(e, dict) for e in entries):
        raise InputError(
            f"{path}: [evidence] {key} must be a list of tables. "
            f"Write each as [[evidence.{key}]]."
        )
    return cast(list[dict[str, Any]], entries)


def _source(path: Path, root: Path, table: dict[str, Any]) -> SourceConfig:
    where = f"{path}: [[evidence.source]]"
    source_id = _text(where, "id", table.get("id"))
    where = f"{path}: [[evidence.source]] {source_id}:"
    _check_keys(where, table, _SOURCE_KEYS)
    kind: Any = table.get("kind")
    if kind not in SOURCE_KINDS:
        raise InputError(
            f"{where} kind {kind!r} is not known. Write mail, git or files."
        )
    before = None
    if "before" in table:
        if kind != "mail":
            raise InputError(
                f"{where} before is only for a mail source, not for kind {kind}. "
                "Remove the before key."
            )
        before = _before(where, table["before"])
    return SourceConfig(
        id=source_id,
        kind=kind,
        path=_resolve(root, _text(where, "path", table.get("path"))),
        include=_texts(where, "include", table.get("include"), empty=False),
        owner_addresses=_texts(
            where, "owner_addresses", table.get("owner_addresses", []), empty=True
        ),
        before=before,
    )


def _before(where: str, value: Any) -> date:
    """Return the `before` date: a TOML date or a "YYYY-MM-DD" text.

    A date and time, or any other value, raises InputError.
    """
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str) and _ISO_DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise InputError(
        f"{where} before must be a date, YYYY-MM-DD. Write a date such as 2020-01-01."
    )


def _hold(path: Path, table: dict[str, Any]) -> HoldRule:
    where = f"{path}: [[evidence.hold]]"
    rule = _text(where, "rule", table.get("rule"))
    where = f"{path}: [[evidence.hold]] {rule}:"
    _check_keys(where, table, _HOLD_KEYS)
    fields = _texts(where, "fields", table.get("fields"), empty=False)
    bad = [f for f in fields if f not in HOLD_FIELDS]
    if bad:
        raise InputError(
            f"{where} fields has {bad[0]}, which is not a field. "
            f"Use only {', '.join(HOLD_FIELDS)}."
        )
    never_open: Any = table.get("never_open", False)
    if not isinstance(never_open, bool):
        raise InputError(f"{where} never_open must be true or false. Fix it.")
    return HoldRule(
        rule=rule,
        words=_texts(where, "words", table.get("words"), empty=False),
        fields=fields,
        never_open=never_open,
    )


def _unique(path: Path, kind: str, names: list[str]) -> None:
    seen: set[str] = set()
    for name in names:
        if name in seen:
            raise InputError(
                f"{path}: two [[evidence.{kind}]] tables have the name {name}. "
                "Give each its own name."
            )
        seen.add(name)


def load_evidence_config(root: Path) -> EvidenceConfig:
    """Return the `[evidence]` settings of the data root `root`.

    An absent facts.toml, section or key gives the default: index
    `~/.local/share/darzi/evidence.db`, text_limit 20000, no source and no
    hold rule. Raises InputError for invalid TOML, an unknown key, a value of
    the wrong type, an unknown source `kind` (the message names the source
    id), an unknown hold field, two sources or rules with the same name, or
    a `before` that is not a date or is on a source that is not mail.
    """
    path = root / FACTS_TOML
    section: Any = _read(path).get("evidence")
    if section is None:
        section = {}
    if not isinstance(section, dict):
        raise InputError(f"{path}: evidence must be a table. Write it as [evidence].")
    table = cast(dict[str, Any], section)
    _check_keys(f"{path}: [evidence]", table, _EVIDENCE_KEYS)
    index = _text(f"{path}: [evidence]", "index", table.get("index", DEFAULT_INDEX))
    limit: Any = table.get("text_limit", DEFAULT_TEXT_LIMIT)
    if type(limit) is not int or limit < 1:
        raise InputError(
            f"{path}: [evidence] text_limit must be a whole number above 0, "
            f"for example {DEFAULT_TEXT_LIMIT}. Fix the text_limit."
        )
    sources = tuple(
        _source(path, root, t) for t in _tables(path, "source", table.get("source"))
    )
    holds = tuple(_hold(path, t) for t in _tables(path, "hold", table.get("hold")))
    _unique(path, "source", [s.id for s in sources])
    _unique(path, "hold", [h.rule for h in holds])
    return EvidenceConfig(
        index=_resolve(root, index),
        text_limit=limit,
        sources=sources,
        holds=holds,
    )
