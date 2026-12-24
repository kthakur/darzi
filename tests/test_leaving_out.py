"""Leaving things out (docs/SPEC.md section 10): R-12, must_include, R-20, R-23.

The tests of the must-include list use a temporary copy of the synthetic data
root, with a key that the test makes and a selection that the test approves.
The tests of `tailored.sources.json` and of the editorial plan use the helpers
of tests/checking.py.
"""

from __future__ import annotations

import copy
import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from darzi.cli import main
from darzi.facts.check import RunFiles, check, load_run
from darzi.facts.repo import load_master, load_rules
from darzi.facts.selection import check_selection, load_selection, selection_hash
from darzi.runs.approve import selection_text
from darzi.schemas import (
    EDITORIAL_PLAN,
    SELECTION,
    TAILORED_SOURCES,
    load_schema,
)

from .cases import case_09_remove_bullet, case_10_remove_role
from .checking import (
    ACME,
    BASE,
    FULL_MAP,
    GLOBEX,
    MASTER,
    OLD_MAP,
    RULES,
    UX,
    findings,
    found,
    run_folder,
    tailored,
    write_run,
)
from .conftest import DATA
from .signing_root import approve, setup_signing

Resume = dict[str, Any]
Edit = Callable[[Resume], Resume]

JOINED = "Ran 20 user interviews and designed a checkout flow that cut drop-off by 12%."
ACME_0 = "workExperience[0].description[0]"


@pytest.fixture
def base() -> Resume:
    return tailored()


# --- A signed temporary data root -------------------------------------------


def _ux(root: Path) -> Path:
    return root / "selections" / "ux.yaml"


def _root(tmp_path: Path, must_include: list[str] | None = None) -> Path:
    """Return a copy of tests/data with a test key and the ux selection approved."""
    root = tmp_path / "root"
    shutil.copytree(DATA, root)
    setup_signing(root, tmp_path / "keys")
    if must_include is not None:
        _add_key(_ux(root), f"must_include: {json.dumps(must_include)}")
    assert approve(root, _ux(root)) == 0
    return root


def _add_key(path: Path, line: str) -> None:
    text = path.read_text(encoding="utf-8")
    path.write_text(f"{text}{line}\n", encoding="utf-8")


def _run(root: Path, edit: Edit | None = None) -> Path:
    """Export the ux selection into a new run folder and write tailored.json."""
    run = root / "applications" / "2026-12-01-acme-designer"
    code = main(["export", str(_ux(root)), "--run", str(run), "--repo", str(root)])
    assert code == 0
    resume = json.loads((run / "base.json").read_text(encoding="utf-8"))
    if edit is not None:
        resume = edit(resume)
    (run / "tailored.json").write_text(json.dumps(resume), encoding="utf-8")
    return run


def _errors(root: Path, run: Path) -> list[tuple[str, str]]:
    result = check(load_run(run), load_rules(root), load_master(root), {})
    return [(f.rule, f.location) for f in result if f.severity == "error"]


def _map(run: Path) -> dict[str, Any]:
    return json.loads((run / "base.map.json").read_text(encoding="utf-8"))


def _write_map(run: Path, the_map: dict[str, Any]) -> None:
    (run / "base.map.json").write_text(json.dumps(the_map), encoding="utf-8")


# --- R-12 with a must-include list --------------------------------------------


def test_cases_09_and_10_pass_in_a_signed_root(tmp_path: Path) -> None:
    root = _root(tmp_path)
    assert _map(_run(root))["must_include"] == []
    assert _errors(root, _run(root, case_09_remove_bullet)) == []
    assert _errors(root, _run(root, case_10_remove_role)) == []


def test_case_09_fails_when_the_bullet_is_on_the_list(tmp_path: Path) -> None:
    root = _root(tmp_path, ["acme-research"])
    run = _run(root, case_09_remove_bullet)
    assert _errors(root, run) == [("R-12", "workExperience[0].description")]


def test_case_10_fails_when_the_role_is_on_the_list(tmp_path: Path) -> None:
    root = _root(tmp_path, ["globex"])
    run = _run(root, case_10_remove_role)
    assert _errors(root, run) == [("R-12", "workExperience[id=2]")]


