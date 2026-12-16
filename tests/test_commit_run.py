"""`facts commit-run RUN` (W-15).

Synthetic data only, in a temporary git repo. Each refusal test checks the exit
code, that no traceback is printed, that no commit was made, and that the git
index and the work tree are the same as before.
"""

from __future__ import annotations

import copy
import fcntl
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from darzi.cli import main
from darzi.runs.commit import GIT, git_env
from darzi.runs.lock import lock_path

from .test_finalize import RUN, RUN_YAML
from .test_form_cli import _base  # pyright: ignore[reportPrivateUsage]

DATA = Path(__file__).parent / "data"
NEW = "2026-12-01-acme-designer"
NEW_REL = f"applications/{NEW}"
FINAL_REL = f"applications/{RUN}"
PDF = "out/Test_Person_Resume.pdf"

Capture = pytest.CaptureFixture[str]

pytestmark = pytest.mark.skipif(not Path(GIT).exists(), reason=f"no {GIT}")


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        [GIT, "-C", str(root), *args],
        capture_output=True,
        env=git_env(),
        check=True,
    )
    return done.stdout.decode("utf-8")


def _init(root: Path) -> None:
    """Make `root` a git repo with one commit of all its files."""
    (root / ".gitignore").write_text("/answers.yaml\n", encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Test Person")
    _git(root, "config", "user.email", "test.person@example.com")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "start")


