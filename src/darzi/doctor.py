"""`facts doctor`: check the set-up of one data root (docs/SPEC.md section 6).

Each check gives one `Check` with the status OK, WARN or FAIL. A check that
fails does not stop the other checks: `run_doctor()` turns an exception that a
check does not catch into one FAIL line with the name of the exception class.
Only an absent data root or a `facts.toml` that is not valid stops `doctor`
(InputError, exit code 2).

Rules for each check (hard rule 5):

- `doctor` changes no file and never signs: no argument list holds `-Y`.
- It never reads the bytes of the private key. It only takes the file status
  with `lstat`; `ssh-keygen` reads the key file.
- It never prompts. Each program has an absolute path, a list of arguments,
  no shell, stdin from the null device, a new session (so that no terminal is
  there to ask on) and a time limit. See `run_program()`.
- The programs get the environment of this process unchanged. darzi reads no
  variable of it here: `ssh-add -l` finds the agent by itself.

Network (docs/SPEC.md section 6): the release lookup is one GET to the fixed
address RELEASE_URL; `--offline` skips it. The local check is one GET to the
backend and one to the frontend of Resume Matcher, only after the loopback
guard of `loopback_url()` passes and the host name resolves to loopback
addresses only. Each client ignores the proxy settings (`trust_env=False`),
follows no redirect, sends no body, no cookie and no token, and has a time
limit and a size limit. Tests give a mock transport and a fake resolver.

The passkey checks (design 2026-12-05, section 5.7) run only when facts.toml
has `[approval.passkey]`. The port check binds 127.0.0.1:<port> and closes the
socket at once, then opens a TCP connection to 127.0.0.1:<port> and to
[::1]:<port> and closes each at once with no data (see `port_is_free()`); it
connects to no other host. The Tailscale check runs the local
program `tailscale serve status --json` (a read; doctor never starts or changes
Tailscale) through `run_program()`.
"""

from __future__ import annotations

import base64
import binascii
import fnmatch
import hashlib
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from darzi import __version__
from darzi.config import Config, PasskeySettings, load_config
from darzi.facts.repo import InputError, find_repo
from darzi.paths import is_dir, is_file
from darzi.render import pages, resume_matcher
from darzi.render.resume_matcher import ResumeMatcher, ResumeMatcherConfig
from darzi.runs.approve_lock import is_held, read_info
from darzi.runs.localweb import BIND
from darzi.runs.passkey import KEY_TYPE, PasskeyError, find_passkey_key, parse_key_blob
from darzi.runs.runs import APPLICATIONS
from darzi.runs.signing import (
    SSH_KEYGEN,
    allowed_signers_path,
    key_path,
    settings_problem,
)

OK = "ok"
WARN = "WARN"
FAIL = "FAIL"

SSH = "/usr/bin/ssh"
SSH_ADD = "/usr/bin/ssh-add"
PROGRAM_TIMEOUT = 10.0
AGENT_TIMEOUT = 5.0

USER_AGENT = f"darzi/{__version__}"
# The public tag list of Resume Matcher at GitHub. A constant: it never comes
# from a file, a setting or the git settings of the clone.
RELEASE_URL = "https://api.github.com/repos/srbhr/Resume-Matcher/tags?per_page=100"
RELEASE_TIMEOUT = httpx.Timeout(5.0)
MAX_TAGS_BYTES = 1024 * 1024
HEALTH_PATH = "/api/v1/health"
HEALTH_TIMEOUT = httpx.Timeout(3.0)
MAX_HEALTH_BYTES = 64 * 1024

MAX_SIGNERS_BYTES = 64 * 1024
MAX_MANIFEST_BYTES = 256 * 1024
MANIFEST = "manifest.json"
# The SQLite file that the Resume Matcher backend makes in its data folder
# (`settings.sqlite_path` in apps/backend/app/config.py). A CLI call makes it
# when it is absent, so `doctor` runs the CLI only when the file is there.
RM_DATABASE = "resume_matcher.db"

SEMVER = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
SHA256_FINGERPRINT = re.compile(r"SHA256:[A-Za-z0-9+/]+")
PIN = re.compile(r"[0-9a-f]{7,64}")
FULL_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
KEY_TYPE_PREFIXES = ("ssh-", "ecdsa-", "sk-")

# The version line of `ssh -V`, for example "OpenSSH_9.9p1, LibreSSL 3.3.6" or,
# on Windows, "OpenSSH_for_Windows_9.5p1, LibreSSL 3.8.2".
# ASCII digits only: \d also takes digits such as "１" (full width).
OPENSSH_VERSION = re.compile(r"OpenSSH_(?:for_Windows_)?([0-9]+)\.([0-9]+)")
# OpenSSH reads webauthn signatures from 8.2, and SSHSIG files with CRLF line
# ends from 9.5 (release notes of OpenSSH 8.2 and 9.5).
OPENSSH_WEBAUTHN = (8, 2)
OPENSSH_CRLF = (9, 5)