def test_a_must_include_education_entry_must_stay(tmp_path: Path) -> None:
    root = _root(tmp_path, ["example-u-ba"])

    def drop(r: Resume) -> Resume:
        del r["education"][0]
        return r

    assert _errors(root, _run(root, drop)) == [("R-12", "education[id=1]")]


def test_a_bullet_of_a_removed_entry_is_reported(tmp_path: Path) -> None:
    root = _root(tmp_path, ["globex-portal"])
    run = _run(root, case_10_remove_role)
    assert _errors(root, run) == [("R-12", "workExperience[id=2]")]


def test_the_list_passes_when_each_item_is_present(tmp_path: Path) -> None:
    root = _root(tmp_path, ["acme", "acme-research", "example-u-ba"])
    assert _errors(root, _run(root)) == []


def test_a_bullet_that_drifts_does_not_count_as_present(tmp_path: Path) -> None:
    root = _root(tmp_path, ["acme-research"])

    def drift(r: Resume) -> Resume:
        r["workExperience"][ACME]["description"][2] = "Wrote the notes of a meeting."
        return r

    errors = _errors(root, _run(root, drift))
    assert ("R-12", "workExperience[0].description") in errors
    assert ("R-20", "workExperience[0].description[2]") in errors


def test_a_cited_must_include_bullet_is_present(tmp_path: Path) -> None:
    root = _root(tmp_path, ["acme-research"])

    def join(r: Resume) -> Resume:
        old = r["workExperience"][ACME]["description"]
        r["workExperience"][ACME]["description"] = [JOINED, old[1]]
        return r

    run = _run(root, join)
    sources = _sources(0, ["acme-research", "acme-checkout"])
    (run / "tailored.sources.json").write_text(json.dumps(sources), encoding="utf-8")
    assert _errors(root, run) == []


# --- The map is compared with the approved selection ---------------------------


def test_an_id_removed_from_the_map_fails(tmp_path: Path) -> None:
    root = _root(tmp_path, ["acme-research", "globex"])
    run = _run(root, case_09_remove_bullet)
    the_map = _map(run)
    the_map["must_include"] = ["globex"]
    _write_map(run, the_map)
    assert _errors(root, run) == [("R-12", "base.map.json")]


def test_the_order_of_the_list_does_not_count(tmp_path: Path) -> None:
    root = _root(tmp_path, ["acme-research", "globex"])
    run = _run(root)
    the_map = _map(run)
    the_map["must_include"] = ["globex", "acme-research"]
    _write_map(run, the_map)
    assert _errors(root, run) == []


def test_a_selection_with_no_valid_approval_fails(tmp_path: Path) -> None:
    root = _root(tmp_path, ["globex"])
    run = _run(root)
    _add_key(_ux(root), "# a comment changes nothing")
    assert _errors(root, run) == []
    text = _ux(root).read_text(encoding="utf-8")
    _ux(root).write_text(text.replace("max_pages: 2", "max_pages: 3"), "utf-8")
    assert _errors(root, run) == [("R-12", "base.map.json")]


def test_a_changed_selection_with_a_new_approval_passes(tmp_path: Path) -> None:
    """Lenient: only the must-include list is compared, not a hash."""
    root = _root(tmp_path, ["globex"])
    run = _run(root)
    text = _ux(root).read_text(encoding="utf-8")
    _ux(root).write_text(text.replace("max_pages: 2", "max_pages: 3"), "utf-8")
    assert approve(root, _ux(root)) == 0
    assert _errors(root, run) == []


def test_a_changed_list_with_a_new_approval_fails(tmp_path: Path) -> None:
    root = _root(tmp_path, ["globex"])
    run = _run(root)
    text = _ux(root).read_text(encoding="utf-8")
    _ux(root).write_text(text.replace('["globex"]', '["globex", "acme"]'), "utf-8")
    assert approve(root, _ux(root)) == 0
    assert _errors(root, run) == [("R-12", "base.map.json")]


def test_a_missing_selection_file_fails(tmp_path: Path) -> None:
    root = _root(tmp_path)
    run = _run(root)
    the_map = _map(run)
    the_map["selection"] = "selections/other.yaml"
    _write_map(run, the_map)
    assert _errors(root, run) == [("R-12", "base.map.json")]


