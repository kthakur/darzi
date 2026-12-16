# Darzi: specification for the rebuild

Version 0.3, 2026-11-15. This file is public. It contains no personal data.

Darzi ("tailor") turns one job post into a checked, approved résumé and cover
letter, and then prepares the application form. A coding agent does the writing.
Darzi does the checks. The owner approves and submits.

This repo is a rebuild. The working code exists in a private repo. The work here
is to port that code, not to design it again.

## 0. What the owner sees

The owner sends a job link to an agent: from a phone, from a web chat or from a
terminal. The agent does these steps and reports after each one:

1. It gets the job post and saves it.
2. It compares the post with the owner's facts and gives a rating: green,
   yellow or red, with the reasons.
3. It writes a tailored résumé and a cover letter. The checks must pass.
4. Then one of two paths:
   - **Desktop path.** The owner approves with a signature. The agent makes the
     final files, fills the employer's form in the owner's browser, and stops
     before Submit. The owner submits.
   - **Hand-over path.** The owner is not at the desktop. The agent makes the
     files with no signature and gives them to the owner. The owner applies by
     hand.

Darzi is the engine for these steps. The front door (the chat on the phone, the
web chat, the terminal) is the agent product, not code in this repo. Section 13
has the details.

## 1. Fixed constraints

| ID | Constraint |
|---|---|
| C-1 | No personal data in this repo. Code and synthetic test data only. |
| C-2 | The coding agent does all LLM reasoning. The tools are deterministic. No tool calls an LLM. |
| C-3 | Only the owner can approve a résumé or submit an application. No agent has a path to a signed approval. The agent can put files into a form only after a signed approval. |
| C-4 | Free and open-source dependencies only. Prefer a maintained community project to own code. |
| C-5 | Each gate is in code (a `facts` command), not only in a prompt or a workflow file. |
| C-6 | The workflow works with each coding agent that can run shell commands. |

## 2. System context

```text
owner: job post --> agent runs `facts` commands ... owner approves and signs ... owner clicks Submit

data root (private repo)          darzi (this repo)              renderer (sidecar)
  master.yaml, rules.yaml    -->  facts/   validate, export, check
  selections/                     runs/    approve, finalize, form   -->  Resume Matcher,
  applications/<run>/        <--  render/  Word file, PDF adapter        pinned, render only
  answers.yaml, facts.toml        sourcing/ fetch (more later)
```

- The data root is a second, private repo. It depends on this repo at a tag.
  This repo never depends on the data root.
- The agent works in the data root. It installs `darzi` as a dependency and runs
  `uv run facts ...`.
- Resume Matcher (github.com/srbhr/Resume-Matcher, Apache-2.0) has one job: it
  renders the PDF from a template. It is not a store, a checker or a tracker.

## 3. Source material

The owner prepares a read-only snapshot before the first session. It is a folder
named `darzi-sources/`, outside this repo. The owner's start guide (not in this repo)
has the script. The snapshot has three parts:

| Folder | Content | Use |
|---|---|---|
| `darzi-sources/resume-facts/` | `src/resume_facts/` (21 modules), `tests/*.py`, `schema/`, `docs/workflows/apply.md`, `pyproject.toml`, `answers.example.yaml` | The base. Port this code. |
| `darzi-sources/darzi-e1/` | `darzi/server/fetch.py`, `darzi/server/approval.py`, `darzi/models.py`, their tests | Three modules from the old Darzi. |
| the Resume Matcher clone | The upstream repo at the pinned commit | Read to write the adapter. Never change it. |

The snapshot has no fact file, no run folder and no test fixture file. Two
warnings:

- The source tests use the owner's real contact data and real entry ids. Do not
  copy them. Write the same test with synthetic data (section 10).
- Messages and docstrings in the source name the owner and one private term.
  Replace them with "the owner" and with data from `facts.toml`.
- Four `description` texts in `schema/master.schema.json` name real things.
  Write them again in generic words (work item W-1). The same applies to the
  `description` of `schema/answers.schema.json`. Descriptions that point to
  the old `SRS.md` or `AGENTS.md` lose the pointer and keep the meaning. Each
  `$id` is the bare file name.

## 4. Layout

```text
src/darzi/
  facts/       repo.py, validate.py, rules.py, patterns.py, public.py, selection.py,
               export.py, check.py, check_meta.py, check_provenance.py, check_structure.py,
               fit.py
  runs/        runs.py, signing.py, approve.py, finalize.py, roundtrip.py, form.py, status.py
  render/      port.py, word.py, pages.py, resume_matcher.py
  sourcing/    fetch.py, model.py
  schemas/     master, rules, selection, answers, requirements (*.schema.json, package data)
  workflows/   apply.md
  config.py    reads facts.toml
  doctor.py
  cli.py       console script `facts`
tests/
  data/        the synthetic data root
scripts/
  privacy_scan.py, pre-push
docs/SPEC.md
AGENTS.md
```

Module map (source file to new file):

| Source (`darzi-sources/resume-facts/src/resume_facts/`) | New (`src/darzi/`) | Change |
|---|---|---|
| `repo.py` | `facts/repo.py` | Schemas load from package data, not from the data root. |
| `validate.py`, `rules.py`, `patterns.py`, `public.py`, `export.py` | `facts/` | None |
| `selection.py` | `facts/selection.py` | `is_approved()` uses the signed approval (section 7). |
| `check.py`, `check_meta.py`, `check_provenance.py`, `check_structure.py` | `facts/` | None. Do not change a rule. |
| `runs.py` | `runs/runs.py` | `run.yaml` has no `resume_matcher` block. `new-run` accepts `--url`. |
| `approve.py` | `runs/approve.py`, `runs/signing.py` | Signed approval. No write to the selection YAML. Remove `ruamel-yaml`. |
| `finalize.py` | `runs/finalize.py` | Uses the renderer interface and the round-trip check. |
| `form.py` | `runs/form.py` | `mark_submitted()` writes `run.yaml` only. No tracker. |
| `word.py`, `pages.py` | `render/` | `word.py` writes fixed timestamps (section 9). No other change. |
| `resume_matcher.py` | `render/resume_matcher.py` | Becomes the adapter. `facts rm` goes away. |
| `doctor.py` | `doctor.py` | Checks the renderer, LibreOffice and the signer. |
| `cli.py` | `cli.py` | Commands of section 6. |
| old Darzi `server/fetch.py`, `models.py` | `sourcing/fetch.py`, `sourcing/model.py` | Remove the MCP handler shape. Keep the SSRF guard and the tests. |
| old Darzi `server/approval.py` | (design only) | Use its claim format and its verify order. Do not use HMAC (section 7). |

## 5. The data root

`facts/repo.py` finds the data root: the nearest folder at or above the current
folder that has `master.yaml`. Each command also accepts `--repo PATH`.

| Path | Content | Written by |
|---|---|---|
| `master.yaml` | The fact database | The owner |
| `rules.yaml` | The rules as data | The owner |
| `questions.md` | Open and resolved questions | The owner, the agent |
| `selections/<type>.yaml` | Fact ids and layout for one job type | The agent drafts, the owner approves |
| `selections/<type>.approval.json`, `.sig` | Signed approval of a selection | `facts approve` |
| `applications/<run>/` | One folder for each application (section 8) | `facts`, the agent |
| `answers.yaml` | Standard form answers. Not in git. | The owner |
| `facts.toml` | Settings | The owner |
| `allowed_signers` | The owner's public signing key | The owner |

`exclude_from` in `master.yaml` (roles, projects, bullets) lists where an item
must not go. A job type (such as `corporate-tech`) leaves the item out of the
résumés of that type (R-11). `all` leaves it out of each output, also the public
copy. `portfolio` leaves it out only of `facts public --portfolio`, the copy for
a portfolio site; the item stays in the public copy, so `facts export`,
`facts fit` and the checks can still use it on a résumé.

`facts.toml`:

