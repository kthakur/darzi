# Darzi

Darzi is a command-line tool. It turns a job post into a checked résumé and
cover letter that you approve. The command is `facts`.

This repo holds code and synthetic test data only. Your own facts live in a
separate, private folder: the data root.

## What darzi does

You send a job link to a coding agent. The agent uses `facts` for each step.
It saves the job post in a new run folder. It writes a tailored résumé and a
cover letter from your facts only: `facts check` must pass (no new facts, no
banned words). It renders a draft PDF and shows you the result. You approve
with a signature, at your desktop or with a passkey on your phone. Then darzi
makes the final PDF and Word files, and the agent fills the employer's form in
your browser. It stops before Submit. You submit. Away from your desktop, you
can choose the hand-over path: darzi makes the same files after the same
checks, with no signature, and you apply by hand ("The hand-over files").

The evidence index is optional. It is a private search index of your own mail,
git history and files, on this computer only. With it, the agent can write a
record page of your work in which each sentence names its source.

## What you need

- A Mac or a Linux computer.
- Python 3.12 or later, and `uv` to install darzi.
- OpenSSH, 9.5 or later if you can (the passkey needs 8.2 or later). It is
  part of macOS and of most Linux systems. Darzi uses `/usr/bin/ssh-keygen`
  for the approval signature.
- LibreOffice. Darzi uses it to count the pages of the Word file. If darzi
  cannot find it, `facts doctor` prints the install command.
- A copy (a git clone) of Resume Matcher at the commit that `facts.toml`
  pins. Darzi uses it to make the PDF.
- A coding agent that can run shell commands in your data root.

## Set-up

### 1. The data root

The data root is one folder. Each `facts` command finds it: the nearest folder
at or above the current folder that has `master.yaml`, or `--repo PATH`.

| Path | What it holds | Who writes it |
|---|---|---|
| `master.yaml` | Your facts | You |
| `rules.yaml` | The check rules | You |
| `questions.md` | Open questions | You and the agent |
| `selections/<type>.yaml` | Facts and layout for one job type | The agent drafts, you approve |
| `selections/<type>.approval.json`, `.sig` | Your signed approval of a selection | `facts approve` |
| `applications/<run>/` | One folder for each application | `facts` and the agent |
| `answers.yaml` | Standard form answers (keep it out of git) | You |
| `facts.toml` | Settings | You |
| `allowed_signers` | Your public approval key | You |

The data root installs darzi from this repo at a release tag, for example
`v0.6.0` (`<owner>` is the account that holds this repo):

```sh
uv add "darzi @ git+https://github.com/<owner>/darzi@v0.6.0"
```

After a new tag, change the tag in the `pyproject.toml` of the data root.
Then run `uv lock`, `uv sync`, `uv run facts --version` (it prints the new
version) and `uv run facts doctor`.

### 2. `facts.toml`

An example with synthetic values:

```toml
[owner]
name = "Test Person"

[approval]
signer = "owner"
namespace = "darzi-approval"
allowed_signers = "allowed_signers"
key = "~/.ssh/darzi_approval"

[render]
adapter = "resume-matcher"

[render.resume_matcher]
path = "../Resume-Matcher"
commit = "950b700"
data_dir = ".rm-data"
frontend_url = "http://localhost:3000"
backend_url = "http://127.0.0.1:8000"

[form]
blocked_hosts = ["jobs.example.com"]

[handover]
copy_to = ""        # optional: a folder that syncs to your phone
```

### 3. The approval key

Make a key that you use for darzi approvals only. Give it a passphrase:
`ssh-keygen` asks for one. Do not leave the passphrase empty.

```sh
ssh-keygen -t ed25519 -f ~/.ssh/darzi_approval -C darzi-approval
```

Then write the `allowed_signers` file in the data root. It holds your public
key and the namespace:

```sh
printf 'owner namespaces="darzi-approval" %s\n' \
  "$(cut -d' ' -f1,2 ~/.ssh/darzi_approval.pub)" > allowed_signers
```

The line looks like `owner namespaces="darzi-approval" ssh-ed25519 AAAAC3Nza...`.

Keep the private key outside the data root and outside each repo. Do not add
it to `ssh-agent` or to the macOS keychain.

### 4. The passkey (optional)

