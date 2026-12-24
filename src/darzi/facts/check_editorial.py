"""Rules about what a tailored resume leaves out (docs/SPEC.md section 10).

R-12, second part: each item on the must-include list of the selection stays,
and the list in `base.map.json` is the list of the approved selection. R-23: no
item that `editorial_plan.yaml` omits appears. check_structure.py has the first
part of R-12 (no added entry, no added bullet).
"""

import re
from pathlib import Path
from typing import Any

from darzi.config import load_config
from darzi.facts.check_provenance import Use, all_uses, threshold_of
from darzi.facts.check_structure import Context, Pair
from darzi.facts.repo import InputError
from darzi.facts.selection import is_approved, load_selection
from darzi.facts.validate import Finding
from darzi.paths import is_file

BASE_MAP = "base.map.json"
PLAN = "editorial_plan.yaml"
MUST_INCLUDE = "must_include"
APPLICATIONS = "applications"
SELECTIONS = "selections"
EXPORT_AGAIN = "Run facts export again."
# Section of the map -> key of the selection that holds its entries.
SECTION_KEYS = {"workExperience": "work", "personalProjects": "projects"}
# The form of `selection` in base.map.json: one file of selections/. On Windows
# `facts export` writes the path with a backslash.
SELECTION_NAME = re.compile(r"selections[/\\]([^/\\]+\.yaml)")


def _f(rule: dict[str, Any], where: str, message: str, text: str = "") -> Finding:
    return Finding(rule["id"], rule["severity"], where, message, text)


def _texts(value: Any) -> list[str]:
    """Return `value` when it is a list of text, else an empty list."""
    if isinstance(value, list) and all(isinstance(v, str) for v in value):  # pyright: ignore[reportUnknownVariableType]
        return list(value)  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    return []


def _used(uses: list[Use], threshold: float | None) -> dict[str, int]:
    """Return {base bullet id: index of the tailored bullet that uses it}.

    A cited id counts. A paired id counts when the similarity is at or above
    `threshold`; with no threshold, each paired id counts.
    """
    found: dict[str, int] = {}
    for use in uses:
        if use.cited or threshold is None or use.score >= threshold:
            for bullet_id in use.ids:
                found.setdefault(bullet_id, use.index)
    return found


def _bullet_uses(ctx: Context) -> dict[tuple[str, Any], list[Use]]:
    return {(p.section, p.rm_id): uses for p, uses in all_uses(ctx)}


def _holder(ctx: Context, fact_id: str) -> tuple[Pair | None, bool]:
    """Return (the pair that holds `fact_id`, True when it is a bullet id)."""
    for p in ctx.pairs:
        if p.master_id == fact_id:
            return p, False
    for p in ctx.pairs:
        if fact_id in p.bullet_ids:
            return p, True
    return None, False


# --- R-12: the must-include list ----------------------------------------------------


def must_include_findings(ctx: Context) -> list[Finding]:
    """R-12: each must-include entry and bullet of the map is in the resume."""
    rule = ctx.rules["same_shape"]
    uses = _bullet_uses(ctx)
    threshold = threshold_of(ctx.rules)
    findings: list[Finding] = []
    for fact_id in _texts(ctx.the_map.get(MUST_INCLUDE)):
        p, is_bullet = _holder(ctx, fact_id)
        if p is None:
            findings.append(
                _f(
                    rule,
                    BASE_MAP,
                    f"The must-include list names {fact_id}, which the map does "
                    f"not hold. {EXPORT_AGAIN}",
                )
            )
        elif p.tailored is None:
            what = f"Bullet {fact_id} of this entry" if is_bullet else fact_id
            findings.append(
                _f(
                    rule,
                    p.location,
                    f"{what} is on the must-include list of the selection. Put "
                    "the entry back.",
                )
            )
        elif is_bullet and fact_id not in _used(
            uses.get((p.section, p.rm_id), []), threshold
        ):
            findings.append(
                _f(
                    rule,
                    f"{p.location}.description",
                    f"Bullet {fact_id} is on the must-include list of the "
                    "selection. Put it back, or cite it in tailored.sources.json.",
                )
            )
    return findings


# --- R-12: the map and the approved selection ----------------------------------------


def _selection_path(folder: Path | None, name: Any) -> tuple[Path, Path] | str:
    """Return (data root, selection file) for a run folder, or the problem."""
    if folder is None:
        return "the run has no folder, so its selection cannot be read"
    real = folder.resolve()
    if real.parent.name != APPLICATIONS:
        return f"{folder} is not an {APPLICATIONS}/<run> folder of a data root"
    match = SELECTION_NAME.fullmatch(name) if isinstance(name, str) else None
    if match is None:
        return (
            f"the map names the selection {name!r}, which is not of the form "
            f"{SELECTIONS}/<type>.yaml"
        )
    root = real.parent.parent
    return root, root / SELECTIONS / match.group(1)


