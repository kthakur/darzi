"""Hold rules and the owner's decisions (docs/SPEC.md section 16, E-2).

A hold rule matches an item; the owner's decision for that rule says what the
index keeps. The tool never decides: an item that matches a rule and has no
decision is `held`, with no text.
"""

import dataclasses
import os
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

import yaml

from darzi.evidence import Item
from darzi.evidence.config import HoldRule
from darzi.evidence.store import delete_row, unruled_text_matches, update_row
from darzi.evidence.words import fold, normalize, phrase, word_pattern
from darzi.facts.repo import InputError, read_yaml
from darzi.paths import is_file

DECISIONS_YAML = "evidence-decisions.yaml"
ALL_REFS = "*"

Action = Literal["read", "metadata", "drop"]
ACTIONS: tuple[Action, ...] = ("read", "metadata", "drop")

_DECISION_KEYS = ("source", "rule", "ref", "action")

# The built-in rule of a file whose text is too long for the hold rules to
# check: the reader holds it, and the owner decides as for any rule.
TEXT_TOO_LONG = HoldRule("text-too-long", (), (), False)
# The built-in rule of a file whose text does not decode cleanly (a wrong
# encoding, or a NUL character): the hold rules cannot check it, so the
# reader holds it with no text, and the owner decides as for any rule.
UNREADABLE_TEXT = HoldRule("unreadable-text", (), (), False)
BUILT_IN_RULES = (TEXT_TOO_LONG, UNREADABLE_TEXT)


@dataclass(frozen=True, order=True)
class Decision:
    """One decision of the owner for the items of one source and rule.

    `ref = "*"` means each item of that source and rule. A decision for one
    `ref` wins over `*`.
    """

    source: str
    rule: str
    ref: str
    action: Action


def _has_word(text: str, words: Sequence[str]) -> bool:
    """Return True when one of `words` is a whole word in the folded `text`."""
    for word in words:
        pattern = word_pattern(word)
        if pattern is not None and pattern.search(text):
            return True
    return False


def match_rule(rules: Sequence[HoldRule], fields: Mapping[str, str]) -> HoldRule | None:
    """Return the first rule in `rules` that matches `fields`, or None.

    A rule matches when one of its `words` is a whole word in one of its
    `fields`, with the word model of `darzi.evidence.words`: each field is
    normalized first, letter case and diacritics are ignored, and each
    character that is not a letter or a digit separates words. A field that
    is not in `fields` does not match. The order of `rules` is the order of
    facts.toml.
    """
    folded: dict[str, str] = {}
    for rule in rules:
        for name in rule.fields:
            text = fields.get(name, "")
            if not text:
                continue
            if name not in folded:
                folded[name] = fold(normalize(text))
            if _has_word(folded[name], rule.words):
                return rule
    return None


def _decision_for(
    item: Item, rule: HoldRule, decisions: Sequence[Decision]
) -> Decision | None:
    """Return the decision for `item` and `rule`: one `ref` wins over `*`."""
    star: Decision | None = None
    for d in decisions:
        if d.source != item.source or d.rule != rule.rule:
            continue
        if d.ref == item.ref:
            return d
        if d.ref == ALL_REFS:
            star = d
    return star


def apply(
    item: Item, rule: HoldRule | None, decisions: Sequence[Decision]
) -> Item | None:
    """Return `item` as the index keeps it, or None when the owner dropped it.

    No rule: `indexed`, with text. A rule and no decision: `held`, no text.
    `read`: `indexed`, with text. `metadata`: `metadata`, no text. `drop`:
    None. The `rule` field of the result names the rule, or is "".
    """
    if rule is None:
        return dataclasses.replace(item, status="indexed", rule="")
    decision = _decision_for(item, rule, decisions)
    if decision is None:
        return dataclasses.replace(item, status="held", rule=rule.rule, text="")
    if decision.action == "drop":
        return None
    if decision.action == "read":
        return dataclasses.replace(item, status="indexed", rule=rule.rule)
    return dataclasses.replace(item, status="metadata", rule=rule.rule, text="")


