# Design: passkey approval (W-17)

Date: 2026-12-05, updated 2026-12-07. Issue: #55. Status: draft for the
owner's approval.
This file is public. It contains no personal data.

## 1. Intent

Today the owner approves each run with `facts approve RUN` at a terminal on the
desktop and types the key passphrase. For a batch of runs, and away from the
desk, this is slow. The owner wants to approve from the chat with the agent: the
agent sends a link, the owner opens it on the phone or on the desktop, reads the
run, and approves with Face ID or Touch ID.

The gate must stay one that the agent cannot pass. Today the gate is the
passphrase. In this design the gate is a passkey that needs user verification
(Face ID, Touch ID, or the device passcode). The agent has no finger and no
device passcode.

## 2. Goals, non-goals, anti-goals

Goals:

- The owner approves a run or a selection on an iPhone or a Mac, in a web page,
  with a passkey. No terminal and no passphrase.
- The approval is the same signed record as today (`approval.json` and
  `approval.json.sig`, section 7 of SPEC.md). `verify_approval()` stays the one
  function that decides "approved". Only one check is added (section 5.4).
- The agent can start the request and send the link. Only the owner can sign.
- The passphrase path (`facts approve` at a terminal) stays, with no change.

Non-goals:

- A native app for iOS or macOS. A push notification.
- One signature for a batch of runs. Each run gets its own passkey prompt in
  this version (section 7).
- Approval on the desktop. The owner approves on the phone only (section 5.9).
- Access from the internet. The page is only on the owner's private network.

Anti-goals (a failure even if it works):

- A path where a chat message, a click without user verification, or a key that
  the agent can read makes a valid approval.
- A second "approved" function, or a change to the record format.
- A page that shows other content than the content that the record hashes.

## 3. Findings that the design depends on

- OpenSSH (8.2 and later) verifies the signature type
  `webauthn-sk-ecdsa-sha2-nistp256@openssh.com` for a key of type
  `sk-ecdsa-sha2-nistp256@openssh.com`. A passkey is an ECDSA P-256 key, and a
  WebAuthn assertion can be packed in this signature type.
- Spike, 2026-12-05, `/usr/bin/ssh-keygen` of macOS (OpenSSH 10.5p1), with a
  software authenticator in place of a passkey. An SSHSIG built from a WebAuthn
  assertion, where the WebAuthn challenge is the SSHSIG "signed data" blob,
  passed `ssh-keygen -Y verify` with the arguments of `_good_signature()`. These
  failed, as they must: a signature for another RP ID, a changed record, another
  namespace.
- Gap found by the spike: `allowed_signers` has no option that requires user
  verification (`verify-required` is an `authorized_keys` option only). An
  assertion with UP but without UV passed `ssh-keygen`. darzi must check the UV
  flag itself (section 5.4).
- Not tested yet: a real passkey in Safari on iOS and macOS. OpenSSH checks that
  `clientDataJSON` starts with `{"type":"webauthn.get","challenge":"<b64url>","origin":"<origin>"`.
  The WebAuthn spec fixes this order. Work item 1 confirms it with a real device.
- Prior work: the I-HITL paper (arXiv 2610.35835, 2026) shows that an approval
  gate on the agent's own machine is weaker than one on a separate device with
  its own display. This design puts the signature on the owner's device (the
  passkey), but the page comes from the agent's machine. Section 7 lists what
  that means.

## 4. Approaches considered

| Approach | Trade-offs | Decision |
|---|---|---|
| A. Passkey approval page served by darzi on the desktop, opened over a private network | No app. Works on iPhone and Mac. Record and verifier stay. The page comes from the agent's machine. | **Chosen** by the owner |
| B. A phone app with its own display and push (like Countersign) | Strongest: the phone shows what it signs. A new iOS app and a relay server. Much more work. | Later, if A is not enough |
| C. A Secure Enclave key in an SSH agent (Secretive), or SSH from the phone (Blink) | Breaks the "no agent" rule. Passkey SSH keys do not work with agent forwarding, and the macOS SSH server has no security-key support. | Dropped |

## 5. Design

### 5.1 Settings

New table in `facts.toml` of the data root:

```toml
[approval.passkey]
rp_id = "<host>.<tailnet>.ts.net"   # the HTTPS host name of the page; the passkey is bound to it
port = 8765                           # the local port; darzi listens on 127.0.0.1 only
```

No environment variable and no flag replaces these settings (same rule as
`[approval]`). Without this table, the passkey path is off.

### 5.2 Network