```toml
[owner]
name = "Test Person"                 # used in messages

[approval]
signer = "owner"                     # identity in allowed_signers
namespace = "darzi-approval"
allowed_signers = "allowed_signers"  # relative to the data root
key = "~/.ssh/darzi_approval"        # private key; outside each repo

[render]
adapter = "resume-matcher"

[render.resume_matcher]
path = "../Resume-Matcher"
commit = "950b700"
data_dir = ".rm-data"
frontend_url = "http://localhost:3000"
backend_url = "http://127.0.0.1:8000"
node = "24.22.1"                     # used only by the start script in the data root

[form]
blocked_hosts = ["linkedin.com", "indeed.com"]

[fit]
green = 0.7                          # coverage at or above this value is green
yellow = 0.4                         # at or above this value is yellow; below is red

[handover]
copy_to = ""                         # optional folder that syncs to the phone
```

`[handover] copy_to`: only `facts finalize RUN --handover` uses it. An empty
text means no copy. A relative path is relative to the data root; `~/` is the
home folder of the user in the system user database, not `HOME`. The folder
must exist (darzi does not make it), must be a writable folder, and its real
path must be outside the data root (and the data root not inside it); else the
command gives exit code 2 before it builds anything. After the commit, darzi
copies only the output files that the manifest lists, each tested against its
manifest hash, to `<copy_to>/<run folder name>/` (a temporary file, then a
rename). The run sub-folder and its files must not be symbolic links. A file of
the same name is replaced; other files stay. darzi never reads the copy. If the
copy fails, the run stays finalized, the files are in `RUN/out/`, and the exit
code is 1. The signed `facts finalize RUN` makes no copy.

## 6. Commands

All commands accept `--repo PATH` and `--json`, except the `facts evidence`
commands: of these, only `facts evidence search` accepts `--json`. JSON output
has `"schema_version"`. Exit codes: 0 = no errors, 1 = errors found, 2 = invalid
input. A `rules.yaml` or a `base.map.json` that lacks a key that a rule of the
command can read is invalid input: the command tests the keys before it runs the
rules, prints a short message that names the key, and gives exit code 2. No
command sends data outside the machine, except `new-run --url` (one
fetch) and `doctor` (a release-tag lookup).
`facts passkey enroll` and the approval server of `facts approve --request`
listen on `127.0.0.1` only, at the port of `[approval.passkey]`; Tailscale
Serve on the owner's private network forwards `https://<rp_id>` to it, so the
owner's phone can open its page. The approve page is one static file of the
package with inline JavaScript and no external URL. It shows, for each target,
company and role from `run.yaml` (marked "not signed"), the review text, the
first 12 characters of the content hash and the rule "Approve on the phone
only".
`doctor` also makes one local check: one GET to the health address of the
Resume Matcher backend and one to its frontend, only after the loopback guard
passes and the host name resolves to loopback addresses only.
`new-run --url` makes one GET
request and follows at most 5 redirects; at each hop, it refuses a URL that is
not http or https and each address that is not a public internet address.
At each hop, the fetch looks up the host name one time and connects only to an
address that the guard tested; the TLS check and the `Host` header use the host
name. The page can be at most 5 MiB, both as it arrives and after the fetch
unpacks it; the fetch accepts no compression or one layer of gzip (also
named x-gzip) or deflate, and refuses each other compression.

| Command | Does | Source |
|---|---|---|
| `facts validate` | Checks `master.yaml` and `rules.yaml` | Port |
| `facts public [--portfolio]` | Prints the public copy of the facts as JSON. With `--portfolio`, leaves out each role, project and bullet with `portfolio` in `exclude_from` (section 5). Both refuse (exit code 1) when the scan finds private data in the public copy. | Port, plus `--portfolio` |
| `facts query --tags a,b [--text t]` | Finds public bullets | Port |
| `facts check SELECTION` or `RUN` | Runs the rules. For a run, writes `check.json`. | Port |
| `facts export SELECTION --run RUN` | Writes `base.json` and `base.map.json`. Refuses a selection with no valid approval. | Port |
| `facts new-run --company X --role Y (--job FILE or - or --url URL)` | Makes the run folder. Writes `job.md` first. | Port, plus `--url` |
| `facts fit RUN` | Reads `requirements.json`, checks it, and writes `fit.json` with the rating (section 14) | New |
| `facts render RUN --draft` | Renders `tailored.json` to a temporary PDF and prints the page count. Writes nothing in the run folder. | New |
| `facts approve SELECTION` or `RUN` | Runs the checks, shows the full text, asks for yes, signs. Owner only. | Changed |
| `facts approve --request PATH [PATH ...]` | Needs no terminal. Refuses without `[approval.passkey]`, a `credential_id` and one passkey key of the signer in `allowed_signers`. Sends only the target paths to the approval server (a background process; it starts one when none runs). The server runs the checks of `facts approve` for each target, makes no request when one target fails, and keeps the request in memory for 30 minutes. Prints one link, `https://<rp_id>/approve/<id>`. Only the owner's passkey, with user verification, signs. The server stops when no request is open for 30 minutes. `facts passkey enroll` refuses while it runs. | New (W-17.4) |
| `facts passkey enroll [--test]` | Owner only, at a terminal. Serves the enroll page and prints the `allowed_signers` line, the fingerprint and the credential id of the new passkey. With `--test`, the owner signs a synthetic test record on the phone, and darzi verifies it with `allowed_signers`. Writes no file in the data root. | New (W-17.3) |
| `facts finalize RUN` | Verifies the approval, makes the PDF and Word files, runs the round-trip check, writes `manifest.json`. Refuses a submitted run. | Changed |
| `facts finalize RUN --handover` | The same, with no approval. `facts check` must have no errors. The manifest says `"signed": false`. | New |
| `facts answers` | Checks `answers.yaml` | Port |
| `facts fill-plan RUN` | Prints the only data that a form fill can use. Verifies the approval and the file hashes. Refuses a manifest with `"signed": false`. It prints only when each check passes, in this order: the run is a real `applications/<run>` folder of this data root with no link, the run lock is free, and the status is `finalized`; the signature approves `tailored.json` and the cover letter as read; the manifest says `"signed": true` and names this run, this content hash and this signer key; `out/` holds exactly the files that `finalize` writes, with the manifest hashes; the Word files built again are byte-equal and the round-trip check passes again; `answers.yaml` has no error; and `run.yaml` has an http or https `apply_url` whose host is not in `[form] blocked_hosts` (a missing `[form]` table is invalid input). | Port |
| `facts submitted RUN` | Sets the status and the date in `run.yaml` | Changed |
| `facts status` | Lists all runs: date, company, role, type, status | New |
| `facts doctor` | Checks the renderer, LibreOffice, the signer key and its fingerprint, and the OpenSSH version; with `[approval.passkey]` also the passkey settings, the passkey port and Tailscale Serve (see "The passkey path") | Changed |
| `facts workflow apply` | Prints `workflows/apply.md` | New |
| `facts evidence index SOURCE_ID` | Runs the reader for the `kind` of that source, then replaces the rows of that source in the evidence index. Prints the counts: indexed, held, metadata, dropped, errors. Exit code 1 when errors > 0. | New (E-6, section 16) |
| `facts evidence held [--source ID]` | Groups the `held` rows by source and rule. For each group, prints the count, the first and last date, and up to 5 example titles, each with its `ref`. | New (E-6, section 16) |
| `facts evidence decide SOURCE_ID RULE ACTION [--ref REF]` | Records one owner decision in `evidence-decisions.yaml`. ACTION is `read`, `metadata` or `drop`. Exit code 2 for an unknown source, rule or action. | New (E-6, section 16) |
| `facts evidence search QUERY [--source ID] [--from YYYY-MM] [--to YYYY-MM] [--status S] [--limit N] [--json]` | Searches the evidence index (read only). Prints date, source, title, people, `ref` and the first 200 characters of text. It never returns a `held` row, so `--status held` returns no rows; `facts evidence held` lists the held items. | New (E-6, section 16) |
| `facts evidence check PAGE.md` | Checks the tags of one record page against the evidence index (read only) and the data root. | New (E-6, section 16) |
| `facts commit-run RUN [-m MSG]` | Makes one git commit on the current branch that holds only the files of `RUN`. Refuses (exit code 2, no commit, no change to the git index) a data root that is not the top folder of a git work tree, a run folder that is not a real `applications/<run>` folder with no link, a held run lock, a merge, rebase, cherry-pick or revert in progress, a staged or changed tracked path outside `RUN` (both names of a rename count), and each path named `answers.yaml`. W-16: an unstaged change in another run folder (`applications/<other>/`) is permitted and stays in the work tree, so a batch of runs commits one run at a time; a path staged in the index outside `RUN` is still refused, also in another run folder. Exit code 1 and no commit for an error of `facts validate`, or, when `manifest.json` exists, a file whose hash is not its manifest hash or another entry in `out/`. No change in `RUN`: exit code 0 and no commit. It does not push, does not open a pull request and does not change the branch. | New (W-15) |