With a passkey, you approve on your phone with Face ID or the device passcode.
The key of step 3 stays, and your old approvals stay valid.

1. Put the desktop and the phone in one Tailscale tailnet, with HTTPS on. On
   the desktop, run `tailscale serve --bg --https=443 http://127.0.0.1:8765`
   (not `localhost`: it can resolve to `::1`, and `facts doctor` gives `FAIL`).
2. In `facts.toml`, add `[approval.passkey]` with `port = 8765` and
   `rp_id = "mac.example.ts.net"` (the HTTPS name of your desktop).
3. At a terminal, run `facts passkey enroll`. On the phone, open the address
   that it prints, type its 6-digit code and make the passkey.
4. Add the printed line to `allowed_signers`, next to the old key. Add the
   printed `credential_id = "..."` to `[approval.passkey]`.
5. Run `facts passkey enroll --test` and sign on the phone. Run `facts doctor`.

Approve on the phone only. On the desktop, cancel each passkey prompt for
this host: the agent can control the desktop browser.

### 5. Resume Matcher

Clone Resume Matcher next to the data root and check out the pinned commit.
Start its backend and its frontend on this computer. Give darzi its own
Resume Matcher data folder: `data_dir`, for example `.rm-data` in the data
root. Darzi keeps one scratch record there and overwrites it for each render.
Do not use the data folder that holds your own Resume Matcher résumés: darzi
refuses a data folder with a record that it did not make.

### 6. The evidence index (optional)

Add `[evidence]` to `facts.toml`. An example with synthetic values, one
source of each kind:

```toml
[evidence]
index = "~/.local/share/darzi/evidence.db"   # the default
text_limit = 20000                           # the default: characters per item

[[evidence.source]]
id = "mail-work"
kind = "mail"
path = "~/mail"                   # Apple Mail: each .mbox is a folder of .emlx files
                                  # (or an Outlook for Mac archive: "~/Archive.olm")
include = ["Work.mbox/*"]
owner_addresses = ["owner@example.com"]
before = 2020-01-01               # optional, mail only: skip mail from this day on

[[evidence.source]]
id = "git-work"
kind = "git"
path = "~/code"                   # the folder that holds the repos
include = ["work-*"]
owner_addresses = ["owner@example.com"]

[[evidence.source]]
id = "files-work"
kind = "files"
path = "~/Documents"
include = ["Projects*"]

[[evidence.hold]]
rule = "pay"
words = ["salary", "payslip"]
fields = ["subject", "body", "name"]

[[evidence.hold]]
rule = "credentials"
words = ["password", "keychain"]
fields = ["name", "folder"]
never_open = true
```

`include` holds globs of the folders (for git, the repos) to read. `fields`
can be `subject`, `body`, `folder`, `name` and `from`. A relative path is
relative to the data root. An unknown key is invalid input.

`before` (mail sources only) is a date: `before = 2020-01-01` or
`before = "2020-01-01"`. The reader then skips each message whose UTC `Date`
is on or after that day, and each message with no `Date` that it can read
("undated"), before it stores anything. A file that a `never_open` rule
matches stays closed and counts as undated. When a run fails, or a folder is
skipped, the old rows with a date on or after `before`, or with no date, are
removed. For a source with `before`, `facts evidence index` prints two more
counts: `indexed N, held N, metadata N, dropped N, skipped by date N,
undated N, errors N.` When such a source fails, its line shows
`cut by date N`, the number of old rows that the cut removed. With no
`before`, nothing changes.

The index file must be outside every git repo, the data root too: darzi
refuses an index inside one.

### 7. Check the set-up

```sh
facts doctor
```

Each line starts with `ok`, `WARN` or `FAIL`. A `WARN` line does not stop
you. Correct each `FAIL` line before you apply. `facts doctor` checks:

- the data root, `facts.toml`, the `[approval]` settings, `allowed_signers`;
- `ssh-keygen`, the OpenSSH version, the key file (owner, file mode, place)
  and its fingerprint, its passphrase, and that `ssh-agent` does not hold it;
- the key of each signed run;
- with `[approval.passkey]`: the passkey key, the port and Tailscale Serve;
- the Resume Matcher settings, commit, data folder, backend and frontend on
  this computer, and its newest release (one request to GitHub; `--offline`
  skips it);