@pytest.mark.parametrize("name", ["../selections/ux.yaml", "ux.yaml", "", None, 5])
def test_a_selection_name_of_another_form_fails(tmp_path: Path, name: Any) -> None:
    root = _root(tmp_path)
    run = _run(root)
    the_map = _map(run)
    the_map["selection"] = name
    _write_map(run, the_map)
    assert _errors(root, run) == [("R-12", "base.map.json")]


def test_a_run_outside_a_data_root_fails(tmp_path: Path, base: Resume) -> None:
    run = write_run(tmp_path / "run", base, the_map=FULL_MAP)
    result = check(load_run(run), RULES, MASTER, {})
    errors = [(f.rule, f.location) for f in result if f.severity == "error"]
    assert errors == [("R-12", "base.map.json")]


@pytest.mark.parametrize("the_map", [FULL_MAP, OLD_MAP])
def test_a_map_with_no_run_folder_fails(base: Resume, the_map: dict[str, Any]) -> None:
    run = RunFiles(base, None, BASE, the_map)
    result = check(run, RULES, MASTER, {})
    errors = [(f.rule, f.location) for f in result if f.severity == "error"]
    assert errors == [("R-12", "base.map.json")]


def test_an_old_map_outside_a_data_root_fails(tmp_path: Path, base: Resume) -> None:
    run = write_run(tmp_path / "run", base, the_map=OLD_MAP)
    result = check(load_run(run), RULES, MASTER, {})
    errors = [(f.rule, f.location) for f in result if f.severity == "error"]
    assert errors == [("R-12", "base.map.json")]


def test_an_old_map_without_the_key_still_checks(tmp_path: Path) -> None:
    root = _root(tmp_path)
    run = _run(root, case_10_remove_role)
    the_map = _map(run)
    del the_map["must_include"]
    _write_map(run, the_map)
    assert _errors(root, run) == []
    assert main(["check", str(run), "--repo", str(root)]) == 0


def test_a_map_with_the_key_deleted_fails_when_the_selection_has_a_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """To delete the key does not switch the check off."""
    root = _root(tmp_path, ["globex"])
    run = _run(root, case_10_remove_role)
    the_map = _map(run)
    del the_map["must_include"]
    _write_map(run, the_map)
    assert _errors(root, run) == [("R-12", "base.map.json")]
    assert main(["check", str(run), "--repo", str(root)]) == 1
    assert "The must-include list of the map is not the list of" in (
        capsys.readouterr().out
    )