Removed: `facts rm`. Not in this build: `facts next`, `facts suggest`.

## 7. Approval

The source has two weak points. `facts approve` only tests that stdin is a
terminal, and a pseudo-terminal passes that test. The approval file holds a
plain hash, so a process can write it. This build closes both.

Rules:

- `facts approve` runs the same checks and shows the same review text as the
  source (`approve.py`: `selection_text()`, `run_text()`, `unreviewable()`,
  `safe()`). It still refuses when stdin is not a terminal.
- It writes an approval record and then signs it with the owner's private key.
- A shared secret is not permitted. The verifier runs in the agent's shell, so a
  process that can verify with a shared secret can also sign. Use a key pair.
- The signature tool is OpenSSH, which is on macOS and Linux:
  - Sign: `ssh-keygen -Y sign -f <key> -n <namespace> <record>` makes `<record>.sig`.
  - Verify: `ssh-keygen -Y verify -f <allowed_signers> -I <signer> -n <namespace> -s <record>.sig < <record>`.
  - These two commands were tested with OpenSSH 8.9 on Linux: a changed record
    and a key that is not in `allowed_signers` both fail. Confirm them on macOS.
- For the sign call, remove `SSH_AUTH_SOCK`, `SSH_ASKPASS` and
  `SSH_ASKPASS_REQUIRE` from the environment. Then only a passphrase typed at
  the terminal can open the key.
- The record is JSON:

```json
{"schema_version": 2, "kind": "run", "target": "<run folder name>",
 "date": "YYYY-MM-DD", "content_hash": "<sha256>", "signer": "owner"}
```

- For a run: `applications/<run>/approval.json` and `approval.json.sig`. The
  hash is `content_hash()` from `runs.py`, with no change.
- For a selection: `selections/<type>.approval.json` and `.sig`. The hash is
  `selection_hash()` from `selection.py`, with no change. The old `approval`
  block in the YAML is ignored.
- "Approved" means: the signature is valid, and the hash in the record equals
  the hash of the current content. `export`, `finalize` and `fill-plan` use the
  same function.
- An approval counts only for a run that is a direct part of `applications/`,
  or a selection that is a direct part of `selections/`, of the data root whose
  `facts.toml` and `allowed_signers` are used.
- `finalize` writes the signer's key fingerprint into `manifest.json`.
  `doctor` prints it.

### The passkey path (W-17)

The owner can also approve with a passkey on the phone, with Face ID, Touch
ID or the device passcode. The passphrase path above (`facts approve` at a
terminal) stays, with no change. Both paths write the same record and the same
`.sig` file, and `verify_approval()` decides for both. The design is
`docs/superpowers/specs/2026-12-05-passkey-approval-design.md`.

Settings. The table `[approval.passkey]` in `facts.toml` turns the path on:

```toml
[approval.passkey]
rp_id = "mac.example.ts.net"   # the HTTPS host name of the pages; the passkey is bound to it
port = 8765                    # 1024 to 65535; darzi listens on 127.0.0.1 only
credential_id = "..."          # base64url, as facts passkey enroll printed it
```

Without the table, the passkey path is off. The table accepts only these
three keys. `rp_id` is a lower-case host name with no scheme, port or path. No
environment variable and no flag replaces these settings.

Network:

- darzi listens on `127.0.0.1:<port>` only. The address is a constant, not a
  setting.
- The owner runs Tailscale Serve on the desktop. It gives the HTTPS name
  `rp_id` on port 443 and forwards it to `http://127.0.0.1:<port>`. Only the
  devices of the owner's tailnet can open it. darzi does not start or change
  Tailscale; `doctor` only reads its status.
- Each request must come from `127.0.0.1` with the `Host` header exactly
  `rp_id`. Each POST must also have the `Origin` header exactly
  `https://<rp_id>`, the type `application/json`, at most 64 KiB, and a JSON
  object with no duplicate key. A refusal is a fixed short text. Each page
  has a strict Content-Security-Policy with a new nonce. The server writes no
  log.

Enrollment (one time, the owner):

- `facts passkey enroll` refuses when stdin is not a terminal
  (`require_terminal()`, as `facts approve`). It also refuses while an
  approval server runs for the data root, because both use the port.
- It serves `https://<rp_id>/enroll` and prints that address and a one-time
  code of 6 digits. The page does not show the code: the owner types it on the
  phone, and the POST must carry it. A wrong code gets a refusal; after 5
  wrong codes the session ends and nothing is made. The command waits at most
  10 minutes.
- The page makes a passkey with ES256 only, `userVerification: "required"`
  and `residentKey: "required"`. darzi checks the response: the type
  `webauthn.create`, the challenge, the origin `https://<rp_id>`, no
  cross-origin frame, the rpIdHash of `rp_id`, the flags UP, UV and AT, the
  credential id, the algorithm ES256 and a P-256 public key.
- darzi prints one line for `allowed_signers`,
  `owner namespaces="darzi-approval" sk-ecdsa-sha2-nistp256@openssh.com <base64>`,
  whose application string is `rp_id`, with the fingerprint and the credential
  id. It writes no file. The owner adds the line next to the old key, in a
  reviewed change of the data root, and adds `credential_id` to
  `[approval.passkey]`. The old key stays, so the old approvals stay valid.
- `facts passkey enroll --test` (also at a terminal only) serves
  `https://<rp_id>/test`. The owner signs a synthetic record of the kind
  `passkey-test` on the phone. darzi verifies it with the real
  `allowed_signers`, the same `ssh-keygen` call and the same UV rule as
  `verify_approval()`. The test record approves nothing, and no file is
  written.

Request and approval:

- `facts approve --request PATH [PATH ...]` needs no terminal, so the agent can
  run it (section 6). It refuses without `[approval.passkey]`, without a
  `credential_id`, or without exactly one passkey key of the signer for
  `rp_id` in `allowed_signers`. It sends only the target paths to the approval
  server, through a Unix socket in a new private folder (mode 0700) of the
  system temporary folder, not through the TCP port. It starts the server
  when none runs.
- One server runs for each data root. It holds an exclusive `flock` on a lock
  file in the system temporary folder. A lock file that is not a regular file
  of the current user (a symbolic link, a named pipe), or that has more than
  one hard link, is refused.
- The server runs the checks of `facts approve` for each target and computes
  the content hash, the review text and the record bytes from the files. It
  never takes them from the command line or from the agent. If one target
  fails a check, it makes no request. A target that has a valid approval
  already is reported and left out; when each target has one, no link is
  made.
- A request has a random id of 128 bits and expires after 30 minutes. The
  expiry holds on the monotonic clock and on the wall clock: the first one to
  reach it ends the request, so a sleep of the computer cannot extend it.
  The command prints one link, `https://<rp_id>/approve/<id>`.