def _new_run(root: Path) -> Path:
    run = root / NEW_REL
    run.mkdir()
    (run / "job.md").write_text("# Designer\n\nAcme needs a designer.\n", "utf-8")
    (run / "run.yaml").write_text(RUN_YAML, encoding="utf-8")
    return run


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A synthetic data root in git, with one new run that is not committed."""
    root = tmp_path / "root"
    shutil.copytree(DATA, root)
    _init(root)
    _new_run(root)
    return root


@pytest.fixture
def final_root(tmp_path: Path) -> Path:
    """A data root in git with an approved, finalized run that is not committed."""
    root = _base(tmp_path, True)
    _init(root)
    _git(root, "rm", "-r", "-q", "--cached", FINAL_REL)
    _git(root, "commit", "-q", "-m", "without the run")
    return root


def _state(root: Path) -> tuple[str, str, str]:
    """The HEAD commit, the index and the status of the work tree."""
    return (
        _git(root, "rev-parse", "HEAD"),
        _git(root, "ls-files", "-s"),
        _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all"),
    )


def _commit(root: Path, rel: str, *more: str) -> int:
    return main(["commit-run", str(root / rel), "--repo", str(root), *more])


def _refused(root: Path, rel: str, capsys: Capture, code: int, *more: str) -> str:
    before = _state(root)
    assert _commit(root, rel, *more) == code
    out, err = capsys.readouterr()
    assert out == ""
    assert "Traceback" not in err
    assert err.startswith("facts commit-run: ")
    assert _state(root) == before
    return err


def _files_of_head(root: Path) -> list[str]:
    text = _git(root, "show", "--name-only", "--format=", "HEAD")
    return sorted(line for line in text.splitlines() if line)


# --- Commits -------------------------------------------------------------------


def test_new_run_commits_only_its_files(root: Path, capsys: Capture) -> None:
    (root / "notes.txt").write_text("not for the commit\n", encoding="utf-8")
    head = _git(root, "rev-parse", "HEAD")
    assert _commit(root, NEW_REL) == 0
    out, _ = capsys.readouterr()
    assert out.startswith(f"facts commit-run: {NEW_REL}: commit ")
    assert _git(root, "rev-parse", "HEAD^") == head
    assert _files_of_head(root) == [f"{NEW_REL}/job.md", f"{NEW_REL}/run.yaml"]
    assert _git(root, "log", "-1", "--format=%s") == f"run {NEW}: new\n"
    # The untracked file outside the run is not touched.
    assert _git(root, "status", "--porcelain") == "?? notes.txt\n"


def test_finalized_run_commits_out_files(final_root: Path, capsys: Capture) -> None:
    assert _commit(final_root, FINAL_REL, "--json") == 0
    data: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert data["command"] == "commit-run"
    assert data["run"] == FINAL_REL
    files = _files_of_head(final_root)
    assert files == sorted(data["files"])
    assert f"{FINAL_REL}/{PDF}" in files
    assert f"{FINAL_REL}/manifest.json" in files
    assert all(f.startswith(FINAL_REL + "/") for f in files)
    assert data["commit"] == _git(final_root, "rev-parse", "HEAD").strip()


def test_message(root: Path) -> None:
    assert _commit(root, NEW_REL, "-m", "save the job post") == 0
    assert _git(root, "log", "-1", "--format=%s") == "save the job post\n"


def test_changed_file_in_run_commits(root: Path) -> None:
    assert _commit(root, NEW_REL) == 0
    (root / NEW_REL / "cover_letter.md").write_text("Dear team,\n", "utf-8")
    with (root / NEW_REL / "run.yaml").open("a", encoding="utf-8") as f:
        f.write("apply_url: https://careers.example.com/apply/1\n")
    assert _commit(root, NEW_REL) == 0
    assert _files_of_head(root) == [
        f"{NEW_REL}/cover_letter.md",
        f"{NEW_REL}/run.yaml",
    ]


def test_no_change(root: Path, capsys: Capture) -> None:
    assert _commit(root, NEW_REL) == 0
    capsys.readouterr()
    before = _state(root)
    assert _commit(root, NEW_REL) == 0
    out, _ = capsys.readouterr()
    assert out == f"facts commit-run: {NEW_REL}: no change to commit.\n"
    assert _state(root) == before


def _second_run(root: Path) -> str:
    """Make and commit a second run folder. Return its path relative to root."""
    other = root / "applications" / "2026-12-02-acme-writer"
    other.mkdir()
    (other / "job.md").write_text("# Writer\n\nAcme needs a writer.\n", "utf-8")
    (other / "run.yaml").write_text(RUN_YAML, encoding="utf-8")
    rel = f"applications/{other.name}"
    assert _commit(root, rel) == 0
    return rel


def test_batch_of_runs_commits_one_run_at_a_time(root: Path) -> None:
    """W-16: unstaged changes in another run folder do not block a run."""
    assert _commit(root, NEW_REL) == 0
    other = _second_run(root)
    # Each run gets a change after its first commit, as in step 3.
    for rel in (NEW_REL, other):
        with (root / rel / "run.yaml").open("a", encoding="utf-8") as f:
            f.write("apply_url: https://careers.example.com/apply/1\n")
        (root / rel / "cover_letter.md").write_text("Dear team,\n", "utf-8")
    index = _index_outside(root, NEW_REL)
    assert _commit(root, NEW_REL) == 0
    assert _files_of_head(root) == [f"{NEW_REL}/cover_letter.md", f"{NEW_REL}/run.yaml"]
    # The other run's changes stay in the work tree, and the index outside
    # the committed run is the same as before.
    assert _git(root, "status", "--porcelain") == (
        f" M {other}/run.yaml\n?? {other}/cover_letter.md\n"
    )
    assert _index_outside(root, NEW_REL) == index
    index = _index_outside(root, other)
    assert _commit(root, other) == 0
    assert _files_of_head(root) == [f"{other}/cover_letter.md", f"{other}/run.yaml"]
    assert _git(root, "status", "--porcelain") == ""
    assert _index_outside(root, other) == index


def _index_outside(root: Path, rel: str) -> list[str]:
    """The index entries that are not in the run folder `rel`."""
    lines = _git(root, "ls-files", "-s").splitlines()
    return [line for line in lines if f"\t{rel}/" not in line]


def test_permits_deleted_file_in_other_run(root: Path) -> None:
    other = _second_run(root)
    (root / other / "job.md").unlink()
    assert _commit(root, NEW_REL) == 0
    assert _git(root, "status", "--porcelain") == f" D {other}/job.md\n"


def test_git_variables_do_not_move_the_commit(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    (other / "file.txt").write_text("other\n", encoding="utf-8")
    _init(other)
    other_head = _git(other, "rev-parse", "HEAD")
    head = _git(root, "rev-parse", "HEAD")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
    assert _commit(root, NEW_REL) == 0
    assert _git(other, "rev-parse", "HEAD") == other_head
    assert _git(root, "rev-parse", "HEAD^") == head


# --- Refusals: other work ------------------------------------------------------


def test_refuses_changed_tracked_file_outside(root: Path, capsys: Capture) -> None:
    with (root / "questions.md").open("a", encoding="utf-8") as f:
        f.write("\nOne more line.\n")
    err = _refused(root, NEW_REL, capsys, 2)
    assert "questions.md is staged or changed" in err


def test_refuses_staged_file_outside(root: Path, capsys: Capture) -> None:
    (root / "other.txt").write_text("staged\n", encoding="utf-8")
    _git(root, "add", "other.txt")
    err = _refused(root, NEW_REL, capsys, 2)
    assert "other.txt is staged or changed" in err


def test_refuses_staged_file_in_other_run(root: Path, capsys: Capture) -> None:
    other = _second_run(root)
    capsys.readouterr()
    with (root / other / "run.yaml").open("a", encoding="utf-8") as f:
        f.write("apply_url: https://careers.example.com/apply/2\n")
    _git(root, "add", f"{other}/run.yaml")
    err = _refused(root, NEW_REL, capsys, 2)
    assert f"{other}/run.yaml is staged, and it is not in {NEW_REL}" in err


def test_refuses_staged_new_file_in_other_run(root: Path, capsys: Capture) -> None:
    other = _second_run(root)
    capsys.readouterr()
    (root / other / "notes.md").write_text("staged\n", encoding="utf-8")
    _git(root, "add", f"{other}/notes.md")
    err = _refused(root, NEW_REL, capsys, 2)
    assert f"{other}/notes.md is staged" in err


def test_refuses_rename_from_other_run(root: Path, capsys: Capture) -> None:
    other = _second_run(root)
    capsys.readouterr()
    _git(root, "mv", f"{other}/job.md", f"{NEW_REL}/other_job.md")
    err = _refused(root, NEW_REL, capsys, 2)
    assert f"{other}/job.md is staged, and it is not in {NEW_REL}" in err


def test_refuses_changed_file_directly_in_applications(
    root: Path, capsys: Capture
) -> None:
    (root / "applications" / "README.md").write_text("Runs.\n", encoding="utf-8")
    _git(root, "add", "applications/README.md")
    _git(root, "commit", "-q", "-m", "readme")
    (root / "applications" / "README.md").write_text("Changed.\n", "utf-8")
    err = _refused(root, NEW_REL, capsys, 2)
    assert "applications/README.md is staged or changed" in err


def test_refuses_answers_in_other_run(root: Path, capsys: Capture) -> None:
    other = _second_run(root)
    capsys.readouterr()
    (root / other / "answers.yaml").write_text("a: 1\n", encoding="utf-8")
    err = _refused(root, NEW_REL, capsys, 2)
    assert f"{other}/answers.yaml is a file named answers.yaml" in err


def test_refuses_rename_from_outside(root: Path, capsys: Capture) -> None:
    _git(root, "mv", "questions.md", f"{NEW_REL}/questions.md")
    err = _refused(root, NEW_REL, capsys, 2)
    assert "questions.md is staged or changed" in err


def test_refuses_answers_in_run(root: Path, capsys: Capture) -> None:
    (root / NEW_REL / "answers.yaml").write_text("a: 1\n", encoding="utf-8")
    err = _refused(root, NEW_REL, capsys, 2)
    assert f"{NEW_REL}/answers.yaml is a file named answers.yaml" in err


def test_refuses_answers_outside_run(root: Path, capsys: Capture) -> None:
    (root / "selections" / "answers.yaml").write_text("a: 1\n", encoding="utf-8")
    err = _refused(root, NEW_REL, capsys, 2)
    assert "selections/answers.yaml is a file named answers.yaml" in err


# --- Refusals: the data root and the run folder --------------------------------


def test_refuses_data_root_not_in_git(tmp_path: Path, capsys: Capture) -> None:
    root = tmp_path / "root"
    shutil.copytree(DATA, root)
    _new_run(root)
    assert _commit(root, NEW_REL) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "is not in a git repo" in err


def test_refuses_data_root_in_a_subfolder(tmp_path: Path, capsys: Capture) -> None:
    top = tmp_path / "top"
    root = top / "root"
    shutil.copytree(DATA, root)
    _init(top)
    _new_run(root)
    err = _refused(root, NEW_REL, capsys, 2)
    assert "is not the top folder of its git repo" in err


def test_refuses_folder_outside_applications(root: Path, capsys: Capture) -> None:
    err = _refused(root, "selections", capsys, 2)
    assert "is not a run folder of the data root" in err


def test_refuses_run_link(root: Path, capsys: Capture) -> None:
    os.symlink(root / NEW_REL, root / "applications" / "link")
    err = _refused(root, "applications/link", capsys, 2)
    assert "is not a run folder of the data root" in err


def test_refuses_link_in_run(root: Path, capsys: Capture) -> None:
    os.symlink(root / "questions.md", root / NEW_REL / "manifest.json")
    err = _refused(root, NEW_REL, capsys, 2)
    assert "manifest.json is a symbolic link" in err


def test_refuses_merge_in_progress(root: Path, capsys: Capture) -> None:
    head = _git(root, "rev-parse", "HEAD")
    (root / ".git" / "MERGE_HEAD").write_text(head, encoding="utf-8")
    err = _refused(root, NEW_REL, capsys, 2)
    assert "MERGE_HEAD" in err


def test_refuses_held_lock(root: Path, capsys: Capture) -> None:
    fd = os.open(lock_path(root / NEW_REL), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _refused(root, NEW_REL, capsys, 2)
    finally:
        os.close(fd)


def test_refuses_empty_message(root: Path, capsys: Capture) -> None:
    err = _refused(root, NEW_REL, capsys, 2, "-m", " ")
    assert "the commit message is empty" in err


# --- Checks that fail: exit code 1 ---------------------------------------------


def test_validate_error(tmp_path: Path, capsys: Capture) -> None:
    root = tmp_path / "root"
    shutil.copytree(DATA, root)
    path = root / "master.yaml"
    master: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    master["roles"].append(copy.deepcopy(master["roles"][0]))
    path.write_text(yaml.safe_dump(master, sort_keys=False), encoding="utf-8")
    _init(root)
    _new_run(root)
    err = _refused(root, NEW_REL, capsys, 1)
    assert "facts validate found" in err


def test_manifest_hash_mismatch(final_root: Path, capsys: Capture) -> None:
    pdf = final_root / FINAL_REL / PDF
    pdf.write_bytes(pdf.read_bytes() + b"\n")
    err = _refused(final_root, FINAL_REL, capsys, 1)
    assert "changed after finalize" in err


def test_extra_file_in_out(final_root: Path, capsys: Capture) -> None:
    (final_root / FINAL_REL / "out" / "extra.txt").write_text("x\n", "utf-8")
    err = _refused(final_root, FINAL_REL, capsys, 1)
    assert "holds other entries than the manifest files" in err