- LibreOffice and the `[form]` settings.

`facts doctor` never signs, never reads the bytes of your private key and
never asks for a passphrase.

## How an application goes

1. You send the agent a job link.
2. The agent runs `facts new-run` and `facts fit`, and sends you the fit
   rating. Then it chooses the job type, runs `facts export`, and writes the
   tailored résumé and the cover letter.
3. `facts check` and `facts render --draft` must pass. The agent sends you a
   short summary and asks which path you want.

The desktop path:

4. You run `facts approve RUN` in a terminal on your desktop. Or the agent
   runs `facts approve --request RUN` and sends you a link. You open it on
   your phone and approve there. The agent never opens the link.
5. The agent runs `facts finalize RUN` and `facts fill-plan RUN`, fills the
   form, and stops before Submit. You submit. Then the agent runs
   `facts submitted RUN`.

The hand-over path, when you are away from your desktop:

4. You tell the agent that you want the hand-over path. "Looks good" in a
   chat selects this path at most. It is never an approval.
5. The agent runs `facts finalize RUN --handover` and sends you the files and
   the apply link. It does not run `facts fill-plan` and does not open the
   form. You apply by hand. Then the agent runs `facts submitted RUN`.
6. If you approve later at your desktop, the agent runs `facts finalize RUN`
   (without `--handover`). The signed files replace the hand-over files.

The agent reads the full steps with `facts workflow apply`.

## Commands

Each command accepts `--repo PATH`. Each command also accepts `--json`, except
the `facts evidence` commands: of these, only `facts evidence search` has
`--json`. Exit codes: 0 = no errors, 1 = errors found, 2 = invalid input.

| Command | What it does |
|---|---|
| `facts validate` | Checks `master.yaml` and `rules.yaml` |
| `facts public` | Prints the public copy of your facts as JSON |
| `facts query` | Finds public bullets by tags and text |
| `facts check` | Runs the rules on a run folder or a selection |
| `facts export` | Writes `base.json` from an approved selection |
| `facts new-run` | Makes a run folder and saves the job post first |
| `facts fit` | Checks `requirements.json` and writes the fit rating to `fit.json` |
| `facts render` | Renders a draft PDF outside the run folder and prints the page count |
| `facts approve` | Shows the full text and signs your approval at a terminal. You only. With `--request`, the agent gets one link for your passkey on the phone. |
| `facts passkey` | `facts passkey enroll` makes your approval passkey and prints its `allowed_signers` line; `--test` signs a test record. You only. |
| `facts finalize` | Makes the final PDF and Word files and `manifest.json` |
| `facts finalize --handover` | Makes the same files with no signature, for you to use by hand |
| `facts answers` | Checks `answers.yaml` |
| `facts fill-plan` | Prints the only data that a form fill can use |
| `facts submitted` | Records that you submitted the application |
| `facts status` | Lists all runs |
| `facts commit-run` | Commits one run folder, and only that folder, with git |
| `facts doctor` | Checks the set-up |
| `facts workflow` | Prints the steps for the agent (`facts workflow apply`) |
| `facts evidence` | Builds, searches and uses the evidence index (see below) |

## Evidence index

The evidence index is a local, private search index of your own work archives
(mail, files, git history). Set the sources and the hold rules in `[evidence]`
of `facts.toml` (set-up step 6). The index file must be outside every git repo.

An item that matches a hold rule is "held". The index keeps its metadata only
(for example the folder, the sender, the subject, or the file name, type and
size) and no body. Search never shows a held item. A `never_open` rule is
checked on the file name and the folder before the reader opens the file, so a
matching file is never opened. Two built-in rules hold an item when no other
rule matches: `text-too-long` (a file with more text than the hold rules can
check) and `unreadable-text` (a file or a commit whose text does not decode
cleanly). You can decide these rules too.

The usual order of work:

1. `facts evidence index SOURCE_ID` for each source.
2. `facts evidence held` to see what the hold rules keep back.
3. `facts evidence decide` for each held group or item.
4. `facts evidence index SOURCE_ID` again. It follows your decisions.
5. `facts evidence search QUERY` to find the sources for a page.
6. The agent writes the record page, with a tag on each sentence.
7. `facts evidence check PAGE.md`.

The commands:

- `facts evidence index SOURCE_ID` reads one source and replaces its rows.
- `facts evidence held` lists the items that a hold rule keeps back, with the
  ref of each example for `decide --ref`.
- `facts evidence decide SOURCE_ID RULE read|metadata|drop` records your decision
  in `evidence-decisions.yaml`, for each item of the rule or, with `--ref REF`,
  for one item. The tool never decides. The next `index` follows your decisions.
- `facts evidence search QUERY` searches the index (read only).
- `facts evidence check PAGE.md` checks that each sentence of a record page has
  a tag: `[e:<source>:<ref>]`, `[p:<path>]` or `[oN]`.

Optional, read only and local: `uvx datasette -i <index>` shows the index with
a search box.

## What your approval protects, and what it does not

- **The trust limit.** `allowed_signers` and `facts.toml` are files in the data
  root, and the agent can write there. A process that changes them can
  approve with its own key. Darzi detects this; it does not prevent it. Look
  at the signer fingerprint in each `manifest.json`, at `facts doctor`
  (allowed_signers, key fingerprint, signer history) and at the git history
  of the data root.
- **The passkey.** A passkey signature counts only with user verification;
  no setting skips this rule. The page comes from your desktop, so an agent
  that breaks the rules could change what it shows.
- **The key rules.** The key must have a passphrase. Use it for darzi only.
  Do not load it in `ssh-agent` or in the macOS keychain.
- **What `doctor` tests.** It tests the passphrase and `ssh-agent`. It cannot
  see the macOS keychain or another use of the key.
- **A selection approval** covers the whole selection file except its old
  `approval` block: the job type (`type`), the `tier`, the headline, the
  facts for the summary (`summary_basis`), the section order, the fact ids
  of each section, the skills and the page limit (`max_pages`). A change to
  one of these makes the approval invalid. It does not cover the fact text
  in `master.yaml`.
- **A run approval** covers the final résumé JSON and the cover letter. It is
  the last gate.
- **An older approval** stays valid for the exact older content that it
  signed. A change makes it invalid for the new content.
- **Not covered:** the print settings, and `company`, `role` and `apply_url`
  in `run.yaml`.
- **The review screen** shows a summary with its line breaks.
- **The binding to the data root.** A run or a selection counts only inside
  the data root whose `allowed_signers` darzi uses. A copy in another folder
  is not approved.

## The hand-over files

`facts finalize RUN --handover` writes `"signed": false` in `manifest.json`.

- **Not signed.** No approval covers them. The manifest has no approval hash
  and no signer fingerprint.
- **`facts fill-plan` refuses them.** So the agent cannot put them into a
  form. They are for you to use by hand.
- **The checks still ran.** `facts check` had no error, and the round-trip
  check passed on each file. darzi also ran the refusals of the approval step
  and the contact and privacy rules on the links, the project and education
  locations and the section names, which `facts check` does not read.
- **A signed result stays.** `--handover` refuses a run that has a signed
  manifest.
- **The copy to your phone.** If `[handover] copy_to` in `facts.toml` names
  a folder that your computer syncs to your phone, darzi copies the output
  files to `<copy_to>/<run folder name>/`. It copies nothing else: no
  manifest, no `run.yaml`, no job post, no answers and no facts. The folder
  must exist and must be outside the data root. A relative path is relative
  to the data root, and `~/` is your home folder. The signed path makes no
  copy.

## Limits of each step

### `facts finalize`

- A second program that changes the run folder during a finalize can change
  the result.
- A damaged old `manifest.json` stops `finalize`. Delete it by hand, then run
  `finalize` again.

### The round-trip check

`finalize` reads the text back from each PDF and Word file. Each approved
item must be there, in the approved order.

- **It catches:** a missing bullet, a missing section item, two sections that
  changed places, and a changed word.
- **Limit:** it does not find extra text that nobody approved. It does not
  check a section heading, the personal title, the project links or custom
  sections.
- **Limit:** it can miss a missing item whose text is a separate word in a
  longer name next to it, or that is equal to a fixed label of the template.
- **Limit:** in rare cases it refuses a correct file.
- **Advice:** read the PDF one time before you submit.

### `facts fill-plan`

- **It verifies again:** the signature, the manifest, the file hashes, the
  Word files built again, the round-trip check, `answers.yaml`, and an
  `apply_url` whose host is not blocked.