def map_findings(
    the_map: dict[str, Any], folder: Path | None, rules: dict[str, Any]
) -> list[Finding]:
    """R-12: the map agrees with the approved selection that it names.

    `base.map.json` has no signature, so a changed map is found here, for each
    run. The selection file that the map names must have a valid approval, the
    same `type` and the same must-include list (the order does not count), and
    it must hold each entry and each bullet of the map. A map without the key
    `must_include` has an empty list: the key cannot switch the comparison off.
    """
    rule = rules["same_shape"]

    def problem(what: str, fix: str = EXPORT_AGAIN) -> list[Finding]:
        return [
            _f(rule, BASE_MAP, f"The must-include list has no proof: {what}. {fix}")
        ]

    found = _selection_path(folder, the_map.get("selection"))
    if isinstance(found, str):
        return problem(found)
    root, path = found
    if not is_file(path):
        return problem(f"{path} does not exist")
    try:
        selection = load_selection(path)
        settings = load_config(root).approval
    except InputError as exc:
        return problem(str(exc).rstrip("."), "Correct the file.")
    verdict = is_approved(root, settings, path, selection)
    if not verdict.approved:
        return problem(
            f"{path} has no valid approval ({verdict.reason})",
            f"The owner runs: facts approve {path}",
        )
    problems: list[str] = []
    if the_map.get("type") != selection.get("type"):
        problems.append(
            f"The map has the type {the_map.get('type')!r}, which is not the "
            f"type of {path}."
        )
    strangers = _strangers(the_map, selection)
    if strangers:
        problems.append(
            f"The map holds {', '.join(strangers)}, which {path} does not hold "
            "in the same place."
        )
    if sorted(_texts(selection.get(MUST_INCLUDE))) != sorted(
        _texts(the_map.get(MUST_INCLUDE))
    ):
        problems.append(f"The must-include list of the map is not the list of {path}.")
    if not problems:
        return []
    return [_f(rule, BASE_MAP, f"{' '.join(problems)} {EXPORT_AGAIN}")]


def _strangers(the_map: dict[str, Any], selection: dict[str, Any]) -> list[str]:
    """Return each entry id and bullet id of the map that the selection lacks.

    An entry counts only in its own section, and a bullet only in its own entry.
    """
    held: dict[tuple[str, str], set[str]] = {}
    for section, key in SECTION_KEYS.items():
        picks: Any = selection.get(key) or []
        for pick in picks:
            if isinstance(pick, dict):
                one: Any = pick
                held[(section, str(one.get("id")))] = set(_texts(one.get("bullets")))
    for edu_id in _texts(selection.get("education")):
        held[("education", edu_id)] = set()
    strangers: list[str] = []
    entries: Any = the_map.get("entries") or []
    for entry in entries:
        place = (str(entry.get("section")), str(entry.get("id")))
        if place not in held:
            strangers.append(place[1])
            continue
        bullets: Any = entry.get("bullets") or []
        strangers += [str(b) for b in bullets if b not in held[place]]
    return strangers


# --- R-23: the omit list of the editorial plan ----------------------------------------


def r23_plan_omit(ctx: Context, plan: dict[str, Any] | None) -> list[Finding]:
    """R-23: no entry and no bullet that the editorial plan omits appears.

    With no plan, the rule gives no finding. A bullet appears when
    `tailored.sources.json` cites it, or when the pairing of R-20 pairs a
    tailored bullet with it, at any similarity.
    """
    if not plan:
        return []
    rule = ctx.rules["plan_omit"]
    uses = _bullet_uses(ctx)
    findings: list[Finding] = []
    for fact_id in _texts(plan.get("omit")):
        p, is_bullet = _holder(ctx, fact_id)
        if p is None:
            findings.append(
                _f(
                    rule,
                    PLAN,
                    f"omit names {fact_id}, which base.map.json does not hold. "
                    "Correct the id, or remove it from omit.",
                )
            )
        elif p.tailored is None:
            continue
        elif not is_bullet:
            findings.append(
                _f(
                    rule,
                    p.location,
                    f"{fact_id} is on the omit list of {PLAN}. Remove the "
                    "entry, or change the plan.",
                )
            )
        else:
            index = _used(uses.get((p.section, p.rm_id), []), None).get(fact_id)
            if index is not None:
                findings.append(
                    _f(
                        rule,
                        f"{p.location}.description[{index}]",
                        f"This bullet uses {fact_id}, which is on the omit list "
                        f"of {PLAN}. Remove the bullet, or change the plan.",
                        str((p.tailored.get("description") or [])[index]),
                    )
                )
    return findings
