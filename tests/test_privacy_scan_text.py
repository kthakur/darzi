"""Tests of the text mode of scripts/privacy_scan.py (`--text FILE` or `--text -`).

Each test uses a synthetic data root in a temporary folder. No test reads the
real data root.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.test_privacy_scan import MASTER, RULES

ROOT = Path(__file__).resolve().parent.parent
SCAN = ROOT / "scripts" / "privacy_scan.py"


@pytest.fixture
def data_root(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    root.mkdir()
    (root / "rules.yaml").write_text(yaml.safe_dump(RULES), encoding="utf-8")
    (root / "master.yaml").write_text(yaml.safe_dump(MASTER), encoding="utf-8")
    return root


def run_text(
    data_root: Path | None,
    *args: str,
    stdin: str = "",
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("DARZI_DATA_ROOT", None)
    if data_root is not None:
        env["DARZI_DATA_ROOT"] = str(data_root)
    return subprocess.run(
        [sys.executable, str(SCAN), *args],
        cwd=cwd,
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
    )


def write_text(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "body.md"
    path.write_text(text, encoding="utf-8")
    return path


def test_term_in_file_fails_with_line_only(tmp_path: Path, data_root: Path) -> None:
    body = write_text(tmp_path, "A clean line.\nStudied at Gallowmere College.\n")
    result = run_text(data_root, "--text", str(body))
    assert result.returncode == 1
    assert "line 2: private data." in result.stderr
    assert "Gallowmere" not in result.stderr + result.stdout


def test_clean_file_passes(tmp_path: Path, data_root: Path) -> None:
    body = write_text(tmp_path, "Acme Example Corp only.\nSample at example.com.\n")
    result = run_text(data_root, "--text", str(body))
    assert result.returncode == 0, result.stderr
    assert "no findings" in result.stderr


def test_term_on_standard_input_fails(data_root: Path) -> None:
    result = run_text(data_root, "--text", "-", stdin="One.\nTwo.\nClient: Orvanta.\n")
    assert result.returncode == 1
    assert "line 3: private data." in result.stderr
    assert "orvanta" not in (result.stderr + result.stdout).lower()


def test_clean_standard_input_passes(data_root: Path) -> None:
    result = run_text(data_root, "--text", "-", stdin="Nothing private here.\n")
    assert result.returncode == 0, result.stderr


def test_each_line_with_a_term_is_reported(tmp_path: Path, data_root: Path) -> None:
    body = write_text(tmp_path, "Orvanta.\nclean\nACME HOLDINGS and Tidewatch\n")
    result = run_text(data_root, "--text", str(body))
    assert result.returncode == 1
    assert "line 1: private data." in result.stderr
    assert "line 3: private data." in result.stderr
    assert "line 2:" not in result.stderr
    assert result.stderr.count("line 3:") == 1


def test_allow_list_and_project_name_pass(tmp_path: Path, data_root: Path) -> None:
    (data_root / "privacy_scan_allow.txt").write_text("Orvanta\n", encoding="utf-8")
    body = write_text(tmp_path, "Orvanta and Darzi.\n")
    assert run_text(data_root, "--text", str(body)).returncode == 0


def test_owner_name_fails_in_text(tmp_path: Path, data_root: Path) -> None:
    body = write_text(tmp_path, "Written by Test Person.\n")
    assert run_text(data_root, "--text", str(body)).returncode == 1


def test_missing_data_root_fails(tmp_path: Path) -> None:
    body = write_text(tmp_path, "Clean text.\n")
    result = run_text(None, "--text", str(body))
    assert result.returncode == 1
    assert "DARZI_DATA_ROOT is not set" in result.stderr
    assert len(result.stderr.strip().splitlines()) == 1


def test_data_root_not_a_folder_fails(tmp_path: Path) -> None:
    body = write_text(tmp_path, "Clean text.\n")
    result = run_text(tmp_path / "absent", "--text", str(body))
    assert result.returncode == 1
    assert "DARZI_DATA_ROOT is not a folder" in result.stderr


def test_missing_text_file_fails(tmp_path: Path, data_root: Path) -> None:
    result = run_text(data_root, "--text", str(tmp_path / "absent.md"))
    assert result.returncode == 1
    assert "text file is not found" in result.stderr


def test_show_terms_shows_the_term(tmp_path: Path, data_root: Path) -> None:
    body = write_text(tmp_path, "Studied at Gallowmere College.\n")
    result = run_text(data_root, "--text", str(body), "--show-terms")
    assert result.returncode == 1
    assert "Gallowmere College" in result.stderr


def test_text_with_remote_is_invalid(tmp_path: Path, data_root: Path) -> None:
    body = write_text(tmp_path, "Clean text.\n")
    result = run_text(data_root, "origin", "--text", str(body))
    assert result.returncode == 2


def test_no_remote_and_no_text_is_invalid(data_root: Path) -> None:
    result = run_text(data_root)
    assert result.returncode == 2
    assert "remote" in result.stderr