# The places where Tailscale installs its command-line program, in the order of
# the search. A fixed list of absolute paths, as for LibreOffice: no PATH lookup.
TAILSCALE_PATHS = (
    Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale"),
    Path("/opt/homebrew/bin/tailscale"),
    Path("/usr/local/bin/tailscale"),
    Path("/usr/bin/tailscale"),
)
HTTPS_PORT = "443"
# A port in a Tailscale Serve proxy address: ASCII digits only. (str.isdigit()
# also accepts digits such as "³" that int() refuses.)
ASCII_PORT = re.compile(r"[0-9]+")
# A well-formed Tailscale Serve proxy address, in plain ASCII with no spaces:
# an optional "scheme://", a host name, IPv4 address or [IPv6] address, an
# optional ":port", and an optional path (with a query or fragment). There is
# no user part. Each other text is malformed, and doctor cannot tell where it
# goes (WARN).
PROXY_FORM = re.compile(
    r"(?:(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://)?"
    r"(?P<host>[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])"
    r"(?::(?P<port>[0-9]+))?"
    r"(?P<path>/[\x21-\x7e]*)?"
)
# The largest TCP port, and the most digits of a port that doctor reads.
MAX_PORT = 65535
MAX_PORT_DIGITS = 5
# One DNS label: 1-63 ASCII letters, digits or "-", not "-" at the start or end.
DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
# The fields of a Tailscale Serve HTTPHandler (tailscale/tailscale ipn/serve.go).
# Tailscale serves the first non-empty field of SERVE_ORDER (serveWebHandler in
# ipn/ipnlocal/serve.go): Text, then Redirect, then Path, then Proxy. An empty
# string means "not set". AcceptAppCaps only adds headers to a proxy request.
SERVE_ORDER = ("Text", "Redirect", "Path", "Proxy")
HANDLER_KEYS = frozenset((*SERVE_ORDER, "AcceptAppCaps"))
# The time limit of one connection in the port check, in seconds.
PORT_PROBE_TIMEOUT = 0.5


@dataclass(frozen=True)
class Check:
    """The result of one check: a name, OK, WARN or FAIL, and one detail line."""

    name: str
    status: str
    detail: str


class ProgramFailed(Exception):
    """A program could not start, or it did not end in its time limit."""


# A program runner takes the argument list and the time limit in seconds. It
# returns the exit code, stdout and stderr. Tests give a fake runner.
Program = Callable[[Sequence[str], float], tuple[int, str, str]]
Resolver = Callable[[str], list[str]]


def run_program(args: Sequence[str], timeout: float) -> tuple[int, str, str]:
    """Run one program so that it cannot prompt; return code, stdout, stderr.

    The program has an absolute path and a list of arguments, and runs with
    no shell. stdin is the null device. `start_new_session` gives the program
    a new session with no controlling terminal, so it has no terminal to ask
    on. Raises ProgramFailed when the program cannot start or takes longer
    than `timeout` seconds.
    """
    argv = list(args)
    if not argv or not os.path.isabs(argv[0]):
        raise ProgramFailed(f"{argv[:1]} is not an absolute program path")
    try:
        done = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            start_new_session=True,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProgramFailed(f"{argv[0]} gave no answer in {timeout:g} s") from exc
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ProgramFailed(f"cannot start {argv[0]}: {exc}") from exc
    return done.returncode, done.stdout, done.stderr


def find_tailscale() -> Path | None:
    """Return the first Tailscale program of `TAILSCALE_PATHS`, or None."""
    for path in TAILSCALE_PATHS:
        if is_file(path):
            return path
    return None


def system_resolver(host: str) -> list[str]:
    """Return the addresses of `host` from the system name lookup."""
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


@dataclass(frozen=True)
class Tools:
    """The programs, the HTTP transport, the resolver and the program searches.

    Production uses the defaults. Tests give fakes, so that no test starts a
    real program or makes a network call by accident.
    """

    run: Program = run_program
    transport: httpx.BaseTransport | None = None
    resolver: Resolver = system_resolver
    find_soffice: Callable[[], Path | None] = pages.find_soffice
    find_tailscale: Callable[[], Path | None] = find_tailscale


@dataclass
class _State:
    """What one check finds and a later check needs."""

    repo: Path
    config: Config
    signer_keys: set[str] = field(default_factory=lambda: set[str]())
    signers_text: str | None = None
    ssh_version: str | None = None
    key: Path | None = None
    fingerprint: str | None = None
    renderer: ResumeMatcherConfig | None = None


def has_failure(checks: Iterable[Check]) -> bool:
    """Return True when one or more checks are FAIL."""
    return any(c.status == FAIL for c in checks)


def run_doctor(
    repo_arg: Path | None, offline: bool = False, tools: Tools | None = None
) -> list[Check]:
    """Run each check of `facts doctor` in order and return the results.

    Raises InputError when there is no data root or `facts.toml` is not valid.
    """
    tools = tools or Tools()
    repo = find_repo(repo_arg)
    config = load_config(repo)
    state = _State(repo, config)
    checks = [
        _versions(),
        Check("data root", OK, str(repo)),
        Check("facts.toml", OK, "valid"),
    ]
    steps: list[tuple[str, Callable[[_State, Tools], Check]]] = [
        ("approval settings", _approval_settings),
        ("allowed_signers", _allowed_signers),
        ("ssh-keygen", _ssh_keygen),
        ("OpenSSH version", _openssh_version),
        ("key file", _key_file),
        ("key fingerprint", _key_fingerprint),
        ("key passphrase", _key_passphrase),
        ("ssh-agent", _agent),
        ("signer history", _signer_history),
    ]
    passkey = config.passkey
    passkey_steps: list[tuple[str, Callable[[_State, Tools], Check]]] = []
    if passkey is not None:
        # Design 5.7: no new line when [approval.passkey] is absent.
        passkey_steps = [
            ("passkey settings", lambda s, t: _passkey_settings(s, passkey)),
            ("passkey port", lambda s, t: _passkey_port(s, passkey)),
            ("Tailscale Serve", lambda s, t: _tailscale_serve(t, passkey)),
        ]
    other_steps: list[tuple[str, Callable[[_State, Tools], Check]]] = [
        ("renderer settings", _renderer_settings),
        ("renderer commit", _renderer_commit),
        ("release tags", lambda s, t: _release(s, t, offline)),
        ("renderer records", _renderer_records),
        ("renderer backend", lambda s, t: _health(s, t, "backend", "backend_url")),
        ("renderer frontend", lambda s, t: _health(s, t, "frontend", "frontend_url")),
        ("LibreOffice", _libreoffice),
        ("form settings", _form),
    ]
    for name, step in steps + passkey_steps + other_steps:
        checks.append(_guarded(name, step, state, tools))
    return checks