- darzi listens on `127.0.0.1:<port>` only, never on another address.
- The owner runs Tailscale Serve on the desktop. It gives the HTTPS name
  `rp_id` and forwards it to the local port. Only the owner's devices in the
  tailnet can open it. A passkey needs HTTPS; this gives it.
- Serve uses port 443, so the origin is `https://<rp_id>` with no port. The
  origin check (5.4) expects exactly this.
- darzi does not start or configure Tailscale. `doctor` only reports (5.7).
- The page also works on the desktop through the same HTTPS name.

### 5.3 Enrollment (one time, the owner)

- `facts passkey enroll` refuses without a terminal (`require_terminal()`, as
  `facts approve`), so only the owner starts it. It starts the server with one
  page: "Make the approval passkey". The owner opens `https://<rp_id>/enroll` and makes a passkey
  (`navigator.credentials.create`, ES256 only, `userVerification: "required"`,
  `residentKey: "required"`).
- The page sends the public key (`response.getPublicKey()`, SPKI DER) to darzi.
  darzi takes the P-256 point and prints one line for `allowed_signers`:
  `owner namespaces="darzi-approval" sk-ecdsa-sha2-nistp256@openssh.com <base64>`,
  with the application string equal to `rp_id`. It also prints the fingerprint
  and the credential id.
- darzi does not write `allowed_signers`. The owner adds the line next to the old
  key, in a reviewed change of the data root. The old key stays, so the old
  approvals stay valid.
- The credential id goes to `facts.toml` (`credential_id`), so the sign page
  asks for this one passkey (`allowCredentials`).