- The page shows each target: company and role from `run.yaml` (marked "not
  signed"), the review text, the first 12 characters of the content hash and
  one button. One tap gives one passkey prompt for one target, with
  `userVerification: "required"` and only the `credential_id` in
  `allowCredentials`. Each POST needs a page token of this request.
- Single use: the server marks a target as used before its checks, so a
  failed attempt also uses it. The owner then asks for a new link.
- Before it writes a file, the server checks: `rawId` is `credential_id`; the
  content hash, computed again from the files, equals the hash of the request
  (else "the run changed after the request; ask for a new link"); and the
  assertion: the type `webauthn.get`, the challenge is the SSHSIG "signed
  data" blob of the record (`"SSHSIG"`, the namespace, an empty reserved
  string, `"sha512"`, the SHA-512 of the record bytes), the origin is exactly
  `https://<rp_id>`, no cross-origin frame, `clientDataJSON` starts in the
  order that OpenSSH needs, the rpIdHash is the SHA-256 of `rp_id`, and the
  flags have UP and UV and not AT.
- Then darzi packs the assertion as an SSHSIG of the type
  `webauthn-sk-ecdsa-sha2-nistp256@openssh.com` and writes the pair with the
  steps of `record_and_sign()`: remove the old pair, write, run
  `verify_approval()`, and remove the pair if it fails.
- The server stops when no request was open for 30 minutes (on either clock),
  or when its lock file or its control socket is gone or replaced.

The UV rule. After `ssh-keygen` accepts a signature, `verify_approval()` reads
the signature type from the same bytes. For a security-key type (`sk-*` or
`webauthn-sk-*`), the flags byte must have UV (0x04); if not, the target is
not approved. No setting, environment variable or flag skips this rule.
`allowed_signers` cannot require user verification itself, so darzi checks
it. A signature from a key file has no flags byte and does not change.

OpenSSH. `ssh-keygen` verifies a `webauthn-sk` signature from OpenSSH 8.2.
With `[approval.passkey]`, `doctor` gives FAIL below 8.2. Below 9.5 it gives
WARN for each setup: these versions refuse an SSHSIG file with CRLF line ends,
and such an approval fails closed.

`doctor`, when `[approval.passkey]` is present:

- passkey settings: a `credential_id`, and exactly one passkey key of the
  signer for `rp_id` in `allowed_signers` (else FAIL); WARN (not checked) when
  `allowed_signers` cannot be read or `[approval]` has no namespace;
- passkey port: free, or used by the darzi approval server (OK); used by
  another program (WARN);
- Tailscale Serve (it runs `tailscale serve status --json`, a read only): OK
  when `https://<rp_id>` on port 443 forwards `/` to `127.0.0.1:<port>` or to
  the bare port; FAIL for each other place, also `localhost`, which can resolve
  to `::1`. FAIL also when the entry for `<rp_id>:443` has no handler for `/`,
  or when Tailscale serves a non-empty Text, Redirect or Path for `/`. WARN
  when there is no entry for `<rp_id>:443`, no Tailscale program, or doctor
  cannot tell the status shape or the proxy address. Doctor reads the
  foreground serve configs (`Foreground`) before the background config
  (`Web`), in the same order as Tailscale.
- `allowed_signers` lists each key of the signer with its fingerprint and marks
  the passkey. "signer history" accepts a run signed by any key of the signer.

The device rule (decided by the owner: approve on the phone only). The passkey
syncs through the platform keychain, so it is also on the desktop, and the
agent can control the desktop browser. There, it could start a passkey prompt
for any challenge, and the prompt shows only the site name. So the owner
approves on the phone only and cancels each passkey prompt for `rp_id` on the
desktop. The approve page and the test page state this rule. darzi cannot
enforce it: a signature from the desktop and one from the phone look the same.

The agent rule. The agent may run `facts approve --request` and send the
link. It never opens an approval link and never clicks in an approval page
(the apply workflow).

What the passkey path does not protect against:

- The page comes from the agent's machine. The agent runs as the same user as
  darzi. An agent that breaks the rules could change the page or darzi
  itself; this is also true for the terminal path. The content hash binds the
  signature to the files, but the owner sees what the page shows.
- The desktop browser: the device rule above is a rule for the owner, not a
  check in code.
- The trust limit stays: a process that can write `allowed_signers` and
  `facts.toml` can add its own key. `doctor` lists each key of the signer.
- Company and role on the page are not signed.
- One prompt for each target: five runs need five taps.

Windows: the passkey path is not available on Windows yet. The approval
server needs `fcntl` and a Unix socket. On Windows, the passphrase path is the
only path that signs.

The hand-over path has no signature, and that is on purpose:

- `facts finalize RUN --handover` makes the same files after the same checks.
  It writes `"signed": false` in `manifest.json`.
- These files are for the owner to use by hand. `facts fill-plan` refuses them,
  so the agent cannot put them into a form.
- If the owner signs later, a normal `facts finalize RUN` replaces the files and
  the manifest.
- A hand-over never replaces a signed result: `--handover` on a run whose
  `manifest.json` says `"signed": true`, or cannot be read, is refused.
- The hand-over path runs the refusals of the approval step (`unreviewable()`),
  then the R-1 contact and PV-3 privacy rules, with no change, on the fields
  that `facts check` does not read: `website` and `github` of a job or a
  project, `location` of a project or an education entry, and the display name
  of each section.

Tests make a key with no passphrase in a temporary folder and a temporary data
root. Production code has no environment variable or flag that replaces
`allowed_signers` or skips the signature.

Required negative tests: a hand-written record with no signature; a valid
signature for different content; a signature from a key that is not in
`allowed_signers`; a changed `tailored.json` after approval; `fill-plan` on a
hand-over manifest.

## 8. The run folder

`applications/<YYYY-MM-DD>-<company>-<role>/` is the only copy of an application.

| File | Content | Written by |
|---|---|---|
| `job.md` | The job post, written before each other file | `new-run` |
| `run.yaml` | company, role, created, type, selection_hash, status, print_settings, apply_url, submitted | `new-run`, the agent, `submitted` |
| `requirements.json` | The requirements of the job post, with the evidence for each (section 14) | The agent |
| `fit.json` | The rating and its reasons | `fit` |
| `base.json`, `base.map.json` | The exported base and the map from each entry to a fact id | `export` |
| `tailored.json` | The tailored résumé. The agent starts from a copy of `base.json`. | The agent |
| `cover_letter.md` | The cover letter | The agent |
| `check.json` | The last check report | `check` |
| `approval.json`, `.sig` | The signed approval | `approve` |
| `manifest.json` | Each output file with its hash and page count; `signed` (true or false); the approval hash and the signer fingerprint when signed; the renderer and its settings | `finalize` |
| `form_fill.md` | What the agent filled and what is empty | The agent |
| `out/` | PDF, Word résumé, Word cover letter | `finalize` |

- Status values: `new`, `finalized`, `submitted`.
- A data root in git commits a run folder with `facts commit-run RUN`, after
  `new-run`, after `finalize` and after `submitted`. The commit holds only the
  files of the run folder, `out/` included.
- `finalize` writes the status `finalized` in `run.yaml` after it writes `manifest.json`.
- The résumé JSON format does not change. It is the Resume Matcher `ResumeData`
  shape that `export.py` writes today. Keep the loader in `check.py`
  (`load_run()`) as it is.
- The agent changes only the order and the wording. `facts check` enforces this.

## 9. Rendering

`render/port.py` defines the interface:

```python
class Renderer(Protocol):
    def render(self, resume: dict, settings: dict, out: Path) -> RenderResult: ...
# RenderResult: pages, template, page_size
```

- `word.py` and `pages.py` keep their layout code. The Word file follows the
  print settings. LibreOffice counts its pages.
- A `.docx` file is a zip that stores a write time for each entry. After the
  save, write the zip again with one fixed date for each entry. Then two builds
  of the same content give the same bytes, and a new build can confirm a hash
  in `manifest.json`. The PDF from Resume Matcher cannot do this, because
  Chrome writes a creation date.