def _guarded(
    name: str, step: Callable[[_State, Tools], Check], state: _State, tools: Tools
) -> Check:
    """Run one check. An exception that the check does not catch is one FAIL.

    This keeps the rule that one check never stops the other checks.
    KeyboardInterrupt and SystemExit are not an Exception, so they still stop.
    """
    try:
        return step(state, tools)
    except Exception as exc:  # noqa: BLE001 - one check must not stop the others
        return Check(
            name,
            FAIL,
            f"the check stopped with {type(exc).__name__}. Correct the file or "
            "the setting that it reads, then run facts doctor again.",
        )


def _versions() -> Check:
    python = sys.version.split()[0]
    return Check("versions", OK, f"darzi {__version__}, Python {python}")


# --- The approval key ----------------------------------------------------------


def _approval_settings(state: _State, tools: Tools) -> Check:
    problem = settings_problem(state.repo, state.config.approval)
    if problem:
        return Check("approval settings", FAIL, f"{problem}. Correct facts.toml.")
    approval = state.config.approval
    return Check(
        "approval settings",
        OK,
        f"signer {approval.signer}, namespace {approval.namespace}",
    )


@dataclass(frozen=True)
class SignerEntry:
    """One line of `allowed_signers`: principals, namespaces and the key."""

    principals: tuple[str, ...]
    namespaces: tuple[str, ...] | None
    fingerprint: str | None
    key_type: str | None = None
    # The application string of a passkey key (`sk-ecdsa-sha2-nistp256`), else None.
    application: str | None = None

    def names(self, signer: str) -> bool:
        """Return True when a principal pattern of this line matches `signer`."""
        return any(fnmatch.fnmatchcase(signer, p) for p in self.principals)

    def permits(self, namespace: str) -> bool:
        """Return True when this line is valid for `namespace`."""
        if self.namespaces is None:
            return True
        return any(fnmatch.fnmatchcase(namespace, n) for n in self.namespaces)


def _split(text: str, separators: str) -> list[str]:
    """Split `text` at each separator that is not inside double quotes."""
    parts: list[str] = []
    current: list[str] = []
    quoted = False
    for char in text:
        if char == '"':
            quoted = not quoted
            current.append(char)
        elif char in separators and not quoted:
            if current:
                parts.append("".join(current))
            current = []
        else:
            current.append(char)
    if current:
        parts.append("".join(current))
    return parts


def key_fingerprint(blob: str) -> str | None:
    """Return the OpenSSH SHA-256 fingerprint of a base64 public key, or None."""
    try:
        raw = base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError):
        return None
    digest = base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii")
    return "SHA256:" + digest.rstrip("=")


def parse_allowed_signers(text: str) -> list[SignerEntry]:
    """Return each entry of an `allowed_signers` text. Comments are skipped."""
    entries: list[SignerEntry] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fields = _split(line, " \t")
        principals = tuple(fields[0].split(","))
        rest = fields[1:]
        namespaces: tuple[str, ...] | None = None
        if rest and not rest[0].startswith(KEY_TYPE_PREFIXES):
            for option in _split(rest[0], ","):
                name, _, value = option.partition("=")
                if name.lower() == "namespaces":
                    namespaces = tuple(value.strip('"').split(","))
            rest = rest[1:]
        fingerprint = key_fingerprint(rest[1]) if len(rest) >= 2 else None
        key_type = rest[0] if rest else None
        application = (
            _application(rest[1])
            if key_type == KEY_TYPE and fingerprint is not None
            else None
        )
        entries.append(
            SignerEntry(principals, namespaces, fingerprint, key_type, application)
        )
    return entries


def _application(blob: str) -> str | None:
    """Return the application string of a base64 passkey key, or None."""
    try:
        _point, application = parse_key_blob(base64.b64decode(blob, validate=True))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None
    return application


def _is_passkey(entry: SignerEntry, passkey: PasskeySettings | None) -> bool:
    """Return True when `entry` is the passkey key of the `[approval.passkey]` path."""
    return (
        passkey is not None
        and entry.key_type == KEY_TYPE
        and entry.application == passkey.rp_id
    )


def _listed(entry: SignerEntry, passkey: PasskeySettings | None) -> str:
    """Return the type and fingerprint of one key, for the detail line."""
    text = f"{entry.key_type} {entry.fingerprint}"
    if _is_passkey(entry, passkey):
        text += " (the passkey)"
    return text


def _allowed_signers(state: _State, tools: Tools) -> Check:
    name = "allowed_signers"
    approval = state.config.approval
    path = allowed_signers_path(state.repo, approval)
    if path is None or approval.signer is None or approval.namespace is None:
        return Check(
            name,
            FAIL,
            "no allowed_signers file inside the data root. Make it as the README "
            "says, and set [approval] allowed_signers in facts.toml.",
        )
    try:
        with path.open("rb") as f:
            data = f.read(MAX_SIGNERS_BYTES + 1)
        if len(data) > MAX_SIGNERS_BYTES:
            return Check(name, FAIL, f"{path} is too large. Keep one line a key.")
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return Check(name, FAIL, f"cannot read {path}: {exc}")
    state.signers_text = text
    entries = [e for e in parse_allowed_signers(text) if e.names(approval.signer)]
    usable = [e for e in entries if e.permits(approval.namespace) and e.fingerprint]
    other = len(entries) - len(usable)
    state.signer_keys = {e.fingerprint for e in usable if e.fingerprint}
    who = f"{approval.signer!r} in the namespace {approval.namespace!r}"
    if not usable:
        return Check(
            name,
            FAIL,
            f"no key for {who}. Add the line of the approval key (see the README).",
        )
    # Design 5.7: with a passkey, the signer has two keys on purpose: one key
    # file key and one passkey key. Two or more of one kind is a WARN.
    passkey = state.config.passkey
    passkeys = [e for e in usable if _is_passkey(e, passkey)]
    key_files = [e for e in usable if not _is_passkey(e, passkey)]
    keys = ", ".join(sorted(_listed(e, passkey) for e in usable))
    count = "one key" if len(usable) == 1 else f"{len(usable)} keys"
    if len(key_files) > 1:
        return Check(
            name,
            WARN,
            f"{count} for {who}: {keys}. Keep only one key file key.",
        )
    if len(passkeys) > 1:
        return Check(
            name,
            WARN,
            f"{count} for {who}: {keys}. Keep only one passkey key.",
        )
    if other:
        return Check(
            name,
            WARN,
            f"{count} for {who}: {keys}. {other} other line(s) for the signer "
            "are not valid in this namespace.",
        )
    return Check(name, OK, f"{count} for {who}: {keys}")