def test_an_old_map_of_a_selection_with_no_valid_approval_fails(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    run = _run(root)
    the_map = _map(run)
    del the_map["must_include"]
    _write_map(run, the_map)
    _add_key(_ux(root), 'must_include: ["globex"]')
    assert _errors(root, run) == [("R-12", "base.map.json")]


def _other(root: Path, text: str | None = None) -> str:
    """Approve a second selection in `root`; return its name for the map."""
    path = root / "selections" / "corporate-tech.yaml"
    if text is not None:
        path = root / "selections" / "ux-full.yaml"
        path.write_text(text, encoding="utf-8")
    assert approve(root, path) == 0
    return f"selections/{path.name}"


def test_a_map_that_names_another_selection_fails(tmp_path: Path) -> None:
    """Another approved selection with an empty list does not switch it off."""
    root = _root(tmp_path, ["globex"])
    run = _run(root, case_10_remove_role)
    the_map = _map(run)
    the_map["selection"] = _other(root)
    the_map["type"] = "corporate-tech"
    the_map["must_include"] = []
    _write_map(run, the_map)
    result = check(load_run(run), load_rules(root), load_master(root), {})
    errors = [f for f in result if f.location == "base.map.json"]
    assert [(f.rule, f.severity) for f in errors] == [("R-12", "error")]
    message = errors[0].message
    for held in ("acme-design-system", "globex-support", "freelance-design"):
        assert held in message
    for held in ("plant-app", "example-state-hci"):
        assert held in message
    assert "acme-checkout" not in message


def test_a_map_with_the_type_of_another_selection_fails(tmp_path: Path) -> None:
    root = _root(tmp_path)
    run = _run(root)
    the_map = _map(run)
    the_map["type"] = "corporate-tech"
    _write_map(run, the_map)
    assert ("R-12", "base.map.json") in _errors(root, run)


def test_a_map_can_name_a_selection_that_holds_each_of_its_ids(
    tmp_path: Path,
) -> None:
    """The resume is then a correct resume of that selection."""
    root = _root(tmp_path, ["globex"])
    run = _run(root)
    text = UX.read_text(encoding="utf-8").replace("type: ux", "type: ux-full")
    the_map = _map(run)
    the_map["selection"] = _other(root, text)
    the_map["type"] = "ux-full"
    the_map["must_include"] = []
    _write_map(run, the_map)
    assert _errors(root, run) == []


def _reapprove(root: Path, old: str, new: str) -> None:
    text = _ux(root).read_text(encoding="utf-8")
    assert old in text
    _ux(root).write_text(text.replace(old, new), encoding="utf-8")
    assert approve(root, _ux(root)) == 0


def test_a_bullet_that_the_selection_lost_fails(tmp_path: Path) -> None:
    root = _root(tmp_path)
    run = _run(root)
    _reapprove(root, "[globex-portal, globex-support]", "[globex-portal]")
    assert _errors(root, run) == [("R-12", "base.map.json")]


def test_an_entry_that_the_selection_lost_fails(tmp_path: Path) -> None:
    root = _root(tmp_path)
    run = _run(root)
    _reapprove(
        root, "[example-u-ba, example-state-hci]\nskills", "[example-u-ba]\nskills"
    )
    assert _errors(root, run) == [("R-12", "base.map.json")]


def test_an_entry_in_another_section_of_the_map_fails(tmp_path: Path) -> None:
    root = _root(tmp_path)
    run = _run(root)
    the_map = _map(run)
    entry = next(e for e in the_map["entries"] if e["id"] == "plant-app")
    held = copy.deepcopy(the_map)
    entry["section"] = "workExperience"
    entry["rm_id"] = 5
    _write_map(run, the_map)
    errors = _errors(root, run)
    assert ("R-12", "base.map.json") in errors
    _write_map(run, held)
    assert _errors(root, run) == []


def test_a_selection_that_gains_an_entry_does_not_stop_a_run(tmp_path: Path) -> None:
    """There is no hash: the map of the run holds less than the selection."""
    root = _root(tmp_path)
    run = _run(root)
    the_map = _map(run)
    assert any(e["id"] == "vandelay" for e in the_map["entries"])
    the_map["entries"] = [e for e in the_map["entries"] if e["id"] != "vandelay"]
    _write_map(run, the_map)
    base = json.loads((run / "base.json").read_text(encoding="utf-8"))
    resume = json.loads((run / "tailored.json").read_text(encoding="utf-8"))
    for data, name in ((base, "base.json"), (resume, "tailored.json")):
        data["workExperience"] = [
            e for e in data["workExperience"] if "Vandelay" not in e["company"]
        ]
        (run / name).write_text(json.dumps(data), encoding="utf-8")
    assert _errors(root, run) == []


@pytest.mark.parametrize("value", ["globex", [5], {"id": "globex"}, None])
def test_a_list_of_another_kind_is_invalid_input(
    tmp_path: Path, base: Resume, value: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    the_map = {**FULL_MAP, "must_include": value}
    run = write_run(run_folder(), base, the_map=the_map)
    assert main(["check", str(run), "--repo", str(DATA)]) == 2
    assert "base.map.json: must_include is not a list of text" in (
        capsys.readouterr().err
    )


def test_the_cli_reports_a_missing_item(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path, ["globex"])
    run = _run(root, case_10_remove_role)
    assert main(["check", str(run), "--repo", str(root)]) == 1
    out = capsys.readouterr().out
    assert "error R-12 workExperience[id=2]:" in out
    assert "globex is on the must-include list" in out


# --- The selection: schema, D-21, hash, export, review text ---------------------


def _selection(must_include: Any = None) -> dict[str, Any]:
    selection = load_selection(UX)
    if must_include is not None:
        selection["must_include"] = must_include
    return selection


def _selection_errors(selection: dict[str, Any]) -> list[tuple[str, str]]:
    result = check_selection(selection, load_schema(SELECTION), MASTER, RULES, {})
    return [(f.rule, f.location) for f in result]


def test_must_include_accepts_an_entry_a_bullet_and_an_education_id() -> None:
    selection = _selection(["acme", "plant-app", "globex-portal", "example-u-ba"])
    assert _selection_errors(selection) == []


@pytest.mark.parametrize(
    "item", ["nope", "acme-accessibility", "Figma", "example-u-bsc"]
)
def test_an_id_that_is_not_in_the_selection_fails_d21(item: str) -> None:
    assert _selection_errors(_selection(["acme", item])) == [
        ("D-21", "selection: must_include")
    ]


@pytest.mark.parametrize("value", ["acme", [5], ["acme", "acme"]])
def test_a_list_of_another_kind_fails_the_schema(value: Any) -> None:
    assert [rule for rule, _ in _selection_errors(_selection(value))] == ["D-20"]


def test_a_selection_without_the_key_keeps_its_hash() -> None:
    selection = _selection()
    assert "must_include" not in selection
    assert selection_hash(selection) == (
        "bef07514b950c33349e8ce2621f35389954ff9f979aa703567b78c22ffe39fcf"
    )


def test_the_key_changes_the_hash() -> None:
    plain = selection_hash(_selection())
    assert selection_hash(_selection([])) != plain
    assert selection_hash(_selection(["acme"])) != selection_hash(_selection([]))


def test_the_export_copies_the_list(tmp_path: Path) -> None:
    assert FULL_MAP["must_include"] == []
    assert "selection_hash" not in FULL_MAP
    root = _root(tmp_path, ["globex", "acme-research"])
    assert _map(_run(root))["must_include"] == ["globex", "acme-research"]


def test_the_review_text_shows_the_list() -> None:
    selection = _selection(["acme", "acme-checkout", "plant-app", "example-u-ba"])
    lines = selection_text(selection, MASTER).splitlines()
    start = lines.index("MUST INCLUDE (a resume of this type cannot leave these out)")
    assert start == 3 and lines[2] == ""
    assert lines[start + 1 : start + 6] == [
        "- entry: Senior Product Designer | Acme",
        "- bullet: Designed a new checkout flow that cut drop-off by 12%. "
        "(Senior Product Designer | Acme)",
        "- entry: Plant Care App | Independent",
        "- education: B.A. Graphic Design | Example University",
        "",
    ]
    assert lines[start + 6] == "PROJECTS"


@pytest.mark.parametrize("value", [None, []])
def test_the_review_text_shows_an_empty_list(value: Any) -> None:
    lines = selection_text(_selection(value), MASTER).splitlines()
    assert lines[3:6] == [
        "MUST INCLUDE (a resume of this type cannot leave these out)",
        "(nothing: each entry and each bullet can be left out)",
        "",
    ]


# --- tailored.sources.json: R-20, R-13, R-21 ------------------------------------


def _sources(
    index: int, ids: list[str], *, section: str = "workExperience", rm_id: int = 1
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "entries": [
            {
                "section": section,
                "rm_id": rm_id,
                "bullets": [{"index": index, "sources": ids}],
            }
        ],
    }


def _acme(base: Resume) -> list[str]:
    return base["workExperience"][ACME]["description"]


def test_a_joined_bullet_with_two_sources_passes(base: Resume) -> None:
    old = _acme(base)
    base["workExperience"][ACME]["description"] = [JOINED, old[1]]
    sources = _sources(0, ["acme-checkout", "acme-research"])
    assert found(base, sources=sources) == []
    # The order in the file does not count.
    sources = _sources(0, ["acme-research", "acme-checkout"])
    assert found(base, sources=sources) == []


def test_a_joined_bullet_fails_without_the_file(base: Resume) -> None:
    old = _acme(base)
    base["workExperience"][ACME]["description"] = [JOINED, old[1]]
    assert ("R-13", ACME_0) in found(base)


def test_one_cited_source_passes(base: Resume) -> None:
    assert found(base, sources=_sources(0, ["acme-checkout"])) == []


def test_a_bullet_of_another_entry_fails_r20(base: Resume) -> None:
    sources = _sources(0, ["acme-checkout"], rm_id=2)
    assert ("R-20", "workExperience[1].description[0]") in found(base, sources=sources)


def test_a_bullet_of_the_entry_that_the_base_does_not_have_fails(
    base: Resume,
) -> None:
    sources = _sources(0, ["acme-checkout", "acme-accessibility"])
    assert found(base, sources=sources, only="R-20") == [("R-20", ACME_0)]


def test_one_source_cited_by_two_bullets_fails(base: Resume) -> None:
    sources = _sources(0, ["acme-checkout"])
    sources["entries"][0]["bullets"].append({"index": 1, "sources": ["acme-checkout"]})
    errors = found(base, sources=sources, only="R-20")
    assert ("R-20", "workExperience[0].description[1]") in errors
    assert ("R-20", ACME_0) not in errors


def test_one_source_two_times_in_one_list_fails(base: Resume) -> None:
    sources = _sources(0, ["acme-checkout", "acme-checkout"])
    assert found(base, sources=sources, only="R-20") == [("R-20", ACME_0)]


def test_a_number_from_a_source_that_is_not_cited_fails_r13(base: Resume) -> None:
    _acme(base)[0] = (
        "Designed a new checkout flow with 40 shared components that cut "
        "drop-off by 12%."
    )
    assert found(base, sources=_sources(0, ["acme-checkout"])) == [("R-13", ACME_0)]


def test_a_number_from_a_cited_source_passes(base: Resume) -> None:
    old = _acme(base)
    base["workExperience"][ACME]["description"] = [
        "Designed a new checkout flow that cut drop-off by 12% and built a "
        "design system in Figma with 40 shared components.",
        old[2],
    ]
    sources = _sources(0, ["acme-checkout", "acme-design-system"])
    assert found(base, sources=sources) == []


def test_a_term_from_a_source_that_is_not_cited_fails_r21(base: Resume) -> None:
    base["workExperience"][GLOBEX]["description"][1] = (
        "Rewrote 30 help articles in React for the support center."
    )
    sources = _sources(1, ["globex-support"], rm_id=2)
    assert found(base, sources=sources) == [
        ("R-21", "workExperience[1].description[1]")
    ]


def test_a_cited_source_that_the_bullet_does_not_use_fails(base: Resume) -> None:
    old = _acme(base)
    base["workExperience"][ACME]["description"] = [old[0], old[1]]
    sources = _sources(0, ["acme-checkout", "acme-research"])
    result = found(base, sources=sources)
    assert result == [("R-20", ACME_0)]


def test_one_word_of_a_source_is_not_enough(base: Resume) -> None:
    old = _acme(base)
    base["workExperience"][ACME]["description"] = [
        "Designed a new checkout flow that cut drop-off by 12% after interviews.",
        old[1],
    ]
    sources = _sources(0, ["acme-checkout", "acme-research"])
    assert found(base, sources=sources) == [("R-20", ACME_0)]


def test_the_share_comes_from_rules_yaml(base: Resume) -> None:
    old = _acme(base)
    base["workExperience"][ACME]["description"] = [
        "Designed a new checkout flow that cut drop-off by 12% after interviews.",
        old[1],
    ]
    rules = copy.deepcopy(RULES)
    rules["provenance"]["min_source_share"] = 0.1
    sources = _sources(0, ["acme-checkout", "acme-research"])
    assert found(base, sources=sources, rules=rules) == []


def test_a_cited_bullet_that_drifts_fails(base: Resume) -> None:
    _acme(base)[0] = "Wrote the notes of a long meeting about a checkout flow."
    sources = _sources(0, ["acme-checkout"])
    result = [f for f in findings(base, sources=sources) if f.rule == "R-20"]
    assert {f.location for f in result} == {ACME_0}
    assert any("drifts from its cited source facts" in f.message for f in result)


def test_a_bullet_that_is_not_listed_is_paired_as_before(base: Resume) -> None:
    """The cited source is not free for the pairing of the other bullets."""
    old = _acme(base)
    base["workExperience"][ACME]["description"] = [JOINED, old[0]]
    sources = _sources(0, ["acme-checkout", "acme-research"])
    errors = found(base, sources=sources)
    assert ("R-20", "workExperience[0].description[1]") in errors


def test_more_than_four_sources_fail(base: Resume) -> None:
    ids = ["acme-checkout", "acme-design-system", "acme-research", "a", "b"]
    assert ("R-20", ACME_0) in found(base, sources=_sources(0, ids), only="R-20")


@pytest.mark.parametrize(
    "sources",
    [
        _sources(7, ["acme-checkout"]),
        _sources(0, ["acme-checkout"], rm_id=99),
        _sources(0, ["example-u-ba"], section="education"),
    ],
)
def test_an_entry_or_an_index_that_does_not_exist_fails(
    base: Resume, sources: dict[str, Any]
) -> None:
    assert found(base, sources=sources, only="R-20") == [
        ("R-20", "tailored.sources.json")
    ]


def test_an_index_listed_two_times_fails(base: Resume) -> None:
    sources = _sources(0, ["acme-checkout"])
    sources["entries"][0]["bullets"].append({"index": 0, "sources": ["acme-research"]})
    assert ("R-20", "tailored.sources.json") in found(base, sources=sources)


def test_a_removed_entry_in_the_file_fails(base: Resume) -> None:
    del base["workExperience"][GLOBEX]
    sources = _sources(0, ["globex-portal"], rm_id=2)
    assert found(base, sources=sources) == [("R-20", "tailored.sources.json")]


def test_the_sources_file_is_read_from_the_run_folder(
    tmp_path: Path, base: Resume
) -> None:
    old = _acme(base)
    base["workExperience"][ACME]["description"] = [JOINED, old[1]]
    run = write_run(run_folder(), base)
    assert main(["check", str(run), "--repo", str(DATA)]) == 1
    sources = _sources(0, ["acme-checkout", "acme-research"])
    (run / "tailored.sources.json").write_text(json.dumps(sources), encoding="utf-8")
    assert main(["check", str(run), "--repo", str(DATA)]) == 0


@pytest.mark.parametrize(
    "text",
    [
        "{}",
        "[]",
        "{not json",
        json.dumps({"schema_version": 2, "entries": []}),
        json.dumps(_sources(0, [])),
        json.dumps(_sources(-1, ["acme-checkout"])),
        json.dumps({**_sources(0, ["acme-checkout"]), "note": "x"}),
    ],
)
def test_a_sources_file_that_is_not_valid_is_invalid_input(
    tmp_path: Path, base: Resume, text: str, capsys: pytest.CaptureFixture[str]
) -> None:
    run = write_run(run_folder(), base)
    (run / "tailored.sources.json").write_text(text, encoding="utf-8")
    assert main(["check", str(run), "--repo", str(DATA)]) == 2
    assert "tailored.sources.json" in capsys.readouterr().err
    assert not (run / "check.json").exists()


# --- editorial_plan.yaml and R-23 -----------------------------------------------

PLAN: dict[str, Any] = {
    "identity": "A product designer who tests each idea with users.",
    "central_argument": "Design decisions that come from research.",
    "employer_problem": "The checkout of the web store loses buyers.",
    "primary_evidence": [{"id": "acme-checkout", "shows": "A result with a number."}],
    "supporting_evidence": ["acme-research"],
    "minimize": "Support work.",
    "omit": ["vandelay", "globex-support"],
    "hiring_risks": ["No work in this industry."],
    "unresolved_evidence": ["The size of the team."],
    "tone": "Plain and direct.",
}


def _omit(*ids: str) -> dict[str, Any]:
    return {"omit": list(ids)}


def test_no_plan_gives_no_finding(base: Resume) -> None:
    assert found(base, only="R-23") == []


def test_a_plan_with_no_omit_gives_no_finding(base: Resume) -> None:
    assert found(base, plan={"tone": "Plain."}) == []
    assert found(base, plan={}) == []


def test_an_omitted_entry_that_appears_fails(base: Resume) -> None:
    assert found(base, plan=_omit("globex")) == [("R-23", "workExperience[1]")]


def test_an_omitted_entry_that_is_absent_passes(base: Resume) -> None:
    del base["workExperience"][GLOBEX]
    assert found(base, plan=_omit("globex")) == []


def test_an_omitted_education_entry_that_appears_fails(base: Resume) -> None:
    assert found(base, plan=_omit("example-u-ba")) == [("R-23", "education[0]")]


def test_an_omitted_bullet_that_appears_fails(base: Resume) -> None:
    assert found(base, plan=_omit("acme-research")) == [
        ("R-23", "workExperience[0].description[2]")
    ]


def test_an_omitted_bullet_that_is_absent_passes(base: Resume) -> None:
    _acme(base).pop()
    assert found(base, plan=_omit("acme-research")) == []


def test_an_omitted_bullet_that_a_bullet_cites_fails(base: Resume) -> None:
    old = _acme(base)
    base["workExperience"][ACME]["description"] = [JOINED, old[1]]
    sources = _sources(0, ["acme-checkout", "acme-research"])
    assert found(base, sources=sources, plan=_omit("acme-research")) == [
        ("R-23", ACME_0)
    ]


def test_an_omit_id_that_the_map_does_not_hold_fails(base: Resume) -> None:
    assert found(base, plan=_omit("acme-accessibility")) == [
        ("R-23", "editorial_plan.yaml")
    ]


def test_the_full_plan_is_valid_and_only_omit_is_read(
    tmp_path: Path, base: Resume
) -> None:
    del base["workExperience"][3]
    base["workExperience"][GLOBEX]["description"].pop()
    run = write_run(run_folder(), base)
    (run / "editorial_plan.yaml").write_text(yaml.safe_dump(PLAN), encoding="utf-8")
    assert main(["check", str(run), "--repo", str(DATA)]) == 0
    assert load_run(run).plan == PLAN


def test_the_cli_reports_r23(
    tmp_path: Path, base: Resume, capsys: pytest.CaptureFixture[str]
) -> None:
    run = write_run(run_folder(), base)
    (run / "editorial_plan.yaml").write_text(yaml.safe_dump(PLAN), encoding="utf-8")
    assert main(["check", str(run), "--repo", str(DATA)]) == 1
    out = capsys.readouterr().out
    assert "error R-23 workExperience[3]:" in out
    assert "error R-23 workExperience[1].description[1]:" in out


@pytest.mark.parametrize(
    "text",
    [
        "omit: globex\n",
        "omit: [5]\n",
        "- omit\n",
        "approve: true\n",
        "primary_evidence: [{id: acme}]\n",
        "omit: [globex\n",
    ],
)
def test_a_plan_that_is_not_valid_is_invalid_input(
    tmp_path: Path, base: Resume, text: str, capsys: pytest.CaptureFixture[str]
) -> None:
    run = write_run(run_folder(), base)
    (run / "editorial_plan.yaml").write_text(text, encoding="utf-8")
    assert main(["check", str(run), "--repo", str(DATA)]) == 2
    assert "editorial_plan.yaml" in capsys.readouterr().err
    assert not (run / "check.json").exists()


def test_an_empty_plan_file_is_a_plan_with_no_keys(
    tmp_path: Path, base: Resume
) -> None:
    run = write_run(run_folder(), base)
    (run / "editorial_plan.yaml").write_text("", encoding="utf-8")
    assert main(["check", str(run), "--repo", str(DATA)]) == 0


def test_the_plan_schema_holds_no_personal_text() -> None:
    for name in (EDITORIAL_PLAN, TAILORED_SOURCES):
        text = json.dumps(load_schema(name))
        for word in ("Test Person", "Acme", "example.com", "555-01"):
            assert word not in text


def test_rules_yaml_needs_plan_omit(
    tmp_path: Path, base: Resume, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "root"
    shutil.copytree(DATA, root)
    rules = yaml.safe_load((root / "rules.yaml").read_text(encoding="utf-8"))
    del rules["plan_omit"]
    (root / "rules.yaml").write_text(yaml.safe_dump(rules), encoding="utf-8")
    run = write_run(run_folder(), base)
    assert main(["check", str(run), "--repo", str(root)]) == 2
    assert "rules.yaml has no entry plan_omit." in capsys.readouterr().err
