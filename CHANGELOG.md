# Changes

## 0.7.0 (23 December 2026)

A tailored résumé can leave things out, under control (#104). Rule R-12
changed, rule R-20 changed and rule R-23 is new. No hash function and no
record format of an approval changes. The résumé JSON format does not
change. No new dependency.

A data root must change one thing before it uses this release: `rules.yaml`
needs the entry `plan_omit` (`id: R-23`, `severity: error`, a `reason`).
Without it, `facts check` gives exit code 2.

- R-12 is "subset of the base". An added entry or an added bullet is an
  error. A removed entry or a removed bullet is not.
- A selection can hold the optional key `must_include`: the ids of the
  entries and bullets that each résumé of that type must keep. `facts export`
  copies the list into `base.map.json`, the review text of `facts approve`
  shows it, and R-12 reports a must-include item that is absent. A selection
  with the key has a new hash and needs a new approval. A selection without
  it keeps its approval.
- `facts check` compares the `base.map.json` of each run with the approved
  selection that the map names: the same `type`, the same must-include list,
  and each entry and bullet of the map is in the selection. So each check of
  a run needs the run in `applications/<run>` and a valid approval on its
  selection. This applies to old runs too. The correction of a run that
  fails: the owner runs `facts approve` on the selection, or run
  `facts export` again.
- The optional run file `tailored.sources.json` lets one bullet cite up to
  4 bullets of the same entry. R-20 checks the citations; R-13 and R-21 check
  the bullet against the cited texts. The optional value
  `provenance.min_source_share` of `rules.yaml` (default 0.3) sets how much
  of each cited source the bullet must use.
- The optional run file `editorial_plan.yaml` and the new rule R-23
  (`plan_omit`): an entry or a bullet that the plan omits must not appear.
- The `apply` workflow text has the optional plan step and the new wording
  for leaving things out.

## 0.6.0 (19 December 2026)

Outlook for Mac archives as a mail source. The `path` of a mail source of
`facts evidence` can now be an Outlook for Mac archive (`.olm`). The reader
gives the same items as for Apple Mail, so hold rules, decisions, `before`,
`held` and `check` work with no change. No check rule, hash or record format
of runs changes. No new dependency.

- Evidence: the Outlook for Mac archive reader (#100). The reader opens the
  zip read-only, unpacks nothing to disk and reads only the message entries
  under `Accounts/<account>/com.microsoft.__Messages/`. It never opens an
  attachment, and skips calendar, contacts, tasks, notes and `Local/`.
  `include` globs match `<account>/<folder>`. Message XML with a DOCTYPE or
  an entity declaration, XML that does not parse, and an entry over 64 MiB
  are each one error entry. A missing archive, a link or a file that is not
  a zip fails the source, and its old rows stay.

## 0.5.0 (19 December 2026)

A date cut for mail sources, and README docs for the evidence index. A mail
source of `facts evidence` can have the optional key `before`: the mail
reader stores no message whose UTC date is on or after that date, and no
message without a date. The README now describes the set-up of the evidence
index, its order of work and its limits, and the text mode of the privacy
scan. The README has no upper line limit. No check rule, hash or record
format of runs changes.

- README: the evidence index set-up, its order of work and its limits, and
  the text mode of the privacy scan (#94). The README has no upper line limit
  now.
- Evidence: the optional key `before` for mail sources (#97). The mail reader
  skips each message whose UTC date is on or after `before`, and each message
  with no date ("undated"); no text and no row is stored. The cut applies to
  the old rows of a failed run too. `facts evidence index` prints the counts
  `skipped by date` and `undated` for a source with `before`. When such a
  source fails, its line shows `cut by date N`: the old rows that the cut
  removed.

## 0.4.0 (16 December 2026)

Evidence index (docs/SPEC.md section 16). darzi can index the owner's own
mail, git history and files in a local SQLite file outside every repository,
so that an agent can write private story pages with a source for each
sentence. Hold rules and the owner's decisions control what the agent can
read. No check rule, hash or record format of runs changes.

- New command group `facts evidence` (#71, #86): `index`, `held`, `decide`,
  `search` and `check`. Readers for Apple Mail, git and a file tree (text,
  Office and PDF), with size limits; they refuse links and other non-regular
  files. Settings are in the new `[evidence]` table of `facts.toml`.
- An item that matches a hold rule is held with metadata only: no body. A
  `never_open` rule is checked on the name and folder before a file is opened.
  A text that is too long or cannot be decoded with confidence is held too,
  until the owner decides. The owner decides each held group or item with
  `facts evidence decide` (`read`, `metadata` or `drop`); the agent never
  decides.
- `facts evidence check PAGE` checks a story page: each sentence needs an
  evidence tag, a path tag or an owner statement tag; a conclusion that the
  evidence does not state also gets an `inferred` tag.
- `scripts/privacy_scan.py` has a text mode (#85): `--text PATH` or `--text -`
  scans a text before it is posted. A finding prints the line number only.
- `master.yaml`: `exclude_from` accepts the new value `portfolio` on roles,
  projects and bullets (#56). Such an item stays in the public copy, so
  `facts export`, `facts fit` and the checks can still put it on a résumé.
- New option `facts public --portfolio`. It prints the public copy without
  each item that has `portfolio` in `exclude_from`, for a portfolio site. It
  refuses private data in the same way as `facts public`.
- Evidence index (#89): `facts evidence search` does not find a `held` row by
  its title or people, and never returns a `held` row. The title and people
  stay in the index, so `facts evidence held` still prints the titles. The
  next `facts evidence index` upgrades an older index file one time. So
  `search --status held` returns no rows: use `facts evidence held` to list
  the held items.
- `facts commit-run` (W-16, #54) permits an unstaged change in another run
  folder (`applications/<other>/`), so a batch of runs commits one run at a
  time. A path staged outside `RUN` is still refused, also in another run
  folder.
- `facts doctor`, check "Tailscale Serve" (#67): doctor reads the foreground
  serve configs before the background config, in the same order as
  Tailscale.

## 0.3.0 (11 December 2026)

Passkey approval (W-17). The owner can approve a run or a selection on the
phone with a passkey, in place of the passphrase at a terminal. The passphrase
path stays, with no change. No check rule, hash or record format changes: the
passkey writes the same `approval.json` and `approval.json.sig`.

- New settings table `[approval.passkey]` in `facts.toml`: `rp_id`, `port`
  and `credential_id`. Without it, the passkey path is off.
- New command `facts passkey enroll [--test]`, at a terminal only. It serves
  the enroll page on 127.0.0.1, asks for a one-time code of 6 digits (at most
  5 wrong tries), and prints the `allowed_signers` line, the fingerprint and
  the credential id. It writes no file. With `--test`, the owner signs a
  synthetic test record on the phone, and darzi verifies it.
- New option `facts approve --request PATH [PATH ...]`. It needs no terminal,
  so the agent can run it. It starts the approval server (127.0.0.1 only,
  behind Tailscale Serve) and prints one link. A request expires after 30
  minutes, also across a sleep of the computer, and each target signs one
  time. The server stops after 30 minutes with no open request.
- `verify_approval()` has one new rule: a security-key or passkey signature
  must have the user verification flag (UV). No setting skips it. Key file
  signatures do not change.
- `facts doctor`: new checks "passkey settings", "passkey port" and
  "Tailscale Serve" (with `[approval.passkey]` only), and "OpenSSH version".
  `allowed_signers` lists each key of the signer; "signer history" accepts a
  run signed by any key of the signer.
- **OpenSSH minimum.** The passkey path needs OpenSSH 8.2 or later: with
  `[approval.passkey]`, `doctor` gives FAIL below 8.2. OpenSSH 9.5 or later is
  recommended: below 9.5, `doctor` gives WARN, because these versions refuse a
  signature file with CRLF line ends (such an approval fails closed).
- The apply workflow: the agent may run `facts approve --request RUN` and send
  the link. It never opens an approval link and never clicks in an approval
  page. The owner approves on the phone only.
- The passkey path is not available on Windows.
- New development dependency: `cryptography` (tests only, a software passkey).

## 0.2.2 (3 December 2026)

One new command. No check rule, hash or file format changes.

- New command `facts commit-run RUN [-m MSG]` (W-15). In a data root that is a
  git repo, it commits the files of one run folder, and only those, on the
  current branch. It refuses other staged or changed work, each file named
  `answers.yaml`, a data root that is not the top folder of its repo, and a
  merge or rebase in progress. It runs the checks of `facts validate` and, for
  a finalized run, the manifest hashes before the commit. It does not push.
  The apply workflow runs it after `new-run`, `finalize` and `submitted`.
- `commit-run` starts git by the fixed path `/usr/bin/git`, with each `GIT_*`
  variable removed from its environment.

## 0.2.1 (25 November 2026)

A safer fetch of a job page, and clearer messages. No check rule, hash or file
format changes. Some inputs that 0.2.0 accepted, or that stopped it with a
traceback, are now refused with a short message. They are listed below.

### The fetch of `facts new-run --url`

- The fetch looks up the host name one time at each hop and connects only to
  an address that the guard tested. Before, the web library looked up the name
  a second time, and that lookup could give a different address.
- The fetch unpacks a compressed page itself, in small steps, and stops at the
  5 MiB size limit. Before, a small compressed page could unpack to many
  megabytes in memory first. The limit also applies to the bytes as they
  arrive.
- The fetch accepts no compression or one layer of gzip (also named `x-gzip`)
  or deflate. A page that the server marks `x-gzip` is now unpacked as gzip.
- New refusals:
  - A redirect to a URL that is not valid (for example a bad international
    host name, or a port that is not a number) gives `invalid_url` and exit
    code 2. No request goes to it. Before, it gave `connection_failed` and
    exit code 1.
  - These pages give `connection_failed` and exit code 1: a page in a
    compression that darzi does not read (for example `br` or `zstd`), a page
    in two or more layers of compression, and a compressed page that ends
    early. Before, darzi read the first two as text or unpacked each layer
    with no limit, and it used the part of the third that arrived.

### Clearer messages and clean-ups

- New refusals, each with one short line and exit code 2. Before, the command
  stopped with a traceback or accepted the value:
  - `facts finalize` and `facts render RUN --draft`: a `print_settings` level
    outside 1 to 5, before they build a file. Before, `finalize` stopped with a
    traceback when it built the Word file, and the draft did not test it.
  - `facts render RUN --draft`: a margin that is not a whole number. It now
    uses the whole print-settings check of `finalize`, with the same message.
    Before, the draft did not test it.
  - `facts check RUN`, `export`, `public`, `query`, `answers`, `fit`,
    `fill-plan` and `finalize` (also with `--handover`): a `rules.yaml` value of
    the wrong kind (for example `removed_items.terms: null`). The line names the
    key and the expected kind. Before, with `removed_items.terms: null`,
    `answers` and `fill-plan` accepted it, and the other commands stopped with a
    traceback.
  - `facts export`, `public`, `query`, `answers`, `fit`, `fill-plan` and
    `finalize --handover`: a list in `privacy_patterns.regex`. Write it as a
    mapping of name to pattern. Before, these commands stopped with a
    traceback.
- A named pipe at the path of a lock file is refused at once. Before, the
  command waited with no end.
- A job page with a charset that cannot decode the page (for example
  `punycode`) is read as UTF-8.
- The `facts` commands no longer print a warning about SOCKS support on
  stderr.
- Clearer texts: the run lock message names `fit`, which also takes the lock;
  the `approve` message for a bad signer or namespace in `facts.toml` says
  which characters are permitted; the hint for a `rules.yaml` entry that is
  not a mapping names `id` and `severity` only where the command reads them.
- Small clean-ups in the code and in the apply workflow text.

### Not in this release

- The whole fetch has no time limit. Each connect waits at most 5 seconds and
  each read at most 10 seconds, but a very slow site can keep a fetch running.
- Small internal points from the reviews wait for a later version. None of
  them changes what a command does.
- The limits of the checks are as in 0.2.0: read the README part "Limits of
  each step".

## 0.2.0 (18 November 2026)

The first release. It has the full apply workflow, from a job post to the
final files. It runs on macOS and Linux, with Python 3.12 or later; tested on 3.12 and
3.14.

### Facts

- `facts validate`: checks `master.yaml` and `rules.yaml`.
- `facts public`: prints the public copy of your facts as JSON.
- `facts query`: finds public bullets by tags and text.
- `facts check`: runs the rules on a run folder or a selection.
- `facts export`: writes `base.json` from an approved selection. It verifies
  the signature again.

### Runs

- `facts new-run`: makes a run folder and saves the job post first. The post
  comes from text or from a link (`--url`). The fetch of a link has a guard
  for the address and ignores the proxy settings of the environment.
- `facts fit`: checks `requirements.json` and writes the fit rating (green,
  yellow or red) to `fit.json`.
- `facts status`: lists all runs.

### Approval and final files

- `facts render`: renders a draft PDF through a local Resume Matcher, outside
  the run folder, and prints the page count.
- `facts approve`: shows the full text and signs your approval with an SSH
  key. You only.
- `facts finalize`: makes the final PDF and Word files and `manifest.json`.
  It verifies the signature again and does a round-trip check of each file.
- `facts finalize --handover`: makes the same files with no signature, for
  you to use by hand.

### Forms

- `facts answers`: checks `answers.yaml`.
- `facts fill-plan`: prints the only data that a form fill can use. It
  verifies the signature again.
- `facts submitted`: records that you submitted the application.

### Set-up and the agent

- `facts doctor`: checks the set-up (the approval key, Resume Matcher,
  LibreOffice and the settings).
- `facts workflow`: prints the steps for the agent (`facts workflow apply`).

## Known limits

Read the README part "Limits of each step".