def _ssh_keygen(state: _State, tools: Tools) -> Check:
    if not is_file(Path(SSH_KEYGEN)) or not os.access(SSH_KEYGEN, os.X_OK):
        return Check(
            "ssh-keygen", FAIL, f"no program at {SSH_KEYGEN}. Install OpenSSH."
        )
    try:
        _code, out, err = tools.run([SSH, "-V"], PROGRAM_TIMEOUT)
    except ProgramFailed:
        return Check("ssh-keygen", OK, f"{SSH_KEYGEN} (version not known)")
    version = (err.strip() or out.strip()).splitlines()
    state.ssh_version = version[0] if version else None
    return Check(
        "ssh-keygen", OK, f"{SSH_KEYGEN}, {version[0] if version else 'version?'}"
    )


def openssh_version(line: str | None) -> tuple[int, int] | None:
    """Return (major, minor) of an `ssh -V` line, or None when it is not known."""
    found = OPENSSH_VERSION.search(line or "")
    if found is None:
        return None
    return int(found.group(1)), int(found.group(2))


def _openssh_version(state: _State, tools: Tools) -> Check:
    name = "OpenSSH version"
    version = openssh_version(state.ssh_version)
    if version is None:
        return Check(name, WARN, "not known: ssh -V gave no OpenSSH version")
    shown = f"OpenSSH {version[0]}.{version[1]}"
    if state.config.passkey is not None and version < OPENSSH_WEBAUTHN:
        return Check(
            name,
            FAIL,
            f"{shown} cannot verify a passkey (webauthn) signature; that needs "
            "OpenSSH 8.2 or later. Install a newer OpenSSH.",
        )
    if version < OPENSSH_CRLF:
        return Check(
            name,
            WARN,
            f"{shown}: CRLF signature files are refused by this version; "
            "approvals still fail closed. OpenSSH 9.5 or later is recommended.",
        )
    return Check(name, OK, shown)


def _inside(path: Path, folder: Path) -> bool:
    try:
        return path.resolve().is_relative_to(folder.resolve())
    except (OSError, RuntimeError, ValueError):
        return False


def _key_file(state: _State, tools: Tools) -> Check:
    name = "key file"
    if state.config.approval.key is None:
        return Check(name, FAIL, "facts.toml has no [approval] key. Set the key path.")
    path = key_path(state.config.approval)
    if path is None:
        return Check(name, FAIL, "[approval] key must be an absolute path or ~/...")
    try:
        link = stat.S_ISLNK(os.lstat(path).st_mode)
        info = os.stat(path) if link else os.lstat(path)
    except FileNotFoundError:
        return Check(name, FAIL, f"no key at {path}. Make it as the README says.")
    except (OSError, ValueError) as exc:
        return Check(name, FAIL, f"cannot read the status of {path}: {exc}")
    if not stat.S_ISREG(info.st_mode):
        return Check(name, FAIL, f"{path} is not a regular file.")
    if info.st_uid != os.getuid():
        return Check(name, FAIL, f"{path} belongs to another user.")
    if stat.S_IMODE(info.st_mode) & 0o077:
        return Check(
            name,
            FAIL,
            f"other users can use {path}. Run: chmod 600 {path}",
        )
    if _inside(path, state.repo):
        return Check(
            name, FAIL, f"{path} is inside the data root. Move it out of the data root."
        )
    state.key = path
    if link:
        return Check(name, WARN, f"{path} is a symbolic link. Use the file itself.")
    return Check(name, OK, str(path))


def _key_fingerprint(state: _State, tools: Tools) -> Check:
    name = "key fingerprint"
    if state.key is None:
        return Check(name, WARN, "not checked: no usable key file")
    try:
        code, out, err = tools.run(
            [SSH_KEYGEN, "-l", "-f", str(state.key)], PROGRAM_TIMEOUT
        )
    except ProgramFailed as exc:
        return Check(name, FAIL, f"{exc}")
    found = SHA256_FINGERPRINT.search(out)
    if code != 0 or found is None:
        reason = (err.strip().splitlines() or [f"exit code {code}"])[-1]
        return Check(name, FAIL, f"ssh-keygen cannot read the key: {reason}")
    state.fingerprint = found.group(0)
    if state.fingerprint not in state.signer_keys:
        return Check(
            name,
            FAIL,
            f"{state.fingerprint}: allowed_signers has no line for this key and "
            "the signer. Add the line of this key.",
        )
    return Check(name, OK, f"{state.fingerprint}, in allowed_signers")


def _key_passphrase(state: _State, tools: Tools) -> Check:
    name = "key passphrase"
    if state.key is None:
        return Check(name, WARN, "not checked: no usable key file")
    try:
        # -P "" tries an empty passphrase. stdout (the public key) is dropped.
        code, _out, err = tools.run(
            [SSH_KEYGEN, "-y", "-P", "", "-f", str(state.key)], PROGRAM_TIMEOUT
        )
    except ProgramFailed as exc:
        return Check(name, WARN, f"not checked: {exc}")
    if code == 0:
        return Check(
            name,
            FAIL,
            "the key has no passphrase, so each process that can read it can "
            f"approve. Run: ssh-keygen -p -f {state.key}",
        )
    if "incorrect passphrase" in err.lower():
        return Check(name, OK, "the key has a passphrase")
    reason = (err.strip().splitlines() or [f"exit code {code}"])[-1]
    return Check(name, WARN, f"not checked: {reason}")


