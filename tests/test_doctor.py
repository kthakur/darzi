"""Tests of `facts doctor` with a synthetic data root and fake tools.

No test makes a network call (the autouse fixture of conftest.py) or starts a
real program, except the tests that use a throw-away key in `tmp_path` with
the real ssh-keygen.
"""

from __future__ import annotations

import base64
import builtins
import http.server
import io
import json
import os
import shutil
import socket
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from darzi import __version__, cli, doctor
from darzi.doctor import (
    FAIL,
    OK,
    RELEASE_URL,
    WARN,
    Check,
    ProgramFailed,
    Tools,
    key_fingerprint,
    newest_tag,
    parse_allowed_signers,
    run_doctor,
    run_program,
)
from darzi.render import pages
from darzi.render.port import RenderError
from darzi.runs.approve_lock import (
    LockInfo,
    lock_path,
    make_control,
    remove_control,
    take_lock,
)
from darzi.runs.passkey import KEY_TYPE, allowed_signers_line, b64url, fingerprint
from darzi.runs.signing import SSH_KEYGEN

from .conftest import DATA
from .passkey_fakes import RP_ID, SoftPasskey

BLOB = base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519 synthetic key").decode()
FP = key_fingerprint(BLOB) or ""
OTHER_BLOB = base64.b64encode(b"another synthetic key").decode()
OTHER_FP = key_fingerprint(OTHER_BLOB) or ""
TAILSCALE = Path("/fake/tailscale")
COMMIT = "950b700" + "a" * 33
NEWER = "1234567" + "b" * 33
NAMES = [
    "versions",
    "data root",
    "facts.toml",
    "approval settings",
    "allowed_signers",
    "ssh-keygen",
    "OpenSSH version",
    "key file",
    "key fingerprint",
    "key passphrase",
    "ssh-agent",
    "signer history",
    "renderer settings",
    "renderer commit",
    "release tags",
    "renderer records",
    "renderer backend",
    "renderer frontend",
    "LibreOffice",
    "form settings",
]

Answer = tuple[int, str, str] | Exception


def facts_toml(key_file: Path, clone: Path, **change: str) -> str:
    values = {
        "allowed_signers": "allowed_signers",
        "key": str(key_file),
        "path": str(clone),
        "commit": "950b700",
        "data_dir": ".rm-data",
        "frontend_url": "http://localhost:3000",
        "backend_url": "http://127.0.0.1:8000",
        "form": '[form]\nblocked_hosts = ["jobs.example.com"]\n',
    }
    values.update(change)
    commit = f'commit = "{values["commit"]}"\n' if values["commit"] else ""
    return (
        '[owner]\nname = "Test Person"\n\n'
        '[approval]\nsigner = "owner"\nnamespace = "darzi-approval"\n'
        f'allowed_signers = "{values["allowed_signers"]}"\nkey = "{values["key"]}"\n\n'
        '[render]\nadapter = "resume-matcher"\n\n[render.resume_matcher]\n'
        f'path = "{values["path"]}"\n{commit}data_dir = "{values["data_dir"]}"\n'
        f'frontend_url = "{values["frontend_url"]}"\n'
        f'backend_url = "{values["backend_url"]}"\n\n{values["form"]}'
    )