- **Unproven:** extra text in the PDF; the values that the signature does
  not cover (company, role, apply link, answers); a redirect of the apply
  link to another site; a change to a file between the print and the upload.

### `facts new-run --url`

- **What one fetch sends:** one GET request with the User-Agent `darzi/<version>`.
  No login and no data about you. No cookie from your computer or your browser is
  sent. A cookie that the job site sets during one fetch can go back to that site in
  a later redirect of the same fetch. darzi keeps no cookie after the fetch.
- **The guard:** it refuses a URL that is not http or https, a URL with a
  user name or password, and each address that is not a public internet
  address. It follows at most 5 redirects and checks each one.
- **No proxy:** the fetch ignores the proxy settings of the environment
  (`HTTPS_PROXY` and the others). It connects to the job site directly.
- **Limit:** a login page can return text. Read `job.md`. If it is not the job post, paste the text.
- **Limit:** a page can be at most 5 MiB, also after the fetch unpacks it. A page in a
  compression other than gzip or deflate is refused. Then paste the text.
- **Limit:** each read waits at most 10 seconds; the whole fetch has no time limit.

### The fit rating

`facts fit` rates how much of a job post your facts cover: green, yellow or
red. It checks that each quote is in the post and that each fact exists.

- **Limit:** the rating shows how much of the post has a fact behind it. It
  does not show your chance of an interview.
- **Limit:** the agent decides which fact matches which requirement. You can
  read each pair in `fit.json`.
- **Limit:** the rating never blocks a run. A red rating stops the agent
  only when a hard requirement is not met. Then you decide.

### The evidence index

- **Mail:** Apple Mail `.emlx` files in `.mbox` folders, or one Outlook for
  Mac archive (`path` ends in `.olm`; `include` globs match
  `<account>/<folder>`, for example `*/Inbox`). The reader never opens an
  attachment, and reads no calendar, contacts, tasks or notes. A mail file or
  archive entry over 64 MiB is an error entry.
- **Git:** the reader needs git 2.44 or later. It reads `git log --all`: the
  message and the names of the changed files, not the file contents. It
  refuses a repo with a partial clone, a promisor remote or an include in its
  config.
- **Files:** text comes from `.docx`, `.pdf`, `.pptx`, `.xlsx`, `.txt` and
  `.md`. Other files are indexed by name, with no text. A `.txt` or `.md`
  file must be UTF-8, or UTF-16 or UTF-32 with a byte-order mark.
- **Size limits for files:** 64 MiB for each file, 5000 zip entries, 256 MiB
  unzipped, and 2000 PDF pages. The reader stops a PDF after 50 empty pages
  in a row. The hold rules check at most 16,000,000 characters of a file.
- **Known limit:** no limit bounds the memory for a whole PDF. Only the pypdf
  limits for each PDF stream apply.
- **Text kept:** each item keeps at most `text_limit` characters of text.
- **Search:** it matches words (SQLite FTS5). It does not search by meaning.
- **Links:** under the source folder, a reader follows no link and reads only
  regular files.

## Privacy

- Your facts, run folders and answers stay in your data root on your computer.
- Darzi sends data outside this computer in three cases only: the one fetch
  of `facts new-run --url`, the release lookup of `facts doctor`, and, with
  the passkey, its pages, which reach your phone through your own tailnet.
- `facts doctor` also checks Resume Matcher on this computer only.
- The evidence index stays on this computer. The readers make no network call
  and use no LLM. A held item keeps no body in the index.
- Test data in this repo is synthetic: "Test Person", addresses at
  `example.com`, and the phone number 555-0100.

## For developers

Read `AGENTS.md` and `docs/SPEC.md` first. Before each pull request, run
`uv run ruff check`, `uv run ruff format --check`, `uv run pyright` and
`uv run pytest`.

Two privacy gates protect this repo: a test in CI, and a pre-push scan that
compares each change with the terms of the private data root.

To check a text before you post it (an issue, a pull request or a comment),
use the same scan in text mode. Set `DARZI_DATA_ROOT` to the data root first.

```sh
uv run python scripts/privacy_scan.py --text body.md
uv run python scripts/privacy_scan.py --text - < body.md
```

A finding gives the line number only. Exit code 0 means no finding.

## License

MIT. See `LICENSE`.