def _agent(state: _State, tools: Tools) -> Check:
    name = "ssh-agent"
    if not is_file(Path(SSH_ADD)):
        return Check(name, OK, f"no {SSH_ADD}, so no agent check")
    if state.fingerprint is None:
        return Check(name, WARN, "not checked: the key fingerprint is not known")
    try:
        code, out, _err = tools.run([SSH_ADD, "-l"], AGENT_TIMEOUT)
    except ProgramFailed as exc:
        return Check(name, WARN, f"not checked: {exc}")
    if code == 2:
        return Check(name, OK, "no agent runs")
    if code == 1:
        return Check(name, OK, "the agent holds no key")
    if code != 0:
        return Check(name, WARN, f"not checked: ssh-add gave exit code {code}")
    loaded = set(SHA256_FINGERPRINT.findall(out))
    if state.fingerprint in loaded:
        return Check(
            name,
            FAIL,
            "the approval key is loaded in the agent, so a process can sign with "
            f"no passphrase. Run: ssh-add -d {state.key}",
        )
    return Check(name, OK, "the approval key is not loaded")


def _signer_history(state: _State, tools: Tools) -> Check:
    name = "signer history"
    if state.fingerprint is None:
        return Check(name, WARN, "not checked: the key fingerprint is not known")
    folder = state.repo / APPLICATIONS
    signed: dict[str, int] = {}
    other: list[str] = []
    try:
        runs = sorted(folder.iterdir()) if is_dir(folder) else []
    except OSError as exc:
        return Check(name, WARN, f"not checked: {exc}")
    for run in runs:
        data = _manifest(run / MANIFEST)
        if data is None or data.get("signed") is not True:
            continue
        found: Any = data.get("signer_fingerprint")
        shown = found if isinstance(found, str) else "no fingerprint"
        signed[shown] = signed.get(shown, 0) + 1
        # Design 5.7: a run signed by any key of the signer is OK.
        if found not in state.signer_keys:
            other.append(run.name)
    total = sum(signed.values())
    if other:
        return Check(
            name,
            WARN,
            f"{len(other)} signed run(s) name a key that allowed_signers does not "
            f"list for the signer: {', '.join(other)}. Make sure that you "
            "approved them.",
        )
    if not total:
        return Check(name, OK, "0 signed run(s)")
    keys = ", ".join(f"{n} with {fp}" for fp, n in sorted(signed.items()))
    return Check(name, OK, f"{total} signed run(s): {keys}")


# --- The passkey path (design 5.7) ------------------------------------------------


def _passkey_settings(state: _State, passkey: PasskeySettings) -> Check:
    """Check the passkey settings and the one passkey key of the signer.

    `load_config()` already refused a bad rp_id, port or credential_id (then
    doctor stops before each check, as for each facts.toml that is not valid).
    """
    name = "passkey settings"
    approval = state.config.approval
    if passkey.credential_id is None:
        return Check(
            name,
            FAIL,
            "[approval.passkey] has no credential_id. Run facts passkey enroll and "
            "copy the credential_id into facts.toml.",
        )
    if state.signers_text is None or approval.signer is None:
        return Check(name, WARN, "not checked: allowed_signers cannot be read")
    if approval.namespace is None:
        return Check(name, WARN, "not checked: [approval] has no namespace")
    try:
        blob = find_passkey_key(
            state.signers_text, approval.signer, approval.namespace, passkey.rp_id
        )
    except PasskeyError as exc:
        return Check(name, FAIL, f"{exc}.")
    fingerprint = key_fingerprint(base64.b64encode(blob).decode("ascii"))
    return Check(
        name,
        OK,
        f"rp_id {passkey.rp_id}, port {passkey.port}, passkey key {fingerprint}",
    )


def _listener_at(family: socket.AddressFamily, host: str, port: int) -> bool:
    """Return True when a program accepts a TCP connection at (host, port).

    The connection closes at once and sends no data. A refused connection, or
    an address that this computer does not have (no IPv6), means no listener.
    A connection that gets no answer in the time limit counts as a listener:
    a full queue of a busy program gives that.
    """
    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
    except OSError:
        return False
    with sock:
        sock.settimeout(PORT_PROBE_TIMEOUT)
        try:
            sock.connect((host, port))
        except TimeoutError:
            return True
        except OSError:
            return False
    return True