- After the owner adds the line, the owner signs one test record on the phone
  (`facts passkey enroll --test`), and `doctor` lists each key of the signer
  in `allowed_signers` with its fingerprint. The owner sees that the new key
  is the one that signed. (Builder's call, confirmed in review.)

### 5.4 The signature and the verifier

- The record bytes are the same as today (`record_bytes()`).
- The challenge is the SSHSIG "signed data" blob: `"SSHSIG"`, the namespace,
  an empty reserved string, `"sha512"`, and the SHA-512 of the record bytes.
- The page calls `navigator.credentials.get` with this challenge,
  `rpId = rp_id`, `userVerification: "required"`, and the credential id.
- darzi gets `authenticatorData`, `clientDataJSON` and `signature` back. Before
  it writes a file, it checks: `type` is `webauthn.get`; the challenge is the
  expected blob; the origin is `https://<rp_id>`; the rpIdHash is the SHA-256 of
  `rp_id`; the flags have UP and UV. Then it packs the SSHSIG (signature type
  `webauthn-sk-ecdsa-sha2-nistp256@openssh.com`: the ECDSA `r` and `s` from the
  DER signature, flags, counter, origin, `clientDataJSON`, extensions) and writes
  `approval.json` and `approval.json.sig` with the same steps as
  `record_and_sign()`: remove the old pair, write, then run `verify_approval()`
  and remove the pair if it fails.
- **The one change to `verify_approval()`:** after `ssh-keygen` accepts the
  signature, read the signature type from the `.sig` file. If it is a security-key
  type (`sk-*` or `webauthn-sk-*`), the flags byte must have UV (0x04). If not,
  "not approved". A signature from a key file does not change.

### 5.5 Request and approve flow

1. The agent runs `facts approve --request RUN [RUN ...]` (also for a selection).
   It needs no terminal. For each target it runs the same checks as
   `facts approve` (`unreviewable()` and the rest) and computes the content hash.
   It stores a pending request in memory of the server: target, content hash,
   record bytes, the review text (`run_text()` or `selection_text()`), and an
   expiry (30 minutes). It starts the server if it does not run, and prints one
   link: `https://<rp_id>/approve/<request id>`. The request id is random
   (128 bits). darzi computes the record, the hash and the review text from the
   files. It never takes them from the command line or from the agent.
2. The agent sends the link to the owner in the chat. The agent never opens the
   link itself (rule in the apply workflow).
3. The page lists the targets. For each: company and role from `run.yaml`
   (marked "not signed"), the review text, the content hash (first 12
   characters), and an "Approve with passkey" button. One tap gives one passkey
   prompt and signs one target.
4. When darzi gets the assertion, it computes the content hash again from the
   files. If it differs from the hash of the request, it refuses and the page says
   "the run changed after the request; ask for a new link".
5. The page shows the result for each target. The agent checks with
   `facts status` or `facts finalize`, as today.

The server stops when no request is open for 30 minutes. `facts approve
--request` refuses when `[approval.passkey]` is absent.

### 5.6 Rules for the server

- Accept only requests to the host `rp_id` (check `Host` and `Origin`), only on
  `127.0.0.1`.
- Each POST needs the request id and a per-page token. A request id can sign
  each of its targets one time.
- The page is one static HTML file with inline JavaScript, from darzi. No CDN.
- The page escapes all text from the run (`safe()` already removes control
  characters; the page also HTML-escapes).
- No personal data in logs.

### 5.7 doctor

- `[approval.passkey]` absent: no new check.
- Present: `rp_id` is a host name; `allowed_signers` has an `sk-ecdsa` key for
  the signer whose application is `rp_id` (OK) or none (FAIL); the port is free
  or used by a darzi server (OK) or by another program (WARN); Tailscale Serve
  forwards `https://<rp_id>` on port 443 to the port (OK), on another port
  (FAIL), or doctor cannot tell (WARN).
- It lists each key of the signer in `allowed_signers` with its type and
  fingerprint.
- "signer history" lists the fingerprints of signed runs. A run signed by any
  key of the signer in `allowed_signers` is OK; a run with a fingerprint that is
  in no line is a WARN (today: each fingerprint other than the key file is a
  WARN).

### 5.8 Workflow and docs

- `apply.md` step 9: the owner approves with `facts approve RUN` at the desktop,
  or the agent runs `facts approve --request RUN ...` and sends the link. The
  agent never opens an approval link and never clicks in an approval page.
- SPEC.md section 7: the passkey path, the UV check, the server rules.
  Section 15 (Windows): the same Python server; Tailscale exists for Windows.
- README, CHANGELOG.
- The data root (resume-facts) changes its rule 12 in a separate PR: "Only
  the owner's passkey or the passphrase at a terminal signs."

### 5.9 Device rule (decided by the owner: approve on the phone only)

The passkey syncs through the platform keychain (iCloud Keychain), so it is
also on the desktop. The agent can control the desktop browser. It could start
a passkey prompt there for any challenge, and that prompt shows only the site
name, not the run.

Decision: the owner approves on the phone only. The phone is a separate device
that the agent cannot control, so a prompt there appears only after the owner's
own tap on a page that the owner opened. The rule for the owner: cancel each
passkey prompt for `rp_id` on the desktop.

darzi cannot enforce this rule: the signature from the desktop and from the
phone look the same, and the agent has a shell on the desktop. The docs and
the approve page state the rule. A stronger fix (a hardware key without sync,
or approach B) is a later option.

## 6. Tests

- A software authenticator (test code only, with the `cryptography` package as a
  dev dependency) makes passkey assertions.
- Positive: a run and a selection approved through the server; `verify_approval()`
  approves; `finalize` writes the fingerprint of the passkey key.
- Negative: no UV flag; wrong origin; wrong rpIdHash; wrong challenge; another
  credential; content changed between request and assertion; an expired request;
  a second use of a request; a request from another host header; a hand-written
  `.sig` of type `sk-ecdsa` without UV; the passphrase path still works with no
  change.
- A test that no setting or variable skips the UV check.

## 7. Risks and what stays open

- **The page comes from the agent's machine.** The agent runs as the same user as
  darzi. An agent that breaks the rules could change the page or darzi itself.
  This is also true today for the terminal path. The content hash binds the
  signature to the files, but the owner sees what the page shows. The stronger
  fix is approach B.
- **The agent can control the desktop browser** (Claude in Chrome). It could open
  the link and click "Approve", and a Touch ID prompt would appear. The
  workflow rule forbids the agent to open the link, and the owner approves on
  the phone only (5.9). darzi cannot enforce the device rule.
- **One prompt per run.** Five runs need five taps and five Face ID prompts.
- **A real Safari test** (work item 1) is still necessary.

## 8. Left to the builder

- Module layout (for example `runs/passkey.py` for packing and checks,
  `runs/approve_server.py` for the server), and the server library (the standard
  library `http.server` is enough).
- The page design, within 5.5 and 5.6.
- The format of the pending request in memory.
- How `facts approve --request` finds a running server (a lock file in the
  system temporary folder, like G-7).

## 9. Work items

1. Spike with a real passkey: a throwaway page on the owner's tailnet; the
   owner makes a passkey and signs a test record on the iPhone and on the Mac;
   `ssh-keygen -Y verify` accepts both. If it fails, stop and report.
2. `runs/passkey.py`: pack an SSHSIG from an assertion; the UV check in
   `verify_approval()`; tests.
3. Enrollment command and page.
4. The server, `facts approve --request`, the approve page; tests.
5. doctor changes.
6. Workflow, SPEC, README, CHANGELOG.
7. Release (owner-gate).
