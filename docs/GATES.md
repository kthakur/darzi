# GATES.md

Two layers:

- **Remote gates (CI and branch protection).** These are the real gates. They
  run on each pull request. Branch protection makes them required.
- **Local gates.** These stop an agent before it acts. They are a second layer,
  not a replacement. There are two: the swarm-manager hook (merges, force
  pushes, protected and sensitive paths) and the owner's pre-push privacy scan.

## Rule for each gate

A gate that cannot run must fail. It must never pass. Each CI job:

- runs its tool through `uv run`, which exits non-zero when the tool is missing;
- never uses `continue-on-error: true`, and never `|| true` on the check.

## CI triggers

Each gate job runs on a push to `item/**`, on a push to `integration/**`, on
each pull request, on a push to `main` and on a tag `v*`. A ticket branch must
be green before the merger merges it.

CI runs on GitHub-hosted runners only. Never connect a self-hosted runner.

## Gate table

Each CI job name below is a `required_check=` line in `.swarm/config`.
`ci-evidence.sh <sha>` accepts a commit only when all of them are green on it.

| Gate | What it checks | CI job (required check) | Fails when the tool is missing? | Proven red |
|---|---|---|---|---|
| lint | `uv run ruff check`, `uv run ruff format --check` | `check` | yes | 2026-12-13: `check` failed at `ruff check`; in a second proof, at `ruff format --check` |
| types | `uv run pyright`, strict mode | `check` | yes | 2026-12-13: `check` failed at `pyright` |
| tests | `uv run pytest` on Python 3.12 | `check` | yes | 2026-12-13: both jobs failed at `pytest`, only the proof test |
| generic privacy gate | `tests/test_privacy_gate.py`: no email address outside `example.com` and `example.org`, no phone number outside 555-0100 to 555-0199, in `src/`, `tests/`, `docs/`, `scripts/` | `check` (part of pytest) | yes | 2026-12-13: both jobs failed at `pytest`, only `test_privacy_gate` |
| tests on 3.14 | `uv run pytest` on Python 3.14 | `check-py314` | yes | 2026-12-13: `check-py314` failed at `pytest`; `check` stayed green |

Each proof was a `gate-proof/<gate>` branch from `main` with one commit that
broke only that gate. Each run failed at the expected job and step. The
branches were deleted and never merged. The CI run IDs are in the manager's
local ledger, not here.

## Local privacy gate (the owner's computer only)

`scripts/pre-push` runs `scripts/privacy_scan.py` before each push. The scan
reads the real data root and stops a push that holds a private term. An agent
never reads the data root, the term list or `.git/hooks/pre-push`, and never
changes them. A finding gives the commit, the file and the line, never the
term. If the scan stops a push, stop and tell the owner. Nobody changes text
to find the term. Never push with `--no-verify`.

This gate does not run in CI, because CI must not hold the data root.

When the scan has a text mode (`--text`), each issue body, pull request body
and comment is written to a file, scanned, and posted only on exit 0.

## Branch protection on main (the owner sets this)

- Require a pull request before merging, with 0 approvals
- Require the status checks `check` and `check-py314`
- Do not allow bypassing the above settings
- Block force pushes

Review from Code Owners stays off. The owner is the only code owner, and
GitHub does not let an author approve their own pull request. The owner's
check is the merge prompt of the swarm gate (`merge_approval=ask`).

Check (read only): `gh api repos/{owner}/{repo}/branches/main/protection`

State on 2026-12-14 (read back): required checks `check` and `check-py314`;
pull request required, 0 approvals; code-owner review off; the rules apply to
administrators; force pushes are blocked.

## Permission setup

Changed by the owner on 2026-12-15 (the first setup, 2026-12-14, had the
sandbox off). All of it is in `.claude/settings.local.json`:

- Sandbox: on, with auto-allow. A command that runs in the sandbox needs no
  permission prompt. A command that the sandbox blocks may run outside it
  only through the normal permission prompt.
- Network hosts: `github.com`, `api.github.com`, `*.githubusercontent.com`,
  `pypi.org`, `files.pythonhosted.org`. Local port binding is allowed.
- Extra write folders: the uv, pyright and ruff caches.
- excludedCommands (run outside the sandbox, still under the allow rules):
  `gh`, `git push`, `git fetch`, `git ls-remote`, `git pull`,
  `git worktree`, `git -C`, `git commit`, `git branch`, `git switch`,
  `git merge`, `codex`, and the swarm-manager scripts. In the sandbox,
  `.git/config` and `.git/worktrees` are read-only, so these git commands
  fail there halfway.
- Allow rules: routine read and build commands (`uv run`, `gh run`, `gh pr
  view`, `git status`, `git log` and others). None of them merges or changes
  settings. Ask rules removed: none.

Known limits of the sandbox:

- The tests that bind a local port (approval server, approval lock, doctor,
  pages) fail in the sandbox with "Operation not permitted". Run the full
  suite outside the sandbox before a push.
- The privacy scan reads its term list in the private data root, which the
  sandbox hides. Run `scripts/privacy_scan.py` (and so `git push`, through the
  pre-push hook) outside the sandbox. The agent still never reads the data
  root itself.

The deny rule for the private data root in `.claude/settings.local.json` stays.
A routine command that fails only in the sandbox goes into `excludedCommands`
and the allow list, with the owner's approval.

## Verifier

`verifier=claude` in `.swarm/config` (owner, 2026-12-14). Codex in its
`workspace-write` sandbox cannot run the suite: `uv run` cannot write the uv
cache, and the direct run gave 13 failures and 265 errors that pass outside
the sandbox. Codex would only report `blocked`. Codex gets no wider access,
because it could then reach GitHub.

## Local gate config

See `.swarm/config`. Test after each change: an edit to `AGENTS.md` must give a
permission prompt, and `git push --force` must be denied.