class Setup:
    """A synthetic data root, a key file, a clone and fake tools."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "root"
        shutil.copytree(DATA, self.root)
        (self.root / ".rm-data").mkdir()
        self.database = self.root / ".rm-data" / doctor.RM_DATABASE
        self.database.write_bytes(b"")
        self.key = tmp_path / "keys" / "approval_key"
        self.key.parent.mkdir()
        self.key.write_text("not a real key\n", encoding="utf-8")
        self.key.chmod(0o600)
        self.clone = tmp_path / "rm"
        (self.clone / "apps" / "backend").mkdir(parents=True)
        (self.clone / ".git").mkdir()
        (self.clone / ".git" / "HEAD").write_text(COMMIT + "\n", encoding="utf-8")
        self.ssh_add = tmp_path / "bin" / "ssh-add"
        self.ssh_add.parent.mkdir()
        self.ssh_add.write_text("", encoding="utf-8")
        self.signers(f'owner namespaces="darzi-approval" ssh-ed25519 {BLOB} test\n')
        self.toml()
        self.calls: list[tuple[list[str], float]] = []
        self.requests: list[httpx.Request] = []
        self.answers: dict[str, Answer] = {
            "version": (0, "", "OpenSSH_9.9p1, LibreSSL 3.3.6\n"),
            "fingerprint": (0, f"256 {FP} test (ED25519)\n", ""),
            "passphrase": (
                255,
                "",
                "Load key: incorrect passphrase supplied to decrypt private key\n",
            ),
            "agent": (1, "The agent has no identities.\n", ""),
            "records": (0, '{"resumes": []}', ""),
            "tailscale": (0, "{}", ""),
        }
        self.tags: list[dict[str, Any]] = [
            {"name": "v1.1.0", "commit": {"sha": COMMIT}},
            {"name": "v1.0.9", "commit": {"sha": NEWER}},
            {"name": "nightly", "commit": {"sha": NEWER}},
        ]
        self.health = httpx.Response(200, json={"status": "healthy"})
        self.addresses = ["127.0.0.1", "::1"]
        self.soffice: Path | None = Path("/fake/soffice")
        self.tailscale: Path | None = TAILSCALE

    def signers(self, text: str) -> None:
        (self.root / "allowed_signers").write_text(text, encoding="utf-8")

    def toml(self, **change: str) -> None:
        text = facts_toml(self.key, self.clone, **change)
        (self.root / "facts.toml").write_text(text, encoding="utf-8")

    def run(self, args: Sequence[str], timeout: float) -> tuple[int, str, str]:
        argv = list(args)
        self.calls.append((argv, timeout))
        if argv[0] == doctor.SSH:
            kind = "version"
        elif argv[0] == SSH_KEYGEN and argv[1] == "-l":
            kind = "fingerprint"
        elif argv[0] == SSH_KEYGEN and argv[1] == "-y":
            kind = "passphrase"
        elif argv[0] == doctor.SSH_ADD:
            kind = "agent"
        elif argv[0] == str(TAILSCALE):
            kind = "tailscale"
        else:
            kind = "records"
        answer = self.answers[kind]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "api.github.com":
            return httpx.Response(200, json=self.tags)
        return self.health

    def resolve(self, host: str) -> list[str]:
        return self.addresses

    def tools(self, run: Callable[[Sequence[str], float], Any] | None = None) -> Tools:
        return Tools(
            run=run or self.run,
            transport=httpx.MockTransport(self.handle),
            resolver=self.resolve,
            find_soffice=lambda: self.soffice,
            find_tailscale=lambda: self.tailscale,
        )

    def doctor(self, offline: bool = False) -> dict[str, Check]:
        checks = run_doctor(self.root, offline, self.tools())
        assert [c.name for c in checks] == NAMES
        return {c.name: c for c in checks}


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    made = Setup(tmp_path)
    monkeypatch.setattr(doctor, "SSH_ADD", str(made.ssh_add))
    return made


def statuses(checks: dict[str, Check]) -> dict[str, str]:
    return {name: c.status for name, c in checks.items()}


# --- The whole report -------------------------------------------------------------


def test_each_check_is_ok_on_a_good_set_up(setup: Setup) -> None:
    checks = setup.doctor()
    assert set(statuses(checks).values()) == {OK}, checks
    assert FP in checks["key fingerprint"].detail
    assert "has a passphrase" in checks["key passphrase"].detail


def test_the_text_output_and_exit_code_0(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli._doctor(setup.root, False, False, setup.tools()) == 0  # pyright: ignore[reportPrivateUsage]
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == len(NAMES) + 1
    assert lines[0].startswith(f"ok   versions: darzi {__version__}, Python ")
    assert lines[-1] == "facts doctor: 20 checks, 0 WARN, 0 FAIL."


def test_a_fail_gives_exit_code_1_and_json(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    setup.soffice = None
    assert cli._doctor(setup.root, False, True, setup.tools()) == 1  # pyright: ignore[reportPrivateUsage]
    data = json.loads(capsys.readouterr().out)
    assert data["schema_version"] == 1 and data["command"] == "doctor"
    assert data["ok"] is False
    [office] = [c for c in data["checks"] if c["name"] == "LibreOffice"]
    assert office == {
        "name": "LibreOffice",
        "status": FAIL,
        "ok": False,
        "detail": pages.INSTALL_HINT,
    }


def test_a_warning_keeps_exit_code_0(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli._doctor(setup.root, True, False, setup.tools()) == 0  # pyright: ignore[reportPrivateUsage]
    out = capsys.readouterr().out
    assert "WARN release tags: not checked: --offline" in out
    assert "facts doctor: 20 checks, 1 WARN, 0 FAIL." in out


def test_no_data_root_is_invalid_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["doctor", "--repo", str(tmp_path)]) == 2
    assert "No master.yaml found" in capsys.readouterr().err


def test_a_facts_toml_that_is_not_valid_is_invalid_input(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    (setup.root / "facts.toml").write_text("[owner\n", encoding="utf-8")
    assert cli._doctor(setup.root, True, False, setup.tools()) == 2  # pyright: ignore[reportPrivateUsage]
    assert capsys.readouterr().out == ""


def test_a_failed_check_does_not_stop_the_others(setup: Setup) -> None:
    setup.key.unlink()
    setup.answers["records"] = ProgramFailed("no uv")
    checks = setup.doctor()
    assert checks["key file"].status == FAIL
    assert checks["renderer records"].status == FAIL
    assert checks["LibreOffice"].status == OK
    assert checks["form settings"].status == OK
    assert checks["renderer backend"].status == OK


def test_each_line_goes_through_the_line_function(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    setup.answers["fingerprint"] = ProgramFailed("bad\nline\x1b[31m\u2028end")
    cli._doctor(setup.root, True, False, setup.tools())  # pyright: ignore[reportPrivateUsage]
    out = capsys.readouterr().out
    [line] = [x for x in out.splitlines() if " key fingerprint:" in x]
    assert line == "FAIL key fingerprint: bad?line?[31m?end"
    assert len(out.splitlines()) == len(NAMES) + 1


# --- Hard rule 5: no signature, no key read, no prompt ---------------------------


def test_each_program_call_cannot_prompt(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def spy(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs))
        argv = list(args)
        return subprocess.CompletedProcess(argv, *setup.run(argv, kwargs["timeout"]))

    monkeypatch.setattr(doctor.subprocess, "run", spy)
    checks = run_doctor(setup.root, False, setup.tools(run=run_program))
    assert {c.status for c in checks} == {OK}
    programs = [args[0] for args, _ in calls]
    assert programs == [
        doctor.SSH,
        SSH_KEYGEN,
        SSH_KEYGEN,
        str(setup.ssh_add),
        "/usr/bin/env",
    ]
    for args, kwargs in calls:
        assert isinstance(args, list) and os.path.isabs(args[0])
        assert "-Y" not in args
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["start_new_session"] is True
        assert 0 < kwargs["timeout"] <= 120
        assert "shell" not in kwargs and "env" not in kwargs
        assert "input" not in kwargs
    # The Resume Matcher CLI gets only the list call, with its JSON as an argument.
    assert calls[-1][0][-2:] == ["list_resumes", '{"include_tailored": true}']


def test_run_program_refuses_a_relative_path() -> None:
    with pytest.raises(ProgramFailed, match="absolute"):
        run_program(["ssh-keygen", "-l"], 1)


def test_run_program_turns_a_timeout_into_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def slow(args: list[str], **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(doctor.subprocess, "run", slow)
    with pytest.raises(ProgramFailed, match="no answer in 2 s"):
        run_program([SSH_KEYGEN, "-l"], 2)


def test_doctor_never_opens_the_key_file(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    real_open = builtins.open
    real_os_open = os.open

    def spy_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        opened.append(str(file))
        return real_open(file, *args, **kwargs)

    def spy_os_open(path: Any, *args: Any, **kwargs: Any) -> int:
        opened.append(str(path))
        return real_os_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy_open)
    monkeypatch.setattr(io, "open", spy_open)
    monkeypatch.setattr(os, "open", spy_os_open)
    checks = setup.doctor()
    assert checks["key file"].status == OK
    assert opened, "the spy saw no file open"
    assert not [p for p in opened if Path(p).name == setup.key.name]


def test_the_agent_check_gets_the_environment_unchanged(setup: Setup) -> None:
    setup.doctor()
    [agent] = [args for args, _ in setup.calls if args[0] == str(setup.ssh_add)]
    assert agent == [str(setup.ssh_add), "-l"]


# --- The approval key ---------------------------------------------------------------


def test_bad_approval_settings_fail(setup: Setup) -> None:
    setup.toml(allowed_signers="../outside")
    checks = setup.doctor()
    assert checks["approval settings"].status == FAIL
    assert checks["allowed_signers"].status == FAIL


def test_no_signer_entry_fails(setup: Setup) -> None:
    setup.signers(f"someone ssh-ed25519 {BLOB}\n")
    checks = setup.doctor()
    assert checks["allowed_signers"].status == FAIL
    assert checks["key fingerprint"].status == FAIL


def test_two_keys_for_the_signer_warn(setup: Setup) -> None:
    setup.signers(
        f"owner ssh-ed25519 {BLOB}\n# a comment\nowner ssh-ed25519 {OTHER_BLOB}\n"
    )
    checks = setup.doctor()
    assert checks["allowed_signers"].status == WARN
    assert checks["key fingerprint"].status == OK


def test_a_line_for_another_namespace_warns(setup: Setup) -> None:
    setup.signers(
        f'owner namespaces="darzi-approval" ssh-ed25519 {BLOB}\n'
        f'owner namespaces="git,file" ssh-ed25519 {OTHER_BLOB}\n'
    )
    assert setup.doctor()["allowed_signers"].status == WARN


def test_parse_allowed_signers() -> None:
    [one, two] = parse_allowed_signers(
        f'a,b cert-authority,namespaces="x,y" ssh-ed25519 {BLOB} c\n'
        f"\n  # skip\n*  ssh-rsa not-base64!\n"
    )
    assert one.principals == ("a", "b") and one.namespaces == ("x", "y")
    assert one.fingerprint == FP and one.names("b") and not one.names("c")
    assert one.permits("y") and not one.permits("z")
    assert two.fingerprint is None and two.names("owner") and two.permits("z")


def test_a_missing_key_file_fails(setup: Setup) -> None:
    setup.key.unlink()
    checks = setup.doctor()
    assert checks["key file"].status == FAIL
    for name in ("key fingerprint", "key passphrase", "ssh-agent", "signer history"):
        assert checks[name].detail.startswith("not checked")
    assert not [a for a, _ in setup.calls if a[0] in (SSH_KEYGEN, str(setup.ssh_add))]


def test_a_key_that_others_can_read_fails(setup: Setup) -> None:
    setup.key.chmod(0o640)
    assert "chmod 600" in setup.doctor()["key file"].detail


def test_a_key_inside_the_data_root_fails(setup: Setup) -> None:
    inside = setup.root / "approval_key"
    shutil.copy(setup.key, inside)
    inside.chmod(0o600)
    setup.toml(key=str(inside))
    assert setup.doctor()["key file"].status == FAIL


def test_a_key_that_is_a_link_warns(setup: Setup, tmp_path: Path) -> None:
    link = tmp_path / "keys" / "link_key"
    link.symlink_to(setup.key)
    setup.toml(key=str(link))
    assert setup.doctor()["key file"].status == WARN


def test_a_key_that_is_not_in_allowed_signers_fails(setup: Setup) -> None:
    setup.answers["fingerprint"] = (0, f"256 {OTHER_FP} test (ED25519)\n", "")
    assert setup.doctor()["key fingerprint"].status == FAIL


def test_a_key_with_no_passphrase_fails(setup: Setup) -> None:
    setup.answers["passphrase"] = (0, "ssh-ed25519 AAAA public\n", "")
    check = setup.doctor()["key passphrase"]
    assert check.status == FAIL and "AAAA" not in check.detail


def test_an_unclear_passphrase_answer_warns(setup: Setup) -> None:
    setup.answers["passphrase"] = (255, "", "Load key: invalid format\n")
    assert setup.doctor()["key passphrase"].status == WARN


def test_a_key_loaded_in_the_agent_fails(setup: Setup) -> None:
    setup.answers["agent"] = (0, f"256 {OTHER_FP} a\n256 {FP} b (ED25519)\n", "")
    assert setup.doctor()["ssh-agent"].status == FAIL


def test_an_agent_without_the_key_is_ok(setup: Setup) -> None:
    setup.answers["agent"] = (0, f"256 {OTHER_FP} a (ED25519)\n", "")
    assert setup.doctor()["ssh-agent"].detail == "the approval key is not loaded"


def test_no_agent_is_ok(setup: Setup) -> None:
    setup.answers["agent"] = (2, "", "Could not open a connection to your agent.\n")
    assert setup.doctor()["ssh-agent"] == Check("ssh-agent", OK, "no agent runs")


def test_no_ssh_add_is_ok(setup: Setup) -> None:
    setup.ssh_add.unlink()
    check = setup.doctor()["ssh-agent"]
    assert check.status == OK and "no agent check" in check.detail
    assert not [a for a, _ in setup.calls if a[0] == str(setup.ssh_add)]


def test_a_run_signed_by_another_key_warns(setup: Setup) -> None:
    runs = setup.root / "applications"
    for name, fp in (("2026-09-14-globex-ux-designer", OTHER_FP), ("x", FP)):
        (runs / name).mkdir(exist_ok=True)
        manifest = {"signed": True, "signer_fingerprint": fp}
        (runs / name / "manifest.json").write_text(json.dumps(manifest), "utf-8")
    link = runs / "2026-10-02-initech-design-technologist" / "manifest.json"
    link.symlink_to(runs / "2026-09-14-globex-ux-designer" / "manifest.json")
    check = setup.doctor()["signer history"]
    assert check.status == WARN
    assert check.detail.startswith(
        "1 signed run(s) name a key that allowed_signers does not list"
    )


def test_ssh_keygen_absent_fails(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "SSH_KEYGEN", "/nonexistent/ssh-keygen")
    assert setup.doctor()["ssh-keygen"].status == FAIL


# --- The real ssh-keygen with a throw-away key --------------------------------------


def _real_key(folder: Path, passphrase: str) -> tuple[Path, str]:
    folder.mkdir()
    key = folder / "approval_key"
    subprocess.run(
        [SSH_KEYGEN, "-q", "-t", "ed25519", "-N", passphrase, "-f", str(key)],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    public = key.with_name("approval_key.pub").read_text(encoding="utf-8").split()
    key.with_name("approval_key.pub").unlink()  # doctor needs no .pub file
    return key, f'owner namespaces="darzi-approval" {public[0]} {public[1]}\n'


@pytest.mark.parametrize(("passphrase", "status"), [("test pass 1", OK), ("", FAIL)])
def test_the_real_ssh_keygen(
    setup: Setup, tmp_path: Path, passphrase: str, status: str
) -> None:
    key, line = _real_key(tmp_path / "real", passphrase)
    setup.signers(line)
    setup.toml(key=str(key))

    def real_keygen(args: Sequence[str], timeout: float) -> tuple[int, str, str]:
        if args[0] == SSH_KEYGEN:
            return run_program(args, timeout)
        return setup.run(args, timeout)

    checks = {c.name: c for c in run_doctor(setup.root, True, setup.tools(real_keygen))}
    assert checks["allowed_signers"].status == OK
    assert checks["key fingerprint"].status == OK
    assert checks["key passphrase"].status == status


# --- The renderer -------------------------------------------------------------------


def test_bad_renderer_settings_fail_and_skip_the_renderer_checks(
    setup: Setup,
) -> None:
    setup.toml(frontend_url="http://resume-matcher.invalid:3000")
    checks = setup.doctor()
    assert checks["renderer settings"].status == FAIL
    for name in ("renderer commit", "renderer records", "renderer backend"):
        assert checks[name].detail.startswith("not checked")
    assert [r.url.host for r in setup.requests] == ["api.github.com"]


def test_a_clone_at_another_commit_fails(setup: Setup) -> None:
    (setup.clone / ".git" / "HEAD").write_text(NEWER + "\n", encoding="utf-8")
    assert setup.doctor()["renderer commit"].status == FAIL


def test_no_pinned_commit_warns(setup: Setup) -> None:
    setup.toml(commit="")
    checks = setup.doctor()
    assert checks["renderer commit"].status == WARN
    assert checks["release tags"].detail == "not checked: facts.toml pins no commit"
    assert setup.requests and "api.github.com" not in [
        r.url.host for r in setup.requests
    ]


def test_a_record_that_darzi_did_not_make_fails(setup: Setup) -> None:
    record = {"resume_id": "r1", "title": "Mine", "is_master": True}
    setup.answers["records"] = (0, json.dumps({"resumes": [record]}), "")
    assert setup.doctor()["renderer records"].status == FAIL


def test_the_scratch_record_is_ok(setup: Setup) -> None:
    record = {"resume_id": "r1", "title": "darzi scratch", "is_master": True}
    setup.answers["records"] = (0, json.dumps({"resumes": [record]}), "")
    assert "only the darzi scratch" in setup.doctor()["renderer records"].detail


def test_no_data_folder_starts_no_cli(setup: Setup) -> None:
    setup.database.unlink()
    (setup.root / ".rm-data").rmdir()
    assert setup.doctor()["renderer records"].status == OK
    assert not [a for a, _ in setup.calls if a[0] == "/usr/bin/env"]
    assert not (setup.root / ".rm-data").exists()


def test_a_data_folder_with_no_database_starts_no_cli(setup: Setup) -> None:
    setup.database.unlink()
    check = setup.doctor()["renderer records"]
    assert check.status == OK
    assert f"holds no {doctor.RM_DATABASE} yet; the first render makes it" in (
        check.detail
    )
    assert not [a for a, _ in setup.calls if a[0] == "/usr/bin/env"]
    assert list((setup.root / ".rm-data").iterdir()) == []


def test_deeply_nested_json_of_the_list_call_is_one_fail(setup: Setup) -> None:
    setup.answers["records"] = (0, "[" * 200_000, "")
    checks = setup.doctor()
    assert checks["renderer records"].status == FAIL
    assert "nested too deeply" in checks["renderer records"].detail
    assert checks["LibreOffice"].status == OK
    assert checks["form settings"].status == OK


def test_a_deeply_nested_manifest_is_skipped(setup: Setup) -> None:
    run = setup.root / "applications" / "2026-01-02-acme-test"
    run.mkdir(parents=True, exist_ok=True)
    (run / "manifest.json").write_text("[" * 200_000, encoding="utf-8")
    checks = setup.doctor()
    assert checks["signer history"].status == OK
    assert set(statuses(checks).values()) == {OK}


def test_an_unexpected_exception_is_one_fail_line(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken() -> Path | None:
        raise RuntimeError("synthetic failure")

    tools = setup.tools()
    tools = Tools(tools.run, tools.transport, tools.resolver, broken)
    assert cli._doctor(setup.root, False, False, tools) == 1  # pyright: ignore[reportPrivateUsage]
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == len(NAMES) + 1
    [office] = [line for line in lines if " LibreOffice: " in line]
    assert office.startswith("FAIL LibreOffice: the check stopped with RuntimeError.")
    assert any(line.startswith("ok   form settings:") for line in lines)
    assert lines[-1] == "facts doctor: 20 checks, 0 WARN, 1 FAIL."


def test_the_list_runner_refuses_each_other_tool(setup: Setup) -> None:
    runner = doctor._list_runner(setup.tools())  # pyright: ignore[reportPrivateUsage]
    for tool in ("create_master_resume", "update_resume", "export_resume_pdf"):
        with pytest.raises(RenderError, match="only list_resumes"):
            runner(["/usr/bin/env", "resume-matcher", tool, "-"], "{}")
    assert setup.calls == []


def test_a_host_that_is_not_loopback_gets_no_request(setup: Setup) -> None:
    setup.addresses = ["127.0.0.1", "192.0.2.10"]
    checks = setup.doctor(offline=True)
    assert checks["renderer backend"].status == FAIL
    assert "not a loopback address" in checks["renderer frontend"].detail
    assert setup.requests == []


def test_an_unhealthy_renderer_fails(setup: Setup) -> None:
    setup.health = httpx.Response(503, text="starting")
    checks = setup.doctor(offline=True)
    assert checks["renderer backend"].status == FAIL
    assert checks["renderer frontend"].status == FAIL


def test_a_renderer_that_does_not_answer_fails(setup: Setup) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    tools = Tools(
        run=setup.run,
        transport=httpx.MockTransport(refuse),
        resolver=setup.resolve,
        find_soffice=lambda: setup.soffice,
    )
    checks = {c.name: c for c in run_doctor(setup.root, True, tools)}
    assert "Start Resume Matcher" in checks["renderer backend"].detail


def test_the_health_requests(setup: Setup) -> None:
    setup.doctor(offline=True)
    assert [str(r.url) for r in setup.requests] == [
        "http://127.0.0.1:8000/api/v1/health",
        "http://localhost:3000/api/v1/health",
    ]
    for request in setup.requests:
        assert request.method == "GET" and request.content == b""
        assert "cookie" not in request.headers


# --- The release lookup --------------------------------------------------------------


def test_the_one_release_request(setup: Setup) -> None:
    check = setup.doctor()["release tags"]
    assert check == Check(
        "release tags", OK, "the pin 950b700 is the newest release v1.1.0"
    )
    [request] = [r for r in setup.requests if r.url.host == "api.github.com"]
    assert str(request.url) == RELEASE_URL
    assert RELEASE_URL.startswith("https://api.github.com/repos/")
    assert request.method == "GET" and request.content == b""
    assert request.headers["User-Agent"] == f"darzi/{__version__}"
    for name in ("authorization", "cookie"):
        assert name not in request.headers


def test_a_newer_release_warns(setup: Setup) -> None:
    setup.tags.append({"name": "v1.2.0", "commit": {"sha": NEWER}})
    check = setup.doctor()["release tags"]
    assert check.status == WARN and "v1.2.0 (1234567)" in check.detail


def test_offline_sends_no_request(setup: Setup) -> None:
    setup.doctor(offline=True)
    assert "api.github.com" not in [r.url.host for r in setup.requests]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ConnectError("no network"),
        httpx.Response(403, json={"message": "rate limit"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, content=b"[" * 200_000),
        httpx.Response(200, content=b"[" + b" " * (2 * 1024 * 1024) + b"]"),
        httpx.Response(301, headers={"Location": "https://example.com/"}),
    ],
)
def test_a_failed_release_lookup_only_warns(
    setup: Setup, answer: httpx.Response | Exception
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            setup.requests.append(request)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return setup.handle(request)

    tools = Tools(
        run=setup.run,
        transport=httpx.MockTransport(handle),
        resolver=setup.resolve,
        find_soffice=lambda: setup.soffice,
    )
    checks = run_doctor(setup.root, False, tools)
    by_name = {c.name: c for c in checks}
    assert by_name["release tags"].status == WARN
    assert by_name["release tags"].detail.startswith("not checked")
    assert [c.status for c in checks].count(OK) == len(NAMES) - 1
    assert len([r for r in setup.requests if r.url.host == "api.github.com"]) == 1


def test_the_clients_ignore_proxy_settings_and_redirects() -> None:
    client = doctor._client(Tools(), doctor.RELEASE_TIMEOUT)  # pyright: ignore[reportPrivateUsage]
    with client:
        assert client.trust_env is False
        assert client.follow_redirects is False
        assert client.timeout.read == 5.0
        assert not client.cookies


def test_newest_tag() -> None:
    names = ["v1.9.0", "v1.10.0", "2.0.0-rc1", "latest", "v1.10.0b", "0.9.9"]
    assert newest_tag(names) == "v1.10.0"
    assert newest_tag(["latest", "nightly"]) is None
    assert newest_tag([]) is None


# --- LibreOffice and the form -------------------------------------------------------


def test_libreoffice_not_found_fails_with_the_install_hint(setup: Setup) -> None:
    setup.soffice = None
    assert setup.doctor()["LibreOffice"] == Check(
        "LibreOffice", FAIL, pages.INSTALL_HINT
    )


def test_no_form_table_fails(setup: Setup) -> None:
    setup.toml(form="")
    assert setup.doctor()["form settings"].status == FAIL


def test_an_empty_blocked_hosts_list_warns(setup: Setup) -> None:
    setup.toml(form="[form]\nblocked_hosts = []\n")
    assert setup.doctor()["form settings"].status == WARN


def test_the_synthetic_data_root_runs_offline(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # tests/data has a key path that does not exist and .invalid renderer URLs.
    tools = Tools(run=lambda a, t: (0, "", ""), find_soffice=lambda: None)
    assert cli._doctor(DATA, True, False, tools) == 1  # pyright: ignore[reportPrivateUsage]
    out = capsys.readouterr().out
    assert "FAIL key file: no key at /nonexistent/darzi-test/approval_key" in out
    assert "FAIL renderer settings:" in out


# --- The passkey path (design 5.7) ---------------------------------------------------

PASSKEY_NAMES = [
    *NAMES[: NAMES.index("signer history") + 1],
    "passkey settings",
    "passkey port",
    "Tailscale Serve",
    *NAMES[NAMES.index("signer history") + 1 :],
]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
    return port


class PasskeySetup:
    """The synthetic data root of `Setup` with `[approval.passkey]` and its key."""

    def __init__(self, base: Setup, pk: SoftPasskey) -> None:
        self.base = base
        self.pk = pk
        self.port = _free_port()
        self.line = allowed_signers_line("owner", "darzi-approval", pk.point(), RP_ID)
        self.fp = fingerprint(pk.blob())
        self.table()
        self.signers(f'owner namespaces="darzi-approval" ssh-ed25519 {BLOB} test\n')
        base.answers["tailscale"] = (
            0,
            self.status(f"http://127.0.0.1:{self.port}"),
            "",
        )

    def table(self, text: str | None = None) -> None:
        if text is None:
            text = (
                f'rp_id = "{RP_ID}"\nport = {self.port}\n'
                f'credential_id = "{b64url(self.pk.credential_id)}"\n'
            )
        self.base.toml()
        with (self.base.root / "facts.toml").open("a", encoding="utf-8") as f:
            f.write(f"\n[approval.passkey]\n{text}")

    def signers(self, text: str, passkey: bool = True) -> None:
        self.base.signers(text + (self.line + "\n" if passkey else ""))

    def status(self, proxy: str, host: str = RP_ID) -> str:
        web = {f"{host}:443": {"Handlers": {"/": {"Proxy": proxy}}}}
        return json.dumps({"TCP": {"443": {"HTTPS": True}}, "Web": web})

    def doctor(self) -> dict[str, Check]:
        checks = run_doctor(self.base.root, True, self.base.tools())
        assert [c.name for c in checks] == PASSKEY_NAMES
        return {c.name: c for c in checks}


@pytest.fixture(scope="module")
def pk() -> SoftPasskey:
    return SoftPasskey()


# The real `connect` of a socket, before the autouse `no_network` fixture
# replaces it. Only `loopback_connect` uses it.
_REAL_CONNECT = socket.socket.connect
LOOPBACK_HOSTS = ("127.0.0.1", "::1")


@pytest.fixture
def loopback_connect(
    monkeypatch: pytest.MonkeyPatch, no_network: list[str]
) -> list[tuple[str, int]]:
    """Let a socket connect to 127.0.0.1 and ::1 only; return the list of them.

    The port check of doctor connects to these two addresses (see
    `doctor.port_is_free`). Each other address still fails the test, as with
    the `no_network` fixture.
    """
    seen: list[tuple[str, int]] = []

    def connect(sock: socket.socket, address: Any) -> None:
        host, port = address[0], address[1]
        if host not in LOOPBACK_HOSTS:
            no_network.append("connect")
            raise AssertionError(f"network call: connect to {host}")
        seen.append((host, port))
        _REAL_CONNECT(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    return seen


@pytest.fixture
def ps(
    setup: Setup, pk: SoftPasskey, loopback_connect: list[tuple[str, int]]
) -> PasskeySetup:
    return PasskeySetup(setup, pk)


def test_no_passkey_table_adds_no_passkey_check(setup: Setup) -> None:
    names = [c.name for c in run_doctor(setup.root, True, setup.tools())]
    assert not {"passkey settings", "passkey port", "Tailscale Serve"} & set(names)
    assert not [a for a, _ in setup.calls if a[0] == str(TAILSCALE)]


def test_each_check_is_ok_with_a_good_passkey_set_up(ps: PasskeySetup) -> None:
    checks = ps.doctor()
    assert {c.status for n, c in checks.items() if n != "release tags"} == {OK}, checks
    signers = checks["allowed_signers"].detail
    assert signers.startswith("2 keys for 'owner' in the namespace 'darzi-approval'")
    assert f"ssh-ed25519 {FP}" in signers
    assert f"{KEY_TYPE} {ps.fp} (the passkey)" in signers
    assert ps.fp in checks["passkey settings"].detail
    assert checks["passkey port"].detail == f"127.0.0.1:{ps.port} is free"
    assert checks["Tailscale Serve"].detail == (
        f"https://{RP_ID} forwards to http://127.0.0.1:{ps.port}"
    )


def test_the_tailscale_call_reads_only(ps: PasskeySetup) -> None:
    ps.doctor()
    [(args, timeout)] = [c for c in ps.base.calls if c[0][0] == str(TAILSCALE)]
    assert args == [str(TAILSCALE), "serve", "status", "--json"]
    assert 0 < timeout <= doctor.PROGRAM_TIMEOUT


def test_the_tailscale_call_cannot_prompt(
    ps: PasskeySetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def spy(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs))
        argv = list(args)
        return subprocess.CompletedProcess(argv, *ps.base.run(argv, kwargs["timeout"]))

    monkeypatch.setattr(doctor.subprocess, "run", spy)
    tools = ps.base.tools(run=run_program)
    checks = {c.name: c for c in run_doctor(ps.base.root, True, tools)}
    assert checks["Tailscale Serve"].status == OK
    [(args, kwargs)] = [c for c in calls if c[0][0] == str(TAILSCALE)]
    assert os.path.isabs(args[0]) and "-Y" not in args
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["start_new_session"] is True
    assert "shell" not in kwargs and "env" not in kwargs


def test_find_tailscale_uses_only_the_fixed_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = tmp_path / "tailscale"
    monkeypatch.setattr(doctor, "TAILSCALE_PATHS", (tmp_path / "none", program))
    assert doctor.find_tailscale() is None
    program.write_text("", encoding="utf-8")
    assert doctor.find_tailscale() == program
    assert all(p.is_absolute() for p in doctor.TAILSCALE_PATHS)


# The two-key rule of allowed_signers (design 5.7) -----------------------------------


def test_two_key_file_keys_and_a_passkey_warn(ps: PasskeySetup) -> None:
    ps.signers(f"owner ssh-ed25519 {BLOB}\nowner ssh-ed25519 {OTHER_BLOB}\n")
    check = ps.doctor()["allowed_signers"]
    assert check.status == WARN and "Keep only one key file key" in check.detail


def test_two_passkey_keys_warn_and_the_passkey_settings_fail(
    ps: PasskeySetup,
) -> None:
    second = allowed_signers_line(
        "owner", "darzi-approval", SoftPasskey().point(), RP_ID
    )
    ps.signers(f"owner ssh-ed25519 {BLOB}\n{second}\n")
    checks = ps.doctor()
    assert checks["allowed_signers"].status == WARN
    assert "Keep only one passkey key" in checks["allowed_signers"].detail
    assert checks["passkey settings"].status == FAIL
    assert "more than one passkey key" in checks["passkey settings"].detail


def test_a_passkey_key_for_another_rp_id_is_not_the_passkey(
    ps: PasskeySetup,
) -> None:
    other = SoftPasskey(rp_id="other.example.com")
    line = allowed_signers_line(
        "owner", "darzi-approval", other.point(), "other.example.com"
    )
    ps.signers(f"owner ssh-ed25519 {BLOB}\n{line}\n", passkey=False)
    checks = ps.doctor()
    assert checks["allowed_signers"].status == WARN
    assert "Keep only one key file key" in checks["allowed_signers"].detail
    assert checks["passkey settings"].status == FAIL
    assert "no passkey key" in checks["passkey settings"].detail


def test_a_passkey_key_without_the_passkey_table_is_a_second_key(
    setup: Setup, pk: SoftPasskey
) -> None:
    line = allowed_signers_line("owner", "darzi-approval", pk.point(), RP_ID)
    setup.signers(f"owner ssh-ed25519 {BLOB}\n{line}\n")
    check = setup.doctor()["allowed_signers"]
    assert check.status == WARN and "Keep only one key file key" in check.detail


def test_parse_allowed_signers_gives_the_type_and_application(
    pk: SoftPasskey,
) -> None:
    line = allowed_signers_line("owner", "darzi-approval", pk.point(), RP_ID)
    [one, two] = parse_allowed_signers(f"owner ssh-ed25519 {BLOB}\n{line}\n")
    assert (one.key_type, one.application) == ("ssh-ed25519", None)
    assert (two.key_type, two.application) == (KEY_TYPE, RP_ID)
    assert two.fingerprint == fingerprint(pk.blob())


# The passkey settings ----------------------------------------------------------------


def test_no_passkey_line_fails(ps: PasskeySetup) -> None:
    ps.signers(f"owner ssh-ed25519 {BLOB}\n", passkey=False)
    checks = ps.doctor()
    assert checks["passkey settings"].status == FAIL
    assert "no passkey key" in checks["passkey settings"].detail
    assert checks["allowed_signers"].status == OK


def test_no_credential_id_fails(ps: PasskeySetup) -> None:
    ps.table(f'rp_id = "{RP_ID}"\nport = {ps.port}\n')
    check = ps.doctor()["passkey settings"]
    assert check.status == FAIL and "facts passkey enroll" in check.detail


def test_a_bad_passkey_setting_stops_doctor_as_a_bad_facts_toml(
    ps: PasskeySetup, capsys: pytest.CaptureFixture[str]
) -> None:
    ps.table(f'rp_id = "https://{RP_ID}"\nport = {ps.port}\n')
    assert cli._doctor(ps.base.root, True, False, ps.base.tools()) == 2  # pyright: ignore[reportPrivateUsage]
    assert "rp_id" in capsys.readouterr().err


# The port ----------------------------------------------------------------------------


def test_a_port_that_another_program_uses_warns(ps: PasskeySetup) -> None:
    with socket.socket() as other:
        other.bind(("127.0.0.1", ps.port))
        other.listen(1)
        check = ps.doctor()["passkey port"]
    assert check.status == WARN and "another program" in check.detail


def test_a_port_that_the_darzi_approval_server_uses_is_ok(ps: PasskeySetup) -> None:
    root = ps.base.root
    lock = take_lock(root)
    assert lock is not None
    control, control_path = make_control()
    try:
        with socket.socket() as web:
            web.bind(("127.0.0.1", ps.port))
            web.listen(1)
            lock.write_info(LockInfo(os.getpid(), ps.port, control_path))
            check = ps.doctor()["passkey port"]
            assert check.status == OK
            assert f"darzi approval server (process {os.getpid()})" in check.detail
            # The server of the lock file runs on another port: not darzi's port.
            lock.write_info(LockInfo(os.getpid(), ps.port + 1, control_path))
            assert ps.doctor()["passkey port"].status == WARN
    finally:
        control.close()
        remove_control(control_path)
        lock.release()
        lock_path(root).unlink(missing_ok=True)


def test_port_is_free_binds_loopback_and_connects_only_to_loopback(
    monkeypatch: pytest.MonkeyPatch, loopback_connect: list[tuple[str, int]]
) -> None:
    seen: list[tuple[str, Any]] = []
    real = socket.socket

    class Spy(real):
        def bind(self, address: Any) -> None:
            seen.append(("bind", address))
            super().bind(address)

        def connect(self, address: Any) -> None:
            seen.append(("connect", address[:2]))
            super().connect(address)

        def send(self, *args: Any, **kwargs: Any) -> int:
            raise AssertionError("doctor must send no data")

        def sendall(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("doctor must send no data")

    port = _free_port()
    monkeypatch.setattr(doctor.socket, "socket", Spy)
    assert doctor.port_is_free(port)
    expected: list[tuple[str, Any]] = [
        ("bind", ("127.0.0.1", port)),
        ("connect", ("127.0.0.1", port)),
    ]
    if socket.has_ipv6:
        expected.append(("connect", ("::1", port)))
    assert seen == expected
    assert loopback_connect == [a for k, a in expected if k == "connect"]


def _ipv6_loopback() -> bool:
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
            sock.bind(("::1", 0))
    except OSError:
        return False
    return True


IPV6 = pytest.mark.skipif(not _ipv6_loopback(), reason="no IPv6 loopback")


def _free_port_on_both() -> int:
    """Return a port that is free on 127.0.0.1 and, with IPv6, on ::1."""
    for _ in range(50):
        port = _free_port()
        if not _ipv6_loopback():
            return port
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
                sock.bind(("::1", port))
        except OSError:
            continue
        return port
    raise AssertionError("no free port")


@pytest.mark.parametrize(
    ("family", "host"),
    [
        (socket.AF_INET, "127.0.0.1"),
        (socket.AF_INET, "0.0.0.0"),
        pytest.param(socket.AF_INET6, "::1", marks=IPV6),
        pytest.param(socket.AF_INET6, "::", marks=IPV6),
    ],
)
@pytest.mark.usefixtures("loopback_connect")
def test_port_is_free_sees_a_listener_on_each_loopback_address(
    family: socket.AddressFamily, host: str
) -> None:
    port = _free_port_on_both()
    assert doctor.port_is_free(port)
    with socket.socket(family, socket.SOCK_STREAM) as other:
        other.bind((host, port))
        other.listen(1)
        assert not doctor.port_is_free(port)
    assert doctor.port_is_free(port)


@pytest.mark.parametrize("host", ["0.0.0.0", pytest.param("::1", marks=IPV6)])
def test_a_listener_on_another_loopback_address_warns(
    ps: PasskeySetup, host: str
) -> None:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as other:
        other.bind((host, ps.port))
        other.listen(1)
        check = ps.doctor()["passkey port"]
    assert check.status == WARN and "another program" in check.detail


def _time_wait_at(port: int, *, reuse: bool) -> None:
    """Leave 127.0.0.1:`port` in TIME_WAIT, from a listener with `reuse` or not.

    `reuse` sets SO_REUSEADDR. The accepted socket gets the option of the
    listener, and it closes first, so it keeps `port` in TIME_WAIT.
    """
    with socket.socket() as server:
        if reuse:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", port))
        server.listen(1)
        client = socket.socket()
        client.connect(("127.0.0.1", port))
        accepted, _ = server.accept()
        accepted.close()
        assert client.recv(1) == b""
        client.close()
    # A plain bind (no SO_REUSEADDR) now fails: the port is in TIME_WAIT.
    with socket.socket() as plain, pytest.raises(OSError):
        plain.bind(("127.0.0.1", port))


def _server_can_bind(port: int) -> bool:
    """Return True when the base class of the approval server binds `port` now."""
    try:
        server = http.server.HTTPServer(
            ("127.0.0.1", port), http.server.BaseHTTPRequestHandler
        )
    except OSError:
        return False
    server.server_close()
    return True


class _SilentSocket:
    """A socket whose bind passes and whose connect gets no answer in time."""

    def __init__(self, *_args: Any) -> None:
        self.timeout: float | None = None

    def __enter__(self) -> _SilentSocket:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def setsockopt(self, *_args: Any) -> None:
        return None

    def bind(self, _address: Any) -> None:
        return None

    def settimeout(self, value: float) -> None:
        self.timeout = value

    def connect(self, _address: Any) -> None:
        assert self.timeout == doctor.PORT_PROBE_TIMEOUT
        raise TimeoutError


def test_a_probe_with_no_answer_in_time_counts_as_a_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A busy program with a full queue does not answer: the port is in use.
    monkeypatch.setattr(doctor.socket, "socket", _SilentSocket)
    assert doctor._listener_at(socket.AF_INET, "127.0.0.1", 8765)  # pyright: ignore[reportPrivateUsage]
    assert not doctor.port_is_free(8765)


@pytest.mark.usefixtures("loopback_connect")
def test_a_port_in_time_wait_is_free() -> None:
    # The approval server (http.server.HTTPServer) sets SO_REUSEADDR, so its
    # own TIME_WAIT connections have the option, on macOS and on Linux.
    assert http.server.HTTPServer.allow_reuse_address
    port = _free_port_on_both()
    _time_wait_at(port, reuse=True)
    assert doctor.port_is_free(port)
    assert _server_can_bind(port)


@pytest.mark.usefixtures("loopback_connect")
def test_time_wait_without_reuse_gives_the_result_of_the_server_bind() -> None:
    # On macOS the server can bind; on Linux it cannot (Linux needs
    # SO_REUSEADDR on both sockets). port_is_free must agree on each system.
    port = _free_port_on_both()
    _time_wait_at(port, reuse=False)
    assert doctor.port_is_free(port) == _server_can_bind(port)


# Tailscale Serve ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "proxy", ["http://127.0.0.1:{port}", "127.0.0.1:{port}/", "{port}"]
)
def test_serve_to_the_port_is_ok(ps: PasskeySetup, proxy: str) -> None:
    ps.base.answers["tailscale"] = (0, ps.status(proxy.format(port=ps.port)), "")
    assert ps.doctor()["Tailscale Serve"].status == OK


def test_a_foreground_serve_to_the_port_is_ok(ps: PasskeySetup) -> None:
    inner = json.loads(ps.status(f"http://127.0.0.1:{ps.port}"))
    ps.base.answers["tailscale"] = (0, json.dumps({"Foreground": {"s1": inner}}), "")
    assert ps.doctor()["Tailscale Serve"].status == OK


def _web(handler: dict[str, str]) -> dict[str, Any]:
    return {"Web": {f"{RP_ID}:443": {"Handlers": {"/": handler}}}}


def test_a_foreground_text_before_a_background_proxy_fails(ps: PasskeySetup) -> None:
    # Tailscale reads the foreground configs before the background one, so it
    # serves the foreground Text, not the background Proxy.
    config = _web({"Proxy": f"http://127.0.0.1:{ps.port}"})
    config["Foreground"] = {"s1": _web({"Text": "hello"})}
    ps.base.answers["tailscale"] = (0, json.dumps(config), "")
    assert ps.doctor()["Tailscale Serve"].status == FAIL
    assert doctor.serve_forward(config, RP_ID)[0] == "other"


def test_a_foreground_proxy_before_a_background_text_is_ok(ps: PasskeySetup) -> None:
    proxy = f"http://127.0.0.1:{ps.port}"
    config = _web({"Text": "hello"})
    config["Foreground"] = {"s1": _web({"Proxy": proxy})}
    ps.base.answers["tailscale"] = (0, json.dumps(config), "")
    assert ps.doctor()["Tailscale Serve"].status == OK
    assert doctor.serve_forward(config, RP_ID) == ("proxy", proxy)


@pytest.mark.parametrize(
    "proxy",
    [
        "http://127.0.0.1:{other}",
        "https+insecure://127.0.0.1:{port}",
        "http://192.0.2.10:{port}",
        "http://127.0.0.1:{port}/approve",
        "http://127.0.0.1",
        "{other}",
        "http://[::1]:{port}",
    ],
)
def test_serve_to_another_place_fails(ps: PasskeySetup, proxy: str) -> None:
    text = proxy.format(port=ps.port, other=ps.port + 1)
    ps.base.answers["tailscale"] = (0, ps.status(text), "")
    check = ps.doctor()["Tailscale Serve"]
    assert check.status == FAIL and "tailscale serve --bg" in check.detail


@pytest.mark.parametrize("proxy", ["http://localhost:{port}", "localhost:{port}/"])
def test_serve_to_localhost_fails_and_names_127_0_0_1(
    ps: PasskeySetup, proxy: str
) -> None:
    ps.base.answers["tailscale"] = (0, ps.status(proxy.format(port=ps.port)), "")
    check = ps.doctor()["Tailscale Serve"]
    assert check.status == FAIL
    assert "::1" in check.detail and f"Use 127.0.0.1:{ps.port}" in check.detail


@pytest.mark.parametrize(
    "handler",
    [
        {"Path": "/srv/www"},
        {"Text": "hello"},
        {"Text": "", "Path": "/x"},
        {"Redirect": "https://example.com"},
    ],
)
def test_a_root_handler_that_is_not_a_proxy_fails(
    ps: PasskeySetup, handler: dict[str, str]
) -> None:
    web = {f"{RP_ID}:443": {"Handlers": {"/": handler}}}
    ps.base.answers["tailscale"] = (0, json.dumps({"Web": web}), "")
    assert ps.doctor()["Tailscale Serve"].status == FAIL


@pytest.mark.parametrize("key", ["Text", "Redirect", "Path"])
def test_text_redirect_or_path_before_a_good_proxy_fails(
    ps: PasskeySetup, key: str
) -> None:
    # Tailscale serves Text, then Redirect, then Path, then Proxy: the first
    # non-empty one wins, so the proxy is never used.
    root = {"Proxy": f"http://127.0.0.1:{ps.port}", key: "/x"}
    web = {f"{RP_ID}:443": {"Handlers": {"/": root}}}
    ps.base.answers["tailscale"] = (0, json.dumps({"Web": web}), "")
    check = ps.doctor()["Tailscale Serve"]
    assert check.status == FAIL, check
    assert f"Tailscale serves the {key} of the path /" in check.detail


@pytest.mark.parametrize(
    "extra",
    [
        {"Text": "", "Redirect": "", "Path": ""},
        {"AcceptAppCaps": ["example.com/cap/mon"]},
        {"AcceptAppCaps": []},
    ],
)
def test_empty_fields_or_app_caps_beside_a_good_proxy_are_ok(
    ps: PasskeySetup, extra: dict[str, Any]
) -> None:
    # An empty string means "not set" in Tailscale; AcceptAppCaps only adds
    # headers to the proxy request.
    root = {"Proxy": f"http://127.0.0.1:{ps.port}", **extra}
    web = {f"{RP_ID}:443": {"Handlers": {"/": root}}}
    ps.base.answers["tailscale"] = (0, json.dumps({"Web": web}), "")
    assert ps.doctor()["Tailscale Serve"].status == OK


def test_no_root_handler_fails(ps: PasskeySetup) -> None:
    web = {f"{RP_ID}:443": {"Handlers": {"/other": {"Proxy": "http://127.0.0.1:1"}}}}
    ps.base.answers["tailscale"] = (0, json.dumps({"Web": web}), "")
    assert ps.doctor()["Tailscale Serve"].status == FAIL


@pytest.mark.parametrize(
    "root",
    [
        "http://127.0.0.1:8080",
        ["Proxy"],
        None,
        {"Proxy": 8080},
        {"Proxy": None},
        {"Proxy": ["http://127.0.0.1:8080"]},
        {"Proxy": ""},
        {},
        {"Text": None},
        {"Text": {}},
        {"Path": None},
        {"Path": {}},
        {"Text": "hello", "Path": 1},
        {"Proxy": "http://127.0.0.1:8765", "Text": 5},
        {"Proxy": "http://127.0.0.1:8765", "Redirect": 1},
        {"Proxy": "http://127.0.0.1:8765", "Path": None},
        {"Proxy": "http://127.0.0.1:8765", "Unknown": 1},
        {"Proxy": "http://127.0.0.1:8765", "proxy": "http://127.0.0.1:1"},
        {"Proxy": "http://127.0.0.1:8765", "AcceptAppCaps": "x"},
        {"Proxy": "http://127.0.0.1:8765", "AcceptAppCaps": [1]},
        {"Redirect": None},
        {"Text": "", "Redirect": "", "Path": ""},
        {"AcceptAppCaps": []},
    ],
)
def test_a_root_handler_of_an_unknown_shape_warns(ps: PasskeySetup, root: Any) -> None:
    web = {f"{RP_ID}:443": {"Handlers": {"/": root}}}
    ps.base.answers["tailscale"] = (0, json.dumps({"Web": web}), "")
    check = ps.doctor()["Tailscale Serve"]
    assert check.status == WARN, check
    assert "doctor cannot tell" in check.detail


@pytest.mark.parametrize(
    "proxy",
    [
        "\u00b3",
        "\u0663\u0660",
        "http://127.0.0.1:\u00b3",
        "127.0.0.1:\uff18\uff10",
        "http://127.0.0.1:+80",
        "http://127.0.0.1: 80",
        "http://127.0.0.1:-1",
        "http://127.0.0.1:{port}x",
        "http://[::1",
    ],
)
def test_a_proxy_port_that_is_not_ascii_digits_warns(
    ps: PasskeySetup, proxy: str
) -> None:
    ps.base.answers["tailscale"] = (0, ps.status(proxy.format(port=ps.port)), "")
    check = ps.doctor()["Tailscale Serve"]
    assert check.status == WARN, check
    assert "doctor cannot tell" in check.detail


@pytest.mark.parametrize(
    "proxy",
    [
        "  8765",
        "8765 ",
        "//127.0.0.1:8765",
        "http:127.0.0.1:8765",
        "\ud800",
        "h\x00ttp://127.0.0.1:8765",
        "http://127.0.0.1:8765:8765",
        "http://user@127.0.0.1:8765",
        " http://127.0.0.1:8765",
        "http://127.0.0.1:8765\n",
        "http://127.0.0.1:8765 /",
        "http://127.0.0.1\uff0e:8765",
        "http://127.0.0.1:8765/ ",
        "http://127.0.0.1:8765/\t",
        "127.0.0.1:8765/ ",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:0",
        "http://127.0.0.1:008765",
        "99999",
        "65536",
        "0",
        "008765",
        "9" * 5000,
        "http://127.0.0.1:" + "9" * 5000,
        "http://.:8765",
        "http://-:8765",
        "http://[:]:8765",
        "http://a..b:8765",
        "http://-a.example:8765",
        "http://a-.example:8765",
        "http://" + "a" * 64 + ":8765",
        "http://" + "a." * 127 + "a:8765",
        "-8765",
        "-8765/",
    ],
)
def test_proxy_verdict_warns_on_a_malformed_address(proxy: str) -> None:
    status, detail = doctor.proxy_verdict(proxy, 8765)
    assert status == WARN, detail
    assert "doctor cannot tell" in detail


@pytest.mark.parametrize(
    ("proxy", "status"),
    [
        ("8765", OK),
        ("http://127.0.0.1:8765", OK),
        ("http://127.0.0.1:8765/", OK),
        ("127.0.0.1:8765", OK),
        ("127.0.0.1:8765/", OK),
        ("HTTP://127.0.0.1:8765", OK),
        ("http://127.0.0.1:8766", FAIL),
        ("http://127.0.0.2:8765", FAIL),
        ("https://127.0.0.1:8765", FAIL),
        ("http://127.0.0.1:8765/x", FAIL),
        ("http://127.0.0.1:8765/?a=1", FAIL),
        ("http://127.0.0.1:8765/#f", FAIL),
        ("http://127.0.0.1", FAIL),
        ("http://[::1]:8765", FAIL),
        ("http://LOCALHOST:8765", FAIL),
        ("http://127.0.0.1:65535", FAIL),
        ("http://127.0.0.1:1", FAIL),
        ("65535", FAIL),
        ("1", FAIL),
        ("http://[::ffff:127.0.0.1]:8765", FAIL),
        ("http://a-b.example:8765", FAIL),
        ("http://" + "a" * 63 + ":8765", FAIL),
    ],
)
def test_proxy_verdict_on_a_well_formed_address(proxy: str, status: str) -> None:
    assert doctor.proxy_verdict(proxy, 8765)[0] == status


def test_proxy_verdict_never_raises_on_odd_digits() -> None:
    assert doctor.proxy_verdict("\u00b3", 8080)[0] == WARN
    assert doctor.proxy_verdict("8080", 8080)[0] == OK
    assert doctor.proxy_verdict("8081", 8080)[0] == FAIL


@pytest.mark.parametrize(
    "answer",
    [
        (0, "{}", ""),
        (0, "", ""),
        (0, "not json", ""),
        (0, "[1, 2]", ""),
        (0, json.dumps({"Web": {f"{RP_ID}:443": {"Handlers": []}}}), ""),
        (0, json.dumps({"Web": {"other.example.com:443": {}}}), ""),
        (1, "", "Tailscale is stopped.\n"),
        ProgramFailed("/fake/tailscale gave no answer in 10 s"),
    ],
)
def test_a_serve_status_that_doctor_cannot_read_warns(
    ps: PasskeySetup, answer: Answer
) -> None:
    ps.base.answers["tailscale"] = answer
    check = ps.doctor()["Tailscale Serve"]
    assert check.status == WARN, check


def test_no_tailscale_program_warns(ps: PasskeySetup) -> None:
    ps.base.tailscale = None
    check = ps.doctor()["Tailscale Serve"]
    assert check.status == WARN and "no Tailscale program" in check.detail
    assert not [a for a, _ in ps.base.calls if a[0] == str(TAILSCALE)]


# The OpenSSH version -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "status"),
    [
        ("OpenSSH_9.9p1, LibreSSL 3.3.6", OK),
        ("OpenSSH_10.5p1, OpenSSL 3.5", OK),
        ("OpenSSH_9.5p1", OK),
        ("OpenSSH_9.4p1", WARN),
        ("OpenSSH_for_Windows_9.5p1, LibreSSL 3.8.2", OK),
        ("OpenSSH_for_Windows_8.1p1", WARN),
        ("OpenSSH_9.2p1 Debian-2+deb12u3, OpenSSL 3.0.15", WARN),
        ("OpenSSH_8.1p1", WARN),
        ("no version here", WARN),
    ],
)
def test_the_openssh_version_without_a_passkey(
    setup: Setup, line: str, status: str
) -> None:
    setup.answers["version"] = (0, "", line + "\n")
    check = setup.doctor()["OpenSSH version"]
    assert check.status == status
    if line.startswith("OpenSSH_9.2"):
        assert "CRLF signature files are refused" in check.detail


@pytest.mark.parametrize(
    ("line", "status"),
    [
        ("OpenSSH_8.1p1", FAIL),
        ("OpenSSH_8.2p1", WARN),
        ("OpenSSH_9.4p1", WARN),
        ("OpenSSH_9.9p1", OK),
        ("OpenSSH_for_Windows_8.1p1", FAIL),
        ("OpenSSH_for_Windows_9.5p1", OK),
    ],
)
def test_the_openssh_version_with_a_passkey(
    ps: PasskeySetup, line: str, status: str
) -> None:
    ps.base.answers["version"] = (0, "", line + "\n")
    assert ps.doctor()["OpenSSH version"].status == status


def test_openssh_version() -> None:
    assert doctor.openssh_version("OpenSSH_9.2p1 Debian") == (9, 2)
    assert doctor.openssh_version("OpenSSH_for_Windows_9.5p1, LibreSSL") == (9, 5)
    assert doctor.openssh_version("OpenSSH_for_Windows_8.1p1") == (8, 1)
    assert doctor.openssh_version(None) is None
    assert doctor.openssh_version("OpenSSH_\uff11.\uff12") is None
    assert doctor.openssh_version("OpenSSH_\u0669.\u0665p1") is None


# The signer history ------------------------------------------------------------------


def _signed(root: Path, name: str, fp: str) -> None:
    run = root / "applications" / name
    run.mkdir(parents=True, exist_ok=True)
    manifest = {"signed": True, "signer_fingerprint": fp}
    (run / "manifest.json").write_text(json.dumps(manifest), "utf-8")


def test_runs_signed_by_each_key_of_the_signer_are_ok(ps: PasskeySetup) -> None:
    _signed(ps.base.root, "2026-01-02-acme-a", FP)
    _signed(ps.base.root, "2026-01-03-acme-b", ps.fp)
    _signed(ps.base.root, "2026-01-04-acme-c", ps.fp)
    check = ps.doctor()["signer history"]
    assert check.status == OK
    assert check.detail.startswith("3 signed run(s): ")
    assert f"1 with {FP}" in check.detail and f"2 with {ps.fp}" in check.detail


def test_a_run_signed_by_a_key_in_no_line_warns(ps: PasskeySetup) -> None:
    _signed(ps.base.root, "2026-01-02-acme-a", ps.fp)
    _signed(ps.base.root, "2026-01-03-acme-b", OTHER_FP)
    check = ps.doctor()["signer history"]
    assert check.status == WARN and "2026-01-03-acme-b" in check.detail
    assert "2026-01-02-acme-a" not in check.detail