def safety_net(
    conn: sqlite3.Connection,
    source: str,
    rules: Sequence[HoldRule],
    decisions: Sequence[Decision],
) -> dict[str, Item | None]:
    """Check the `indexed` rows of `source` again, with the index itself.

    Run it inside the transaction that wrote the rows. Each word of each rule
    that names the field `body` is one FTS5 phrase query against the stored
    text of the rows of `source` that are `indexed` and that no rule matched.
    A row that the query finds is a rule match: it goes through `apply` with
    the first such rule in the order of `rules`, so it is held, or follows
    the owner's decision. The query checks the whole stored `text` column:
    the index cannot tell the body of a commit from its file names, so it
    holds more, never less. Returns each changed row by ref: the new row, or None when a
    `drop` decision removed it.
    """
    found: dict[str, tuple[Item, HoldRule]] = {}
    for rule in rules:
        if "body" not in rule.fields:
            continue
        for word in rule.words:
            for row in unruled_text_matches(conn, source, phrase(word)):
                found.setdefault(row.ref, (row, rule))
    changes: dict[str, Item | None] = {}
    for ref, (row, rule) in sorted(found.items()):
        kept = apply(row, rule, decisions)
        if kept is None:
            delete_row(conn, source, ref)
        else:
            update_row(conn, kept)
        changes[ref] = kept
    return changes


def _check(where: str, entry: Any) -> Decision:
    """Return the decision of the file entry `entry`, or raise InputError."""
    if not isinstance(entry, dict):
        raise InputError(
            f"{where} is not a mapping. Write each decision with the keys "
            f"{', '.join(_DECISION_KEYS)}."
        )
    table = cast(dict[str, Any], entry)
    unknown = sorted(str(k) for k in table if k not in _DECISION_KEYS)
    if unknown:
        raise InputError(
            f"{where} has the unknown key {unknown[0]}. "
            f"Use only {', '.join(_DECISION_KEYS)}."
        )
    values: dict[str, str] = {}
    for key in _DECISION_KEYS:
        value = table.get(key)
        if not isinstance(value, str) or not value.strip():
            raise InputError(
                f"{where} {key} must be a text that is not empty. Fix the {key}."
            )
        values[key] = value
    return _decision(where, values)


def _decision(where: str, values: Mapping[str, str]) -> Decision:
    action = values["action"]
    if action not in ACTIONS:
        raise InputError(
            f"{where} action {action!r} is not known. Write read, metadata or drop."
        )
    return Decision(
        source=values["source"],
        rule=values["rule"],
        ref=values["ref"],
        action=action,
    )


def load_decisions(root: Path) -> list[Decision]:
    """Return the decisions in `<root>/evidence-decisions.yaml`, sorted.

    A missing or empty file means no decisions. Raises InputError when the
    file is not a YAML list of decisions, an entry has an unknown key, a value
    is not a text, an action is not read, metadata or drop, or two entries
    have the same source, rule and ref.
    """
    path = root / DECISIONS_YAML
    if not is_file(path):
        return []
    data: Any = read_yaml(path, "")
    if data is None:
        return []
    if not isinstance(data, list):
        raise InputError(
            f"{path} must be a list of decisions. "
            "Write each decision as an entry that starts with -."
        )
    entries = cast(list[Any], data)
    decisions = [_check(f"{path}: entry {n}", e) for n, e in enumerate(entries, 1)]
    seen: set[tuple[str, str, str]] = set()
    for d in decisions:
        key = (d.source, d.rule, d.ref)
        if key in seen:
            raise InputError(
                f"{path} has two decisions for source {d.source}, rule {d.rule}, "
                f"ref {d.ref}. Keep only one."
            )
        seen.add(key)
    return sorted(decisions)


def add_decision(root: Path, decision: Decision) -> None:
    """Add `decision` to `<root>/evidence-decisions.yaml`.

    A decision for the same source, rule and ref replaces the earlier one.
    The file is written again in a stable order: sorted by source, rule, ref
    and action, with the keys of each entry sorted. Raises InputError for an
    unknown action or a value that is empty.
    """
    _check("The new decision", dataclasses.asdict(decision))
    key = (decision.source, decision.rule, decision.ref)
    kept = [d for d in load_decisions(root) if (d.source, d.rule, d.ref) != key]
    entries = [dataclasses.asdict(d) for d in sorted([*kept, decision])]
    path = root / DECISIONS_YAML
    tmp = root / f".{DECISIONS_YAML}.tmp"
    tmp.write_text(yaml.safe_dump(entries, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
