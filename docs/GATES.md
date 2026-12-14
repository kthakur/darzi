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

- Require a pull request before merging
- Require the status checks `check` and `check-py314`
- Require review from Code Owners (for protected and sensitive paths)
- Do not allow bypassing the above settings
- Block force pushes

Check (read only): `gh api repos/{owner}/{repo}/branches/main/protection`

State on 2026-12-12: the required check is `check` only; no pull request rule;
the rules apply to administrators; force pushes are blocked.

## Permission setup

Not decided yet (Phase 3). Record here what the owner approved:

- Sandbox: on / off. Auto-allow: on / off.
- Network hosts:
- Extra write folders:
- excludedCommands:
- Allow rules added:
- Ask rules removed (the gate covers them):

The deny rule for the private data root in `.claude/settings.local.json` stays.

## Local gate config

See `.swarm/config`. Test after each change: an edit to `AGENTS.md` must give a
permission prompt, and `git push --force` must be denied.