def port_is_free(port: int) -> bool:
    """Return True when the approval server can use `port` on 127.0.0.1 now.

    Two steps:

    1. Bind 127.0.0.1:`port` with the option of the approval server
       (`SO_REUSEADDR`), and close the socket at once. This step finds each
       socket that the server cannot bind next to, so its result is the
       result of the bind of the server. A closed connection in TIME_WAIT of
       the approval server itself (or of another program that sets
       `SO_REUSEADDR`) does not stop this bind, on macOS and on Linux. On
       Linux, a TIME_WAIT connection of a program that does not set
       `SO_REUSEADDR` stops it (Linux needs the option on both sockets);
       the server cannot bind then either, so "in use" is correct. But on
       macOS this bind passes when another program listens on 0.0.0.0, and
       on each system it passes when the program listens on ::1 or ::.
    2. Connect to 127.0.0.1:`port` and to [::1]:`port`, and close each at
       once with no data. A listener on 127.0.0.1 or 0.0.0.0 accepts the first;
       a listener on ::1 or :: accepts the second. A TIME_WAIT socket accepts
       no connection, so this step never gives "in use" for TIME_WAIT.

    Binds without `SO_REUSEADDR` are not used: each TIME_WAIT socket makes
    them fail, also when the server can bind, which gives a false "in use".
    The check connects to no other host.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((BIND, port))
        except OSError:
            return False
    if _listener_at(socket.AF_INET, BIND, port):
        return False
    return not (socket.has_ipv6 and _listener_at(socket.AF_INET6, "::1", port))


def _passkey_port(state: _State, passkey: PasskeySettings) -> Check:
    name = "passkey port"
    port = passkey.port
    if port_is_free(port):
        return Check(name, OK, f"{BIND}:{port} is free")
    try:
        info = read_info(state.repo) if is_held(state.repo) else None
    except InputError as exc:
        return Check(name, WARN, f"{BIND}:{port} is in use, and {exc}")
    if info is not None and info.port == port:
        return Check(
            name,
            OK,
            f"{BIND}:{port} is used by the darzi approval server (process {info.pid})",
        )
    return Check(
        name,
        WARN,
        f"port {port} is used by another program on this computer (on "
        "127.0.0.1, 0.0.0.0, ::1 or ::), or a closed connection of that program "
        "still holds it for a short time, so the approval server cannot start or "
        "shares the port. Stop that program, or set another port in "
        "[approval.passkey].",
    )


def _web_entries(config: dict[str, Any]) -> list[tuple[str, Any]]:
    """Return the (host:port, web settings) pairs of a Tailscale Serve config.

    The background settings are under "Web"; the settings of each foreground
    `tailscale serve` are under "Foreground" -> <session> -> "Web". The
    foreground configs come first and the background config last, in the order
    that Tailscale reads them (`ServeConfigView.FindWeb` in `ipn/serve.go`).
    """
    configs: list[Any] = []
    foreground: Any = config.get("Foreground")
    if isinstance(foreground, dict):
        configs += list(foreground.values())  # pyright: ignore[reportUnknownArgumentType]
    configs.append(config)
    pairs: list[tuple[str, Any]] = []
    for one in configs:
        web: Any = one.get("Web") if isinstance(one, dict) else None
        if isinstance(web, dict):
            pairs += [(str(k), v) for k, v in web.items()]  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    return pairs


def _port_number(text: str) -> int | None:
    """Return the port of 1-65535 in ASCII digits `text`, or None.

    The digit count is checked first, so a very long text never goes to int().
    """
    if not ASCII_PORT.fullmatch(text) or len(text) > MAX_PORT_DIGITS:
        return None
    number = int(text)
    return number if 1 <= number <= MAX_PORT else None


def _valid_host(host: str) -> bool:
    """Return True for a bracketed IPv6 address or a host of valid DNS labels."""
    if host.startswith("["):
        try:
            ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            return False
        return True
    labels = host.split(".")
    return len(host) <= 253 and all(DNS_LABEL.fullmatch(one) for one in labels)


def proxy_verdict(proxy: str, port: int) -> tuple[str, str]:
    """Return (OK, WARN or FAIL, detail) for a Tailscale Serve proxy address.

    OK: exactly a bare ASCII port, or http://127.0.0.1:<port> (also with no
    "http://", and with one optional "/" at the end), that is `port`.
    WARN: doctor cannot tell, because the address is not in `PROXY_FORM`
    (spaces, a user part, a second port, a non-ASCII character and so on), the
    port is not 1-65535 (or has more than 5 digits), or the host is not a
    bracketed IPv6 address or valid DNS labels.
    FAIL: a well-formed address to another port, host, scheme or path;
    `localhost` is a FAIL too, because it can resolve to ::1 and reach another
    program.
    """
    want = f"{BIND}:{port}"
    cannot_tell = WARN, f"doctor cannot tell where the proxy {proxy!r} goes"
    if ASCII_PORT.fullmatch(proxy):
        number = _port_number(proxy)
        if number is None:
            return cannot_tell
        if number == port:
            return OK, f"forwards to {proxy}"
        return FAIL, f"forwards to port {proxy}, not to {want}"
    found = PROXY_FORM.fullmatch(proxy)
    if found is None or not _valid_host(found["host"]):
        return cannot_tell
    text = found["port"]
    number = None if text is None else _port_number(text)
    if text is not None and number is None:
        return cannot_tell
    scheme = (found["scheme"] or "http").lower()
    host = found["host"].lower()
    if scheme != "http":
        return FAIL, f"forwards to {proxy}, not to http://{want}"
    if host == "localhost":
        return (
            FAIL,
            f"forwards to {proxy}: localhost can resolve to ::1 and reach "
            f"another program. Use {want}",
        )
    if host != BIND or number != port:
        return FAIL, f"forwards to {proxy}, not to {want}"
    if found["path"] not in (None, "/"):
        return FAIL, f"forwards to {proxy}, not to the path / of {want}"
    return OK, f"forwards to {proxy}"


def serve_forward(status: Any, rp_id: str) -> tuple[str, str | None]:
    """Return where `tailscale serve status --json` forwards `https://<rp_id>/`.

    The result is ("none", None) with no entry for `<rp_id>:443`,
    ("proxy", address) when Tailscale serves the path "/" with its Proxy, and
    ("other", text) for no handler of "/" or a handler that Tailscale serves
    with a non-empty Text, Redirect or Path (Tailscale uses these before the
    Proxy). Raise ValueError when doctor cannot tell: the shape is not known,
    the handler of "/" is not an object, it has a key that is not a field of
    a Tailscale HTTPHandler, a field has the wrong type, or no field is set.
    """
    if not isinstance(status, dict):
        raise ValueError("the status is not a JSON object")
    config: dict[str, Any] = status  # pyright: ignore[reportUnknownVariableType]
    wanted = f"{rp_id}:{HTTPS_PORT}"
    for host_port, web in _web_entries(config):
        if host_port.lower() != wanted:
            continue
        handlers: Any = web.get("Handlers") if isinstance(web, dict) else None
        if not isinstance(handlers, dict):
            raise ValueError(f"{wanted} has no Handlers object")
        if "/" not in handlers:
            return "other", "no handler for the path /"
        root: Any = handlers["/"]
        if not isinstance(root, dict):
            raise ValueError("the handler of the path / is not an object")
        handler: dict[Any, Any] = root  # pyright: ignore[reportUnknownVariableType]
        unknown = [key for key in handler if key not in HANDLER_KEYS]
        if unknown:
            raise ValueError(f"the handler of the path / has the key {unknown[0]!r}")
        for key in SERVE_ORDER:
            if key in handler and not isinstance(handler[key], str):
                raise ValueError(f"the {key} of the path / is not a string")
        caps: Any = handler.get("AcceptAppCaps", [])
        if not isinstance(caps, list) or not all(
            isinstance(one, str)
            for one in caps  # pyright: ignore[reportUnknownVariableType]
        ):
            raise ValueError("the AcceptAppCaps of the path / is not a string list")
        for key in SERVE_ORDER[:-1]:
            if handler.get(key):
                return "other", f"Tailscale serves the {key} of the path /, not a proxy"
        proxy: str = handler.get("Proxy", "")
        if not proxy:
            raise ValueError("the handler of the path / has no Proxy address")
        return "proxy", proxy
    return "none", None


def _tailscale_serve(tools: Tools, passkey: PasskeySettings) -> Check:
    name = "Tailscale Serve"
    rp_id, port = passkey.rp_id, passkey.port
    page = f"https://{rp_id}"
    hint = (
        f"Run: tailscale serve --bg --https={HTTPS_PORT} http://{BIND}:{port} "
        "(darzi does not change Tailscale)."
    )
    program = tools.find_tailscale()
    if program is None:
        return Check(name, WARN, f"not checked: no Tailscale program found. {hint}")
    try:
        code, out, err = tools.run(
            [str(program), "serve", "status", "--json"], PROGRAM_TIMEOUT
        )
    except ProgramFailed as exc:
        return Check(name, WARN, f"not checked: {exc}")
    if code != 0:
        reason = (err.strip().splitlines() or [f"exit code {code}"])[-1]
        return Check(name, WARN, f"not checked: tailscale serve status: {reason}")
    try:
        kind, found = serve_forward(json.loads(out or "{}"), rp_id)
    except (ValueError, RecursionError) as exc:
        return Check(
            name, WARN, f"not checked: doctor cannot tell the status shape ({exc})"
        )
    if kind == "none":
        return Check(name, WARN, f"Tailscale Serve does not forward {page}. {hint}")
    if kind == "other" or found is None:
        return Check(
            name, FAIL, f"{page} does not forward to {BIND}:{port}: {found}. {hint}"
        )
    status, detail = proxy_verdict(found, port)
    if status == OK:
        return Check(name, OK, f"{page} {detail}")
    if status == WARN:
        return Check(name, WARN, f"not checked: {detail}. {hint}")
    return Check(name, FAIL, f"{page} {detail}. {hint}")


def _manifest(path: Path) -> dict[str, Any] | None:
    """Return a manifest as a dict, or None (a link, too large, not valid)."""
    try:
        if stat.S_ISLNK(os.lstat(path).st_mode) or not is_file(path):
            return None
        with path.open("rb") as f:
            data = f.read(MAX_MANIFEST_BYTES + 1)
        if len(data) > MAX_MANIFEST_BYTES:
            return None
        value: Any = json.loads(data.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


# --- The renderer ----------------------------------------------------------------


def _renderer_settings(state: _State, tools: Tools) -> Check:
    name = "renderer settings"
    try:
        state.renderer = resume_matcher.check_settings(state.repo, state.config.render)
    except InputError as exc:
        return Check(name, FAIL, str(exc))
    return Check(name, OK, f"Resume Matcher at {state.renderer.path}")


def _pin(state: _State) -> str | None:
    render = state.config.render
    return render.resume_matcher.commit if render is not None else None


def _renderer_commit(state: _State, tools: Tools) -> Check:
    name = "renderer commit"
    if state.renderer is None:
        return Check(name, WARN, "not checked: the renderer settings are not valid")
    commit = resume_matcher.clone_commit(state.renderer.path)
    pin = _pin(state)
    if commit is None:
        return Check(
            name, FAIL, f"cannot read the commit of the clone {state.renderer.path}"
        )
    if pin is None:
        return Check(
            name,
            WARN,
            f"the clone is at {commit[:12]}. Set [render.resume_matcher] commit.",
        )
    if not PIN.fullmatch(pin):
        return Check(name, FAIL, "the facts.toml commit must be 7 or more hex digits")
    if not commit.startswith(pin):
        return Check(
            name,
            FAIL,
            f"the clone is at {commit[:12]}, facts.toml pins {pin}. "
            "Check out the pinned commit.",
        )
    return Check(name, OK, f"the clone is at the pinned commit {pin}")


def _version(tag: str) -> tuple[int, int, int]:
    found = SEMVER.fullmatch(tag)
    if found is None:
        return (-1, -1, -1)
    return (int(found.group(1)), int(found.group(2)), int(found.group(3)))


def newest_tag(names: Iterable[str]) -> str | None:
    """Return the newest semantic-version tag (vX.Y.Z or X.Y.Z), or None."""
    tags = [n for n in names if SEMVER.fullmatch(n)]
    return max(tags, key=_version) if tags else None


class _TooLarge(Exception):
    pass


def _client(tools: Tools, timeout: httpx.Timeout) -> httpx.Client:
    """Return a client with no proxy settings, no redirects and no cookie."""
    return httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": USER_AGENT},
        transport=tools.transport,
    )


def _get(client: httpx.Client, url: str, limit: int) -> tuple[int, bytes]:
    """GET `url` and return the status and at most `limit` bytes of the body."""
    with client.stream("GET", url) as response:
        body = bytearray()
        for chunk in response.iter_bytes():
            body += chunk
            if len(body) > limit:
                raise _TooLarge(f"the answer is larger than {limit} bytes")
        return response.status_code, bytes(body)


def _tag_list(body: bytes) -> dict[str, str]:
    """Return {tag name: commit} from the GitHub tag list, or raise ValueError."""
    value: Any = json.loads(body.decode("utf-8"))
    if not isinstance(value, list):
        raise ValueError("the tag list is not a JSON list")
    tags: dict[str, str] = {}
    for item in value:
        if not isinstance(item, dict):
            continue
        tag: Any = item.get("name")
        commit: Any = item.get("commit")
        sha: Any = commit.get("sha") if isinstance(commit, dict) else None
        if isinstance(tag, str) and isinstance(sha, str) and FULL_COMMIT.fullmatch(sha):
            tags[tag] = sha
    return tags


def _release(state: _State, tools: Tools, offline: bool) -> Check:
    name = "release tags"
    if offline:
        return Check(name, WARN, "not checked: --offline")
    pin = _pin(state)
    if pin is None or not PIN.fullmatch(pin):
        return Check(name, WARN, "not checked: facts.toml pins no commit")
    try:
        with _client(tools, RELEASE_TIMEOUT) as client:
            status, body = _get(client, RELEASE_URL, MAX_TAGS_BYTES)
        if status != 200:
            return Check(name, WARN, f"not checked: GitHub gave HTTP {status}")
        tags = _tag_list(body)
    except (httpx.HTTPError, _TooLarge, ValueError, RecursionError) as exc:
        return Check(name, WARN, f"not checked: {type(exc).__name__}: {exc}")
    newest = newest_tag(tags)
    if newest is None:
        return Check(name, WARN, "not checked: GitHub lists no release tag")
    sha = tags[newest]
    if sha.startswith(pin):
        return Check(name, OK, f"the pin {pin} is the newest release {newest}")
    return Check(
        name,
        WARN,
        f"the newest release is {newest} ({sha[:7]}), not the pin {pin}. "
        f"Read the release notes of {newest} before you change the pin.",
    )


def _renderer_records(state: _State, tools: Tools) -> Check:
    name = "renderer records"
    config = state.renderer
    if config is None:
        return Check(name, WARN, "not checked: the renderer settings are not valid")
    if not is_dir(config.data_dir):
        return Check(
            name, OK, f"{config.data_dir} does not exist yet; the first render makes it"
        )
    if not is_file(config.data_dir / RM_DATABASE):
        # The CLI would make the database file. `doctor` writes nothing.
        return Check(
            name,
            OK,
            f"{config.data_dir} holds no {RM_DATABASE} yet; the first render makes it",
        )
    renderer = ResumeMatcher(config, runner=_list_runner(tools))
    try:
        scratch = renderer.scratch_id()
    except InputError as exc:
        return Check(name, FAIL, str(exc))
    except RecursionError:
        return Check(
            name,
            FAIL,
            "resume-matcher list_resumes gave JSON that is nested too deeply.",
        )
    if scratch is None:
        return Check(name, OK, "the data folder holds no record")
    return Check(name, OK, "the data folder holds only the darzi scratch record")


def _list_runner(tools: Tools) -> resume_matcher.Runner:
    """Return a runner for the Resume Matcher CLI that runs only `list_resumes`.

    The adapter gives the JSON arguments on stdin (the last argument is "-").
    This runner gives them as the last argument, so that stdin can be the null
    device. Each other tool is refused, so `doctor` writes no record.
    """

    def run(cmd: Sequence[str], stdin: str) -> tuple[int, str, str]:
        argv = list(cmd)
        if len(argv) < 2 or argv[-2] != "list_resumes" or argv[-1] != "-":
            raise resume_matcher.RenderError("facts doctor runs only list_resumes.")
        try:
            return tools.run([*argv[:-1], stdin], float(resume_matcher.TIMEOUT_SECONDS))
        except ProgramFailed as exc:
            raise resume_matcher.RenderError(str(exc)) from exc

    return run


def _loopback_only(host: str, tools: Tools) -> str:
    """Return "" when each address of `host` is a loopback address, else why not."""
    try:
        addresses = tools.resolver(host)
    except (OSError, UnicodeError) as exc:
        return f"cannot resolve {host}: {exc}"
    if not addresses:
        return f"{host} has no address"
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
        except ValueError:
            return f"{host} has the address {address!r}, which is not an IP address"
        if not ip.is_loopback:
            return f"{host} resolves to {address}, which is not a loopback address"
    return ""


def _health(state: _State, tools: Tools, label: str, key: str) -> Check:
    name = f"renderer {label}"
    config = state.renderer
    if config is None:
        return Check(name, WARN, "not checked: the renderer settings are not valid")
    value: str = getattr(config, key)
    try:
        url = resume_matcher.loopback_url(key, value)
    except InputError as exc:
        return Check(name, FAIL, str(exc))
    host = urlsplit(url).hostname or ""
    problem = _loopback_only(host, tools)
    if problem:
        return Check(name, FAIL, f"not requested: {problem}")
    target = url + HEALTH_PATH
    try:
        with _client(tools, HEALTH_TIMEOUT) as client:
            status, body = _get(client, target, MAX_HEALTH_BYTES)
    except (httpx.HTTPError, _TooLarge) as exc:
        return Check(
            name,
            FAIL,
            f"no answer from {target} ({type(exc).__name__}). Start Resume Matcher.",
        )
    if status != 200 or b"healthy" not in body:
        return Check(name, FAIL, f"{target} gave HTTP {status} and no healthy status")
    return Check(name, OK, f"{target} is healthy")


# --- LibreOffice and the form ---------------------------------------------------


def _libreoffice(state: _State, tools: Tools) -> Check:
    found = tools.find_soffice()
    if found is None:
        return Check("LibreOffice", FAIL, pages.INSTALL_HINT)
    return Check("LibreOffice", OK, str(found))


def _form(state: _State, tools: Tools) -> Check:
    form = state.config.form
    if form is None:
        return Check(
            "form settings",
            FAIL,
            "facts.toml has no [form] table, and fill-plan refuses that. Add "
            "[form] with a blocked_hosts list.",
        )
    if not form.blocked_hosts:
        return Check("form settings", WARN, "[form] blocked_hosts is empty")
    return Check("form settings", OK, f"{len(form.blocked_hosts)} blocked host(s)")