- `render/resume_matcher.py` is the only adapter in this build. It calls the
  Resume Matcher CLI as a subprocess with no shell, as the source does.
- The adapter must put the résumé into Resume Matcher to render it. Resume
  Matcher allows 5 master résumés. Use one scratch record and overwrite it for
  each render. Work item W-6 starts with a test of this.
- Guards keep the owner's own Resume Matcher data safe: `data_dir` is required
  and must not be inside the Resume Matcher folder, the data folder must hold
  no record other than the one scratch record, `frontend_url` and
  `backend_url` must be `http` on a loopback address, the CLI runs with an
  empty `DATABASE_URL` and with `uv run --no-sync`, and a lock file in the
  system temporary folder stops two renders at the same time.
- Resume Matcher can change the JSON when it stores it. So the adapter does not
  compare JSON. The round-trip check decides.

Round-trip check (`runs/roundtrip.py`), run by `finalize` on each output file:

- Extract the text (`pypdf` for PDF, `python-docx` for Word).
- Normalize: Unicode NFKC, soft hyphens removed, white space collapsed.
- The match also ignores letter case, accepts a word that is broken with a
  hyphen at a line end, accepts a date range and a link as approved or in the
  form that the template shows, and, in a PDF only, matches a bullet with HTML
  tags without the tags.
- Each approved text item must be in the extracted text: name, contact data,
  each title, organization and date, each bullet, each skill, the summary. For
  the cover letter file: each paragraph.
- The check also confirms each location, language, certification and award,
  the description of an education entry and the role in a project, because
  both renderers show them, and it confirms that the cover letter paragraphs
  are in the approved order.
- Inside one entry, the bullets must be in the approved order.
- The sections must be in the approved order (`sectionMeta`). This shows that
  the text reads in the visual order.
- A condensed entry shows one line and no bullets. Do not expect its bullets.
- A failure stops `finalize`. No manifest is written.

This check replaces the Resume Matcher parse score.

## 10. Tests and the privacy gates

- Tooling comes from the source `pyproject.toml`: uv, ruff (same rule set),
  pyright strict, pytest, line length 88.
- `tests/data/` is a synthetic data root: a person named "Test Person", employers
  such as "Acme", email addresses at `example.com`, phone numbers in the
  555-0100 range. Write `master.yaml`, `rules.yaml`, two selections,
  `answers.yaml` and `questions.md` from the schemas.
- Port each source test. Keep what it tests. Replace its data.
- Each rule R-1 to R-22 has one passing and one failing test.
- The rules and their `rules.yaml` keys. Each entry has this `id` and
  `severity`:

| Rule | `rules.yaml` keys | Severity |
|---|---|---|
| R-1 | `public_contact`, `private_contact_patterns` | error |
| R-2 | `years_patterns` | error |
| R-3 | `banned_words`, `banned_phrases` | error |
| R-4 | `pronouns` | error |
| R-5 | `education_forbidden`, `credential_wording` | error |
| R-6 | `removed_items`, `doubtful_items` | error |
| R-7 | `inflation_phrases` | error |
| R-8 | `titles` | error |
| R-9 | `employer_of_record` | error |
| R-10 | `not_working_periods` | error |
| R-11 | `exclude_from` | error |
| R-12 | `same_shape` | error |
| R-13 | `numbers_and_names` | error |
| R-14 | `never_as_company` | error |
| R-15 | `unpaid_projects` | error |
| R-16 | `unverified_bullets` | warning |
| R-17 | `open_questions` | error |
| R-18 | `page_count` | warning |
| R-19 | `skills` | error |
| R-20 | `provenance` | error |
| R-21 | `tech_terms` | error |
| R-22 | `cover_letter_claims` | error |
| PV-3 | `privacy_patterns` | error |

- The 14 edit cases are fixtures. Build them as functions that edit the
  synthetic base:

| Case | Edit | Expected | Rule (confirm in the source tests) |
|---|---|---|---|
| 01 | Change the order of bullets | pass | |
| 02 | Reword a bullet, same facts | pass | |
| 03 | Change a job title | fail | R-8 |
| 04 | Remove the employer-of-record words | fail | R-9 |
| 05 | Add a number that the source does not have | fail | R-13 |
| 06 | Add a years-of-experience count to the summary | fail | R-2 |
| 07 | Add "led the ... design team" | fail | R-7 |
| 08 | Add a banned word | fail | R-3 |
| 09 | Remove a bullet | fail | R-12 |
| 10 | Remove a role | fail | R-12 |
| 11 | Add a bullet with new technology names | fail | R-12, R-20, R-21 |
| 12 | Add a skill that is not in the fact file | fail | R-19 |
| 13 | Change the email address | fail | R-1 |
| 14 | Move the dates of a role | fail | R-10 |

Two privacy gates:

- **In CI (generic).** A test scans `src/`, `tests/`, `docs/` and `scripts/`.
  It fails on an email address that is not at `example.com` or `example.org`,
  and on a phone number outside the 555-0100 range.
- **Before each push (private terms).** `scripts/pre-push` runs
  `scripts/privacy_scan.py`. The script reads the real data root from the
  environment variable `DARZI_DATA_ROOT`. If it is not set, the push fails.
  `scripts/pre-push` runs the script with `uv`. If `uv` is not found, the push
  fails. The term list comes from these sources:
  - `rules.yaml`: the email and phone in `public_contact`;
    `private_contact_patterns.terms`; `privacy_patterns.terms` and
    `privacy_patterns.regex`; each word in each list of
    `employer_of_record.required_any`, and `employer_of_record.terms`;
    `never_as_company.terms`. The generic `any_*` patterns are not used.
  - `master.yaml`: each `id`; `org` and `display_org` of each role and each
    project; `alt_names` of each project; `institution` and
    `display_institution`; from each entry in `profile.links`, only `url` (not
    `label` or `sources`), as two terms: the full URL and the host name without
    "www."; `profile.email`,
    `profile.phone`; `profile.name` and each part of it.
  - `privacy_scan_terms.txt` in the data root (the owner's file): one term for
    each line. An absent file adds no terms.

  No rule drops a term, also not a common word. A term matches with letter case
  ignored, on word boundaries, and a space matches each run of white space. A
  phone number matches on its last ten digits with any separators.

  For each commit of the push that is not on the remote, the script scans the
  commit message, the path of each added or changed file and the full content
  of that file. It also scans the ref names of the push, and the tag name and
  message of each annotated tag (not the tagger line, as it does not scan the
  commit author). A finding gives the commit, the file and the line number,
  never the term. An error message never quotes a data root file. The option `--show-terms` also shows the term. It is for the owner
  only. The hook does not use it.

  Allow-list: the word "darzi" in each letter case; the owner's name in
  `LICENSE` and `pyproject.toml`; each line of `privacy_scan_allow.txt` in the
  data root (the owner's file). An entry is case-sensitive and lets only that
  exact form pass: "abc" lets "abc" pass, but not "Abc". An entry also lets a
  regex finding pass when the found text is equal to the entry. An absent file
  gives an empty list.

CI runs on GitHub-hosted runners only. Never connect a self-hosted runner to
this repo.

## 11. Work items

One work item = one issue = one branch = one pull request. Do them in this
order. Each one leaves `main` with passing CI.

| ID | Work | Done when |
|---|---|---|
| W-0 | Scaffold: uv project, the layout, CI, MIT licence, both privacy gates | CI passes. The scan stops a push that holds a term from a synthetic data root. The owner tested it with a real term. |
| W-1 | Schemas as package data (with generic description texts), and the synthetic data root | Each synthetic file is valid against its schema. |
| W-2 | Port `facts/`: repo, validate, rules, patterns, public, selection (hash only), export | Ported tests pass. `facts validate`, `public`, `query`, `export` work on `tests/data/`. |
| W-3 | Port the checks: check, check_meta, check_provenance, check_structure | A pass and a fail test for each rule. The 14 cases give the table in section 10. |
| W-4 | `runs/runs.py`, `new-run`, `status`, `config.py` | `job.md` is the first file written. `facts status` lists the synthetic runs. |
| W-5 | Signed approval: `signing.py`, `approve.py`, and the approval test in `export` | The four negative tests of section 7 pass. No write to a selection YAML. |
| W-6 | Renderer interface and the Resume Matcher adapter. First, test the scratch-record method and write the result in the issue. | `facts render RUN --draft` gives a PDF and a page count for a synthetic run, two times in sequence. |
| W-7 | `word.py`, `pages.py`, `roundtrip.py` | The round-trip check passes on a correct file. It fails when one bullet is removed from the file, and when two sections change places. Two builds of the same Word content have the same SHA-256. |
| W-8 | `finalize` and the manifest | A synthetic run gets three files and a manifest. `finalize` refuses a changed file, a bad signature and a submitted run. |
| W-9 | `form.py`: `answers`, `fill-plan`, `submitted` | Ported tests pass. `fill-plan` refuses a host in `blocked_hosts`. |
| W-10 | `sourcing/fetch.py`, `model.py`, `new-run --url` | The old fetch tests pass. A blocked address is refused. A failed fetch tells the user to paste the text. |
| W-11 | `doctor`, `workflows/apply.md` (generic), `facts workflow`, README | `facts doctor` reports each check. The workflow names no person and no company. |
| W-12 | Fit analysis: `facts/fit.py`, the requirements schema, `facts fit` | The tests of section 14 pass. A quote that is not in `job.md` is an error. The workflow has step 2. |
| W-13 | Hand-over path: `finalize --handover`, the `signed` field, the refusal in `fill-plan`, `[handover] copy_to` | A synthetic run with no approval gets three files and a manifest with `"signed": false`. `fill-plan` refuses it. The workflow has the hand-over path. |
| W-14 | Release | Tag `v0.2.0`. CI passes on the tag. |
| W-15 | `runs/commit.py`, `facts commit-run`, the commit steps of the apply workflow | A synthetic run in a temporary git repo commits with only its files. Each refusal of section 6 has a test, and after each one the git index and the work tree are the same as before. `GIT_*` variables in the environment do not change which repo gets the commit. |

The evidence index (section 16):

| ID | Work | Done when |
|---|---|---|
| E-1 | `evidence/store.py`, `evidence/config.py` | Tests of Task 2 pass. |
| E-2 | `evidence/rules.py`, decisions file | Tests of Task 3 pass. |
| E-3 | Apple Mail reader | Tests of Task 4 pass. |
| E-4 | Git reader | Tests of Task 5 pass. |
| E-5 | File-tree reader and text extraction | Tests of Task 6 pass. |
| E-6 | `facts evidence` commands and page check | Tests of Task 7 pass. |
| E-7 | Release `v0.4.0` | CI passes on the tag. |

"Task N" is the task text in the issue of the row: Task 2 is E-1, and so on to
Task 7, which is E-6.

The apply workflow. W-11 writes it with no step 2 and no hand-over path. W-12
adds step 2. W-13 adds the hand-over path.

1. `facts new-run` saves the job post. From a link: `--url`. If the fetch fails,
   the agent asks the owner to paste the text.
2. The agent writes `requirements.json` and runs `facts fit RUN`. It sends the
   owner the rating and the reasons. If a hard requirement is not met, it stops
   and asks the owner if it must continue.
3. The agent selects the job type and writes `type` and `selection_hash` in `run.yaml`.
4. `facts export`.
5. The agent copies `base.json` to `tailored.json`, edits it, and writes `cover_letter.md`.
6. `facts check RUN`. A maximum of 3 correction rounds, then the agent asks the owner.
7. `facts render RUN --draft` for the page count. Layout settings go in `run.yaml`. Never remove content to fit.
8. The agent shows the owner the changes, the summary, the letter and the check
   result. It asks which path the owner wants, if the owner did not say.

Desktop path:

9. The owner runs `facts approve RUN` in a terminal on the desktop. Or, with
   `[approval.passkey]` (W-17), the agent runs `facts approve --request RUN`
   and sends the link; the owner approves on the phone. The agent never opens
   an approval link and never clicks in an approval page.
10. `facts finalize RUN`.
11. `facts fill-plan RUN`. The agent fills the form and stops before Submit.
12. The owner submits. Then `facts submitted RUN`.

Hand-over path:

9. `facts finalize RUN --handover`.
10. The agent gives the owner the three files and the apply link. If
    `[handover] copy_to` is set, the files are also in that folder.
11. The owner applies by hand. When the owner says so: `facts submitted RUN`.

W-15 adds the commits. When the data root is a git repo, the agent runs
`facts commit-run RUN` after step 1, after `finalize` (step 10 of the desktop
path, step 9 of the hand-over path) and after `submitted`. Then it runs
`git push` when the owner wants the run on the remote. A refusal of
`commit-run` stops the agent: it tells the owner the line and does not commit
by hand.

## 12. Not in this build

- Job sourcing other than one fetch. Planned design: one file for each job
  board behind `sourcing/port.py`; an append-only event log for the inbox;
  filters in code with settings in `facts.toml`; a mode that prints a prepared
  prompt. The fit analysis of section 14 is the triage step for sourced jobs.
- An MCP server. If it comes, it has the same functions as the CLI and no
  approve tool.
- A second renderer. First choice: RenderCV (github.com/rendercv/rendercv, MIT),
  a Python library with no server and no browser. Fallback: LibreOffice, which
  makes the PDF from the Word file. Each is one more adapter behind
  `render/port.py`.
- A user interface or a chat bot of its own (section 13).
- A phone app with its own display, and one signature for a batch of runs.
  The passkey page of section 7 (W-17) gives the signature from the phone.
- `facts next` and `facts suggest`.

## 13. The front door

Darzi has no chat interface. The front door is an agent product that can run
shell commands in the data root. Constraint C-6 applies: no step can depend on
one product.

What the front door must do:

- Receive a message from the owner and start the apply workflow in the data
  root. A message that holds only a link means "apply to this job".
- Send short text back to the owner, and send or show files.
- For the desktop path: operate the owner's browser on the desktop.

One example that exists today is Claude Code with Remote Control: the owner
uses a phone app or a web page, and the session runs on the owner's computer.
Chat channels (Telegram, iMessage) can also send a message into a session. The
owner's start guide has the commands.

Rules that follow from this:

- The computer with the data root must be on, with the agent and the renderer
  available. `facts doctor` reports what is missing.
- Messages to the owner are short. A phone shows them. Give the rating, the
  reasons and the next question, not the full report.
- The agent never treats a chat message as an approval. "Looks good" in a chat
  selects the hand-over path at most. Only `facts approve` at a terminal, or
  the owner's passkey on the phone (section 7), makes a signed approval.
- If the product cannot send a file to the phone, `[handover] copy_to` is the
  fallback: a folder that the owner's computer syncs to the phone.

## 14. Fit analysis

`facts fit RUN` rates how well the owner's facts cover one job post. The agent
reads and judges. The code checks that the agent's input is real and does the
arithmetic. The result is a colour with reasons, not a score from a model.

The agent writes `requirements.json` in the run folder:

```json
{"schema_version": 1,
 "requirements": [
  {"id": "q1", "kind": "hard", "quote": "<words copied from job.md>",
   "status": "met", "basis": "answers:<answer id>"},
  {"id": "q2", "kind": "wanted", "quote": "<words copied from job.md>",
   "evidence": ["<bullet id>", "skill:<exact skill name>"]}
 ]}
```

- A **hard** requirement is a condition that no wording can change: the right
  to work, the location or the days on site, a required degree, licence or
  clearance. Its `status` is `met`, `not_met` or `unknown`. `met` and `not_met`
  need a `basis`: an answer in `answers.yaml` or a fact id.
- A **wanted** requirement is a skill or an experience that the post asks for.
  Its `evidence` is a list of bullet ids and skill names from the public copy
  of the facts. An empty list means "no evidence".

What the code does:

1. Each `quote` must be in `job.md` (white space and letter case ignored). If it
   is not, the command fails. This stops an invented requirement.
2. Each id in `evidence` and each `basis` must exist: in the public copy of the
   facts, or in `answers.yaml`. If one does not, the command fails.
3. A hard requirement with `met` or `not_met` and no `basis` counts as `unknown`,
   with a warning.
4. `unknown` never lowers the rating. The report lists it for the owner.
5. Coverage = wanted requirements with evidence, divided by all wanted
   requirements.
6. The rating: **red** if a hard requirement is `not_met`. If not: **green**
   when the coverage is at or above `[fit] green`, **yellow** when it is at or
   above `[fit] yellow`, and **red** below that.
7. Fewer than 5 wanted requirements gives a warning. A short list can hide gaps.

Details of the rules and the settings:

- The quote test of rule 1 applies Unicode NFKC to the quote and to `job.md`,
  removes soft hyphens, folds letter case and makes each run of white space
  (line ends too) one space. It does not fold quote marks or dashes.
- An absent `[fit]` table or key uses `green = 0.7` and `yellow = 0.4`.
- Each `[fit]` value must be a number (not a boolean, not NaN) from 0 to 1,
  and `yellow` must not be above `green` (equal is permitted). Otherwise
  `facts fit` gives exit code 2.
- A `requirements.json` with no wanted requirement is invalid input (exit
  code 2). The message tells the agent to list the skills and the experience
  that the post asks for.

`fit.json` holds the rating, the two counts, each requirement with the text of
its evidence, and the list of gaps. The printed summary is short: the rating,
the counts, the hard requirements that are not met or unknown, and the gaps.

Limits to state in the README:

- The rating shows how much of the post has a fact behind it. It does not show
  the chance of an interview.
- The match of a requirement to a fact is the agent's judgment. The owner can
  read each pair in `fit.json`.
- The rating never blocks a run. A red rating stops the agent only when a hard
  requirement is not met, and then the owner decides.

Tests: a quote that is not in the post; an evidence id that does not exist; a
hard requirement that is not met gives red; the two limits of the colours; an
`unknown` hard requirement does not change the colour.

## 16. Evidence index

The evidence index is a local, private search index that a person builds from
their own work archives (mail, files, git history) to write a record of their
career. darzi provides the readers, the index, a list of held items, the
owner's decisions, search, and a check for record pages. darzi never holds the
data: the index file lives outside every git repo, and the configuration lives
in the data root (`[evidence]` in `facts.toml`, decisions in
`evidence-decisions.yaml`).

- Store: one SQLite file with an FTS5 table built with `content=` on the items
  table, so Datasette (optional, run separately, read only:
  `uvx datasette -i <index>`) shows a search box. `source`, `kind`, `status`,
  `date`, `sent_by_owner` are plain columns.
- Hold rules: when an item matches a hold rule (pay, HR, family, personal,
  bank, tax, visa, ID, credentials), it is not skipped. It becomes a `held` row
  with metadata only (folder, sender and recipients, subject, attachment names,
  or file name, type, size, dates) and no body, amount, ID number, password or
  key. A `never_open` rule (credentials) is checked on names and folders before
  any open; a matching file is never opened.
- The owner decides each held group or item: `read`, `metadata` or `drop`. The
  tool never decides. A re-run follows the decisions.
- Readers are read only, deterministic, and need no new dependency, no LLM and
  no network. A reader never changes a source.

### Store and configuration (E-1)

`src/darzi/evidence/__init__.py` holds the two shared types:

- `Item` (frozen dataclass): `source`, `kind` (`mail`, `file` or `commit`),
  `ref`, `date` (ISO 8601, UTC), `title`, `people`, `folder`, `path`, `thread`,
  `attachments`, `sent_by_owner`, `status` (`indexed`, `held` or `metadata`),
  `rule`, `text`, `error`.
- `ReadResult(items: list[Item], errors: list[tuple[str, str]])`: the result
  of each reader. An error is a path and a reason.

The table `items` has the columns of `Item` and the primary key
`(source, ref)`. The FTS5 table `items_fts(title, people, text)` uses
`content='items'`, with insert, update and delete triggers. The store refuses
an index file inside a git repo (it looks for a `.git` folder from the folder
of the file upward, after it resolves links; a `.git` file of a worktree
counts). It replaces all rows of one source in one transaction. It
stores `text` only for an `indexed` row; each other row gets an empty text.
A `held` row keeps its `title` and `people` in `items`, but not in `items_fts`:
search does not find a held row by its title or people.
Two items of one source with the same `ref` are invalid input (exit code 2),
and the old rows stay.

`[evidence]` in `facts.toml`:

```toml
[evidence]
index = "~/.local/share/darzi/evidence.db"   # default; outside every git repo
text_limit = 20000                           # default; characters of text per item

[[evidence.source]]
id = "mail-test"
kind = "mail"                                # mail, git or files
path = "/path/to/archive"
include = ["Acme.mbox/*"]                    # globs of the folders to read
owner_addresses = ["test.person@example.com"]

[[evidence.hold]]
rule = "pay"
words = ["salary", "payslip"]
fields = ["subject", "body", "name"]         # subject, body, folder, name, from
never_open = false
```

A source with an unknown `kind` is invalid input (exit code 2). The message
names the source id. A relative `path` or `index` is relative to the data
root. The configuration is strict: an unknown key is invalid input.

### Hold rules and decisions (E-2)

A rule matches when one of its `words` is in one of its `fields`: whole words,
letter case ignored. The first rule that matches applies.

- Normalization: one function makes the text that the hold rules see and the
  text that the index stores. It removes format characters (Unicode Cf: zero-width
  spaces and joiners, the soft hyphen, direction marks, the byte-order mark),
  makes each control character (Cc, except tab, newline and carriage return,
  which stay) one space, so that it separates words, then applies Unicode NFKC.
- Whole word: a word is a run of letters and digits (Unicode L* and N*); each
  other character, `_` and `-` too, separates words, and diacritics are ignored.
  This is the word model of the index's FTS5 `unicode61` tokenizer; where the two
  differ, the rule matches more. So `annual_salary` matches `salary`, and
  `salaryman` does not.
- Safety net: in the transaction that writes the rows of a source, each word of
  each rule that names `body` is an FTS5 phrase query on the stored `text` of
  the `indexed` rows of that source that no rule matched. A row it finds is a
  match of the first such rule: it is held, or follows the owner's decision.

`evidence-decisions.yaml` in the data root holds the owner's decisions. Each
decision has `source`, `rule`, `ref` and `action`. `ref = "*"` means each item
of that source and rule. A decision for one `ref` wins over `*`. darzi writes
the file in a stable order. A new decision replaces the decision for the same
source, rule and `ref`. A missing or empty file means no decisions.

| Rule matches | Decision | Result |
|---|---|---|
| no | none | `indexed`, with text |
| yes | none | `held`, no text |
| yes | `read` | `indexed`, with text |
| yes | `metadata` | `metadata`, no text |
| yes | `drop` | no row |

### Readers (E-3, E-4, E-5)

Each reader takes one source, the hold rules, the decisions and `text_limit`,
and returns a `ReadResult`. Each reader reads only the folders that match
`include`. A file that the reader cannot read is one error entry, not a stop.
The text of an item goes into the item only through the decision table above.
The hold rules see the full text (for files, up to the limit below); the item
keeps at most `text_limit` characters. Under the source folder, a reader follows no link and reads only
regular files.

A source that fails as a whole (a wrong `kind`, a missing folder, a git that
is too old) is one error entry: `facts evidence index` keeps all old rows of
the source and gives exit code 1. The rows change only where the reader ran:
a git repo that the reader refuses or cannot read keeps its old rows. Each
kept old row goes through the current hold rules (on its stored fields and
text) and the current decisions again: a row that a rule now holds loses its
text, and a row that a `drop` decision now covers is removed.

- **Mail** (`kind = "mail"`): Apple Mail `.emlx` files. `ref` is the
  `Message-ID` (if there is none: the path relative to the source folder).
  `thread` is the first id of `References`, else `In-Reply-To`,
  else `ref`. `sent_by_owner` is true when the `From` address is in
  `owner_addresses`. The body is the `text/plain` part, else the `text/html`
  part with the tags removed. An `include` glob matches the `.mbox` folder of
  a file or the folder that holds the file, so `Acme.mbox/*` reads the nested
  `Acme.mbox/INBOX.mbox/Messages/` and the flat `Acme.mbox/Messages/`. A
  repeated `Message-ID`: the files are read in path order; the first keeps the
  id, the next ones get `#2`, `#3`. A `never_open` rule applies to the folder
  and the file name. An unknown charset is read as UTF-8 with replacement. A
  link (to a file or a folder) in an included `.mbox` folder, a pipe or other
  file that is not a regular file, and a file over 64 MiB are each one error
  entry.
- **Git** (`kind = "git"`): each repo in the source folder that matches
  `include`, read with `git log --all`. `ref` is `<repo name>@<hash>`. The
  text is the full message and the names of the changed files.
  `sent_by_owner` is true when the author address is in `owner_addresses`.
  The reader needs git 2.44 or later. It runs git with a fixed environment,
  no system or global config, settings that override the repo config
  commands, no hooks and no network. It refuses a repo with a partial clone
  or a promisor remote, an include in its config, a link in its git dir, or
  a git dir, commondir or alternate outside the source folder. The reader
  trusts no text that git formats for display. Every field is read from raw
  bytes, whatever the repo config says: the message, the author, the
  address and the date come from the commit object, and the names of the
  changed files come from `git log -z`, separated by NUL and not quoted.
  The reader overrides each repo setting that changes these outputs (the
  encoding, quoted, relative or prefixed names, a root commit without its
  files). A commit is held with `unreadable-text` when no other rule
  matches, whatever its bytes are, if its `encoding` header is not exactly
  `utf-8` or `utf8` (any case, nothing more, no NUL) or is there more than
  once. So is a commit whose message, author, address or file names have
  bytes that are not UTF-8, whose message has a NUL or another control
  character (Cc, except tab, newline and carriage return), or whose author,
  address or file names have any control character. Output that is not a
  whole commit record (a record without a full commit hash or without whole
  changes, or a commit object without an author line, with a date that is
  not ASCII digits or does not fit a date, or with a time zone out of range)
  is an error: the repo is one error entry, and it keeps its old rows; no
  commit is left out without one.
- **Files** (`kind = "files"`): a file tree. `ref` is the path relative to the
  source folder. Text comes from `.docx`, `.pdf`, `.pptx`, `.xlsx`, `.txt` and
  `.md`; each other type is indexed with no text. A `never_open` rule is
  checked on the name and the folder before the reader opens the file. A
  corrupt file gives an item with `error` set and no text. Limits: 64 MiB for
  each file, 5000 zip entries, 256 MiB unzipped, 2000 PDF pages (the reader
  stops after 50 empty pages in a row) and the pypdf limits for each PDF
  stream. No limit bounds the memory for a whole PDF (a known limit). An XML
  part with a DTD is refused. A link or a file that is not a regular file in
  an included folder is one error entry and no item. The hold rules check at
  most 16,000,000 characters of a file; a file with more text that no rule
  matches is held with the built-in rule `text-too-long` (no text, `error` says "decide to
  release"), and `facts evidence decide` accepts that rule. The test is
  whether the extraction stopped early with text left, not the length of the
  text it returned. A PDF that stops at the 2000-page limit or after 50
  empty pages in a row is such a stop too: when no rule matches, it is held
  with `text-too-long`, and `error` says why it stopped. A rule that matches
  wins over `text-too-long`. pypdf log messages do not go to the terminal.
  A `.txt` or `.md` file is UTF-8 (with or without a byte-order mark), or
  UTF-16 or UTF-32 (little or big endian) with a byte-order mark. Text that
  does not decode cleanly in that encoding, and the text of any type that has
  a NUL character, is not checked: when no rule matches (on the name or the
  folder), the file is held with the built-in rule `unreadable-text`, with no
  text, and `error` says why and "decide to release". `facts evidence decide`
  accepts that rule; a `read` decision indexes the file with no text. A rule
  that matches wins over `unreadable-text`. An ambiguous byte-order mark is
  unreadable too: a UTF-16 or UTF-32 mark whose bytes also read as a different
  UTF-8 text (fewer than a quarter of its characters are NUL or other control
  characters), or whose text is mostly unassigned or private-use code points.

### Commands (E-6)

Run from the data root. Section 6 lists them.

- `facts evidence index SOURCE_ID`: reads one source and replaces its rows.
  Prints the counts: indexed, held, metadata, dropped, errors. Exit code 0, or
  1 when errors > 0. A source that failed as a whole keeps its old rows (see
  Readers).
- `facts evidence held [--source ID]`: groups the `held` rows by source and
  rule. For each group it prints the count, the first and last date, and up to
  5 example titles, each with its `ref` for `decide --ref`. Exit code 0.
- `facts evidence decide SOURCE_ID RULE ACTION [--ref REF]`: adds one decision.
  ACTION is `read`, `metadata` or `drop`. Exit code 2 for an unknown source,
  rule or action. The next `facts evidence index` of that source follows it.
- `facts evidence search QUERY [--source ID] [--from YYYY-MM] [--to YYYY-MM]
  [--status S] [--limit N] [--json]`: prints date, source, title, people, `ref`
  and the first 200 characters of text, in date order. With `--json` it
  prints `{"schema_version": 1, "command": "evidence search", "items": [...]}`.
  `--from` and `--to`
  match the start of the date (a prefix), both months included. Search text
  that is not valid FTS5 is invalid input (exit code 2). Search never returns
  a `held` row, so `--status held` returns no rows; `facts evidence held`
  lists the held items.
- `facts evidence check PAGE.md`: the page check, below.

`search` and `check` open the index read only. The README section on the
evidence index keeps the README at 380 lines or fewer.

### The page check

A record page is a Markdown file. Each sentence of it must show where it comes
from, with tags:

- Evidence: `[e:<source>:<ref>]` must exist in the index. `[p:<path>]` must be
  an existing path (absolute, or relative to the data root).
- Owner statement: `[oN]` must be defined on the same page, in a section
  `## Owner statements`, as a line `- oN (YYYY-MM-DD): text`.
- Status: a sentence with only `e` or `p` tags is "shown". A sentence may add
  `[inferred: <reason>]`. A sentence with an `[oN]` tag is "confirmed".
- Brackets: inside a tag, `\[`, `\]` and `\\` stand for `[`, `]` and `\`; a
  backslash before another character stays a backslash. So the file
  `a[1].txt` is `[e:files-test:a\[1\].txt]`. A bare `[` or `]` ends the tag.

Checked sections: each section except the header block before the first `##`
and `## Owner statements`. A sentence is text up to `.`, `?` or `!`, then its
tags, then a space or a line end (tags after the full stop belong to the
sentence). Headings, image lines and empty lines are not sentences.

Findings (exit code 1):

- a sentence with no `e`, `p` or `o` tag;
- an `[inferred:]` with an empty reason;
- an `e` tag that is not in the index;
- a `p` path that does not exist;
- an `oN` that is not defined.

Example (synthetic; indented, so that its headings are not SPEC headings):

    ## What I did

    I drew the install flow for Acme. [e:mail-test:m1]
    I chose the layout. [o1]

    ## Owner statements

    - o1 (2026-01-01): I made the layout decision.
