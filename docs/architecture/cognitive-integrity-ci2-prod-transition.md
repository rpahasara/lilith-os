# Cognitive Integrity CI2-PROD: the production signer/witness transition to the career-correction release

Status: PREPARED (source, synthetic tests and read-only production observation only). Nothing here has changed a
production host. Each mutating step needs its own owner go; this record authorizes nothing.

Mode: `UPGRADE_CI2_CAREER_CORRECTION_OWNER_PROD`, the production host only. Previous records:
[CI2 DEV transition](cognitive-integrity-ci2-dev-transition.md), [P3 DEV transition](canonical-memory-p3-dev-transition.md).

    contract != authorization;  a staged release != a selected release != an accepted incarnation;  F7 != CI active

## 1. Why a production tool

Every accepted transition tool so far targets a DEV host: the P3 tools target the retired DEV VM, and the CI2 tools
target the DEV container through `systemd-run`. The production signer and witness run OLD under the OWNER_PROD
profile, and no reviewed tool could move them to NEW. CI-1 cannot start until one exists. This change adds one. It is
the accepted P3 tools moved by one reviewed transform (`tests/ci2prod_transform.py`, proven exact by test), which
follows the #478 precedent. It keeps P3's two stop steps, because on production both units are running. It changes
no signer, witness or cryptographic code, no key, credential or owner identity, and no approval mechanism.

## 2. The release (unchanged from CI2 DEV)

OLD is the installed release `88a1168bd41797109772ffce7df7352c1ae40e4c`. NEW is the attested CI2 build
`0e37418856de56e75b95c4b701565a700c438fb7`, the same artifact the DEV transition used and that owner acceptance
covered:

| | Value |
| --- | --- |
| Archive | `2646eda8f6994e330320b5ea3c62f9881bc3811c1147c6fe0206ef1c0cc681a2`, 5392770 bytes |
| Manifest | `bb36e4da5fc6cb8dce0d524932fac4f5e0f99efbdf3b1030f774e7b5273ab669` |
| Builder stamp | `e4f0cff104b23794957481a7d27a4b55fd2462a97c4ececbb33ce7dab04632c0` |
| Attestation | `be58a69794d351ed8debe76492989df59b6b97accde33277b2d5c11c12fca61d` (identity `f8a3ec689f43e6e3182a2fb8f92361cc3e0b389d5caf3e119e92d33456dc411a`) |
| Delta | exactly `lilith_authority_dev/protocol.py` and `lilith_authority_root/cli.py`; the witness payload is unchanged |

`services/authority-dev` is byte-identical between 0e37418 and the current main, so no rebuild is needed. The stage
form verifies:
- the archive against its builder stamp;
- the manifest against the pin;
- the payload against OLD, moved by exactly the contract delta.

Each step re-checks the release pins and the tool pins.

## 3. Production pins (read-only observation, 2026-12-11)

| Fact | Pin |
| --- | --- |
| Host name | `vmi3753642` |
| Host machine id, as its systemd application-specific id for `c2dcc6919c7c4eac80d7417a3c1b7407` (§3.1) | `f1d0941d066c4f19be82b3b03de8ad30` |
| `/etc/lilith-authority-dev/deployment.json` | `8dbb048c59b3c705ac2796d8888fa0dc3bfe6b16526786d06213c2faff0edf3d` (`{"environment":"prod","profile":"OWNER_PROD","schemaVersion":1}`) |
| `lilith-authority-dev.service.d/50-owner-prod.conf` | `31e98523d447e39ab5b24937e72db6db7db1e8feeaae8239ef5bfe5be9252e48` |
| `lilith-authority-dev.service.d/60-after-witness.conf` | `7fcfd4959090937388d55f4dc7233b4aa0d033dbbf4c4adc9904d5a61fbd0629` |
| `lilith-recovery-witness.service.d/50-owner-prod.conf` | `31e98523d447e39ab5b24937e72db6db7db1e8feeaae8239ef5bfe5be9252e48` |
| Ending signer incarnation | `3e0cbb975a59415e87c8590bb967c990` / pid `694`, NRestarts 0 |
| Ending witness incarnation | `62e4fc6f5638443c9e8b97cb2e60a36e` / pid `693`, NRestarts 0 |
| Foreign units | `lilith-core-api.service`, `hermes-gateway.service`, `lilith-first-memory-context.socket` |

The read-only status check was run on production, bound to this identity, through the reviewed installer V1. It
found exactly three facts that the DEV-built installer reads differently. The tool allows each of them only exactly:
- **needrestart drop-in absent.** The installer's `lilith-authority-sensitive.conf` was never installed on this
  host. The finding is allowed only while the file is absent; a changed file is still a STOP.
- **`deployment.json` in `/etc/lilith-authority-dev`.** It is allowed only while the whole profile is exact.
- **OLD's bytecode.** 13 `__pycache__` files written by root on 2026-11-14 are allowed only at their pinned bytes,
  and left in place, so a rollback returns to exactly the tree that runs now.

The authority ledger holds 6 tables (journal 11 records, epoch 1, challenge 2, evidence 2, evidence use 2, meta 1).
At rest it is the database file alone (no `-wal` / `-shm`: the signer holds no open connection); its last write was
2026-11-14.

### 3.1 The machine id is pinned only as a derived identifier

systemd treats `/etc/machine-id` as confidential and asks that anything exposed be an application-specific
derivation. The tools therefore pin only `systemd-id128 machine-id --app-specific=c2dcc6919c7c4eac80d7417a3c1b7407`:
HMAC-SHA256 keyed by the machine id over that application id, formatted as a v4 UUID, which cannot be reversed or
correlated with other uses of the machine id.
- **Route guard.** The guard runs that command on the host and compares the result, before any command. The raw id
  never enters the command line or the output.
- **Stage tool.** The stage tool reads the machine id on the host, derives it the same way, and binds the installer
  V1's own host check to it only on an exact match. Otherwise the installer refuses `NOT_DEV_HOST`.
- **Verification.** The derivation was checked against `systemd-id128` on the production host (read-only), and on a
  synthetic id, which is the test vector.

The hostname, the `deployment.json` bytes, the unit drop-ins, the SSH host-key pin and every fail-closed identity
check are unchanged.

**Earlier exposure.** The raw production machine id was committed in this branch's first commits:
- commits `b0370a1` through `afcdce7` (pull request #488, public from 2026-12-11);
- in `tools/ci2prod_release_stages.py`, `tests/ci2prod_transform.py`, `tests/test_ci2prod_transition.py` and this
  record.

It was removed by the independent review's finding 1. History is not rewritten, and the production machine id is not
rotated. Either would need a separate owner decision; rotating it would also change the derived pin.

## 4. What the tools do

| File | Role |
| --- | --- |
| `tools/ci2prod_release_stages.py` | root on production: `ci2p-status`, `ci2p-stage`, `ci2p-select`, `ci2p-retire-old`, and the rollback forms `ci2p-unselect` and `ci2p-unstage` |
| `tools/ci2prod_operator.py` | owner laptop: route, pins, status, preflight, render, 7 forward steps, 6 rollback steps, verify, verify-rollback, accept |
| `tests/ci2prod_transform.py` | the complete difference from the P3 tools |
| `tests/test_ci2prod_transition.py` | the synthetic production tests (§6) |

**Binding.** Every remote command is guarded twice:
- **Route.** The route checks the hostname, the machine id and the `deployment.json` bytes before anything runs
  (exit 97 otherwise).
- **Stage tool.** The stage tool binds the installer's host check to the production identity. Every status requires
  the profile byte-exact, otherwise `FS_PROD_PROFILE_NOT_EXACT`. The tool never writes the profile.

**Route.** The route uses the owner's existing SSH login and `sudo -n`, from a local route file
(`LILITH_CI2PROD_ROUTE`) whose SHA-256 every go names. The commands are the reviewed P3 / E-22 ones:
- `sudo -n /usr/bin/systemctl stop|start lilith-authority-dev.service[ lilith-authority-dev.socket]`;
- `sudo -n /usr/bin/systemctl stop|start lilith-recovery-witness.service[ …sockets]`;
- the pinned BOOT stdin bundle for the stage tool.

**Forward ladder (P3, unchanged).**

| Phase | Releases | Selector | Signer | Witness |
| --- | --- | --- | --- | --- |
| F0_OLD_EXACT | {OLD} | OLD | ending | ending |
| F1_NEW_STAGED | {OLD, NEW} | OLD | ending | ending |
| F2_SIGNER_STOPPED | {OLD, NEW} | OLD | – | ending |
| F3_WITNESS_STOPPED | {OLD, NEW} | OLD | – | – |
| F4_NEW_SELECTED | {OLD, NEW} | NEW | – | – |
| F5_WITNESS_RUNNING | {OLD, NEW} | NEW | – | NEW |
| F6_SIGNER_RUNNING | {OLD, NEW} | NEW | NEW | NEW |
| F7_OLD_RETIRED | {NEW} | NEW | NEW | NEW |

How each step runs:
- Each step consumes one owner go, which must be the canonical text that `render` produces. The go names the
  operator, control commit, route file, preflight record and latest status SHA-256.
- A fresh read-only gate must show the exact pre-phase.
- One marker, then one remote invocation, then one read-only post status.
- There is never a retry.
- The witness starts first, then the signer, each with the owner's verbatim acceptance in between.
- `verify` judges every replacement against the preflight baseline. The baseline covers K-WIT and K-PAN metadata,
  the Privacy anchor chain, foreign unit incarnations, the profile, and every ledger record.

**Ledger preservation.** Each status reads per-record SHA-256s of the authority ledger from one consistent snapshot
held in memory. The ledger is never opened for writing and never copied to disk:
- **At rest** (the database alone, the usual production state): the database bytes are read twice, each read with
  its inode, size and modification time. The snapshot is used only when both reads are identical and no `-wal` or
  `-shm` appeared. A concurrent write or checkpoint changes the bytes and makes the status `LEDGER_UNREADABLE`.
- **With a live WAL:** the approved P5 mechanism (`a4_backup.py`): a `mode=ro` connection and SQLite's online backup
  API into memory. That is one read transaction, so SQLite guarantees the snapshot is a single commit.
- **Any other shape** (one of the two files only, a symlink, an added file) is unreadable. A snapshot must also pass
  `PRAGMA quick_check`.

A replacement or a rollback is verified only when every record of the preflight baseline is still present:
- Records stay byte-equal, except where the ledger's own update triggers let a column move. That covers the
  challenge state until terminal, and the challenge's evidence id once from NULL. For an evidence use it covers the
  state, admission id and revision id until terminal, and the reconciliation outcome.
- Every other column stays byte-equal: identifiers, epochs, signed evidence digests, recovery epochs and proposal
  references. So does every column of a terminal record.
- A changed column set is a loss.

New records written by the new signer are legitimate and are kept.

**Failed units.** A unit whose start failed, with no main process and every socket down, is FAILED. It counts as
stopped for the selector. A unit in between states (for example deactivating) remains a STOP for every step.

**Rollback (new; each step once, under its own owner go).**

| Step | Moves | Effect |
| --- | --- | --- |
| `rollback-stop-signer` | F6 -> F5 | the NEW signer stops (reviewed stop command) |
| `rollback-stop-witness` | F5 -> F4 | the NEW witness stops (reviewed stop command) |
| `rollback-unselect` | F4 -> F3 | `current -> releases/OLD` (clears a select's leftover temporary) |
| `rollback-start-witness` | F3 -> R2 | the witness starts from OLD (one K-WIT and one K-PAN load) |
| `rollback-start-signer` | R2 -> R1, F2 -> R1W | the signer starts from OLD (one K-ACT load) |
| `rollback-unstage` | F1 -> F0, R1 -> R0, R1W -> R0W, F0 -> F0 | removes `releases/NEW` and any staging residue; only while current points to OLD and no process uses NEW |

R-phases name what is running, not how it got there. R2 means the witness was restarted on OLD; R1 means both were
restarted; R0 and R0W mean OLD only, with both units or the signer alone as replacement incarnations. A restart
outside a rollback is therefore never an F-phase.

How rollback steps are gated:
- Rollback steps judge the phase with only the residue of an interrupted stage or select set aside: NEW's staging
  directory or the selector temporary.
- Every other failure remains a STOP.
- Once a rollback step has run, no forward step can run (`ROLLBACK_STARTED`).
- `verify-rollback` is read-only. It passes only for:
  - OLD alone, with current pointing to OLD and no residue;
  - both units running on OLD with their credentials;
  - every baseline boundary unchanged;
  - every baseline ledger record preserved.
- The restored incarnations become a baseline only through a reviewed re-pin.

## 5. CI-1 production transition plan (each numbered step needs its own owner go)

The plan uses the existing approved implementation; nothing is scheduled by this record. The exclusion windows
02:15–02:45, 05:45–07:15 and 16:15–16:45 UTC apply. 05:45–07:15 also covers the daily unattended-upgrade run.

0. **Preparation, separately authorized:**
   - P5 pre-change backup (`a4_backup.py backup --pre-change ci`), then its verification. P5 covers the Core API
     database and the learning ledger only, **not** the authority ledger, witness, Privacy anchor or authority
     configuration. Their protection is listed below and is confirmed separately before CI-1.
   - C1–C8 baseline.
   - The venv prerequisite (§7.3).
   - Transfer of the archive and builder stamp to `/root/lilith-ci2prod-transfer`, verified there against
     `2646eda8…` / `e4f0cff1…`.
1. `preflight` (read-only): F0 exact. This means:
   - the pinned incarnations, profile and credentials;
   - the anchor directory and witness units;
   - a readable ledger and the venv prerequisite.

   It records the baseline.
2. `stage` (F0 -> F1). Nothing stops; production keeps running OLD.
3. `stop-signer` (F1 -> F2), then `stop-witness` (F2 -> F3). The signer is unavailable from here until F6.
4. `select` (F3 -> F4).
5. `start-witness` (F4 -> F5), then `verify WITNESS`, then the owner's verbatim witness acceptance.
6. `start-signer` (F5 -> F6), then `verify SIGNER`, then the owner's verbatim signer acceptance.
7. C1–C8 after the transition. `retire` (F6 -> F7) is a later, separate go. While OLD is kept, every phase before
   F7 has a rollback.

**Authority recovery protection (read-only confirmation, 2026-12-11).** Two existing copies cover the authority
state, and P5 is neither of them:
- **On-host copy.** The byte copy taken at the 2026-11-14 WAL conversion (root-only, on the production host) is
  logically equal, table by table, to the live ledger. It was compared from in-memory snapshots, and the ledger has
  not been written since.
- **Off-server archives.** The owner-held encrypted archives of the 2026-11-14 migration cover the ledger (journal
  sequence 11), the witness, the Privacy anchor chain and `/etc/lilith-authority-*`. None of these has changed since.
  Their contents can be checked only with the owner's key, which these tools never touch.

The on-host copy is not independent of the host. A fresh encrypted copy of the authority state before CI-1 is the
separately approved backup extension, not part of P5 or of these tools.

On any STOP:
- First, a read-only status.
- Then the rollback from the observed phase, step by step, each under its own go.
- Then `verify-rollback` and C1–C8.

Interruption of the operator (process killed, network lost) leaves the marker consumed and the ladder stopped. The
host is in whatever exact phase the read-only status shows, and the rollback starts there.

CI-2 is separate and follows CI-1's acceptance, using the approved CI-4/CI-5 implementation:
- the OWNER_PROD host tree with the career-correction form;
- the production correction client file;
- the two Core API configuration lines and one Core API restart;
- the web release from main.

Each has an independent rollback for the API and for the web. These preconditions are kept:
- general write-token refusal and commit-credential-only refusal;
- owner approval for every real career correction;
- the learning worker disabled and never run.

None of CI-2 is in this change.

**Outstanding P7 enforcement item.** With loopback trust in observe mode, an untokened loopback read of the
correction review list is answered. It is not an apply path. P7 (loopback enforcement) must close it. Until then it
is neither broadened nor exposed through the web.

## 6. Synthetic validation (`tests/test_ci2prod_transition.py`)

Every identity in the tests is synthetic:
- the hostname and machine id;
- the profile bytes;
- the running incarnations;
- the OLD bytecode;
- a real SQLite ledger with append-only triggers.

The stage tool runs for real on the E-23 fake-systemd root. Every operator BOOT bundle reaches the real stage tool.

| Owner requirement | Tests |
| --- | --- |
| Incorrect server identity | every form refuses `NOT_DEV_HOST` (hostname or machine id); the operator preflight STOPs on the route guard's exit 97; the route guard names host, machine id and profile |
| Incorrect production profile | a changed `deployment.json`, a missing drop-in or an extra drop-in is `FS_PROD_PROFILE_NOT_EXACT` in every phase and refuses the stage; preflight STOP |
| Incorrect release or artifact hash | wrong manifest pin, a tampered archive, a wrong NEW or OLD, an operator with another pin: refused before any write |
| Missing owner authorization | a forged or other-step go, a step out of order, a rollback go without its pre-phase, a signer start before the witness acceptance: refused, nothing mutated, no marker |
| Signer or witness shutdown failure | the stop fails: a STOP with no retry; rollback from F1 (unstage) or F2 (signer restart on OLD, unstage) and verified |
| Partial transition failure | an interrupted stage leaves its staging directory: STOP; `rollback-unstage` clears it; verified |
| Restart failure | the witness or signer start fails (FAILED): rollback through unselect, restarts on OLD, unstage; verified |
| Interrupted execution | the operator is interrupted after a select, and after a rollback unselect: the ladder blocks (`ATTEMPT_ALREADY_CONSUMED`, `STEP_INVALID`), and the rollback proceeds from the observed phase |
| Successful rollback | from every phase F1–F6 (stage level), and the full operator rollback from F6 with verification |
| Preservation of signed authority records | the full ladder and every rollback write no ledger, custody, credential, anchor or profile byte; a record written by the NEW signer survives rollback; a lost or changed signed record is never verified or accepted; an immutable column of a stateful record (evidence digest, recovery epoch, proposal reference, ledger epoch, a set evidence id, any column of a terminal record) changed is a loss, the trigger-allowed moves are not; the rules are bound to `ledger.py`'s terminal sets and columns |
| Consistent ledger observation | at rest and with a live WAL the snapshot adds, removes and changes no ledger file; a write, a checkpoint or a WAL appearing between the two at-rest reads is unreadable; snapshots taken while a concurrent writer commits and checkpoints (passive and truncating) are each a single commit, or unreadable, never torn |
| Host identifier confidentiality | the machine id derivation equals `systemd-id128` (recorded vector); the stage tool binds only an exact derivation (a wrong, malformed or missing id: `NOT_DEV_HOST`); the route reads no raw id |

`TransformTests` prove the tools are the P3 tools moved by exactly the transform. `PinTests` bind every production
pin to this record, and assert:
- the stage tool never starts, stops or reloads a unit, or writes a file through its own I/O;
- no address or login appears in the tools or this record.

## 7. Limitations: what cannot be validated outside production

1. **Real systemd timing.** Stop and start behaviour, socket handling and the failed state are exercised only
   against fakes. The stop path was last exercised live in the P3 DEV transition; the start path in the CI2 DEV
   window. A unit stuck between states is a STOP that no step acts on. systemd's stop timeout ends it as stopped
   or failed, after which the rollback applies.
2. **Unattended upgrades may restart the units.** The production host has no needrestart drop-in, so an
   unattended upgrade can restart the signer and witness, as it did on 2026-12-08. Automatic updates stay enabled
   by owner decision.
   - Before the window, a restart changes the ending incarnations: the preflight STOPs and the pins move only by a
     reviewed change.
   - During the window, a restart is `FS_ENDING_INCARNATION_CHANGED` or an R-phase, and the owner adjudicates.
3. **Venv prerequisite.** `python3.12-venv` is not installed on production. `ensurepip` is absent, so the stage
   would fail. The tool checks this and refuses before writing anything. Installing the pinned packages is a
   separate, owner-approved preparation step, as the DEV window's T0 step was. The packages must match the
   installed `python3.12` (3.12.3-1ubuntu0.18):
   - `python3.12-venv` 3.12.3-1ubuntu0.18;
   - `python3-pip-whl` 24.0+dfsg-1ubuntu1.3;
   - `python3-setuptools-whl` 68.1.2-2ubuntu1.2.

   Read-only preparation on 2026-12-11 found:
   - **Python and the packages.** `python3.12` is 3.12.3-1ubuntu0.18, `ensurepip` is absent, and none of the three
     packages is installed.
   - **Signed metadata.** The apt `InRelease` files verify against the Ubuntu archive keyring (`gpgv`). The
     `noble-updates` and `noble-security` package indexes are the ones those signed files name. Both list exactly
     these versions:
     - `python3.12-venv`: 5682 bytes, `252099298ac464b0083303796cecd34e9e37021ed3aff4f41685f59a6f6d7999`;
     - `python3-pip-whl`: 1706638 bytes, `4b7c50db8f261b208c1d9cde8db148c1f682cc516957b986ada5088cfcee1359`;
     - `python3-setuptools-whl`: 716284 bytes, `edfa94cc1f6a33af99cfaf6ebfe35dbcd9c4bdd8555b90c0d8e78479faf5c8f0`.
   - **Simulation.** `apt-get -s` installs these 3 new packages: 0 upgraded, 0 removed.
   - **Pending restarts.** needrestart (list only) reports no service restart pending.
   - **Units.** The signer and witness incarnations are still the pinned ones.
   - **Automatic updates.** Unattended upgrades stay enabled. They take the security origins only, so the 16 pending
     `noble-updates` upgrades (systemd 255.4-1ubuntu8.19 among them) are not installed by them.

   The proposed install takes the debs by those hashes and installs them with `dpkg -i`, as the DEV window's T0
   step did. That runs no apt hook, so needrestart is never invoked. Afterwards it re-checks `ensurepip`, both unit
   incarnations and the unchanged upgradable list. It runs only under its own owner go.
4. **Ledger snapshot.** On production the ledger rests as one file, so a status taken while the signer happens to
   write is `LEDGER_UNREADABLE` (fail-closed) and is simply taken again. The rare race in which the signer's last
   connection closes exactly while a live-WAL snapshot opens could leave the empty `-wal` / `-shm` files that any
   SQLite reader may create. The snapshot then reports unreadable (its listing check) and the files are harmless to
   SQLite. A reader with a live WAL also takes part in SQLite's shared-memory locking, like the signer's own reads.
5. **No rollback after F7.** After `retire` (F7), OLD is gone and returning needs a new transition. Retire only
   after both acceptances and the CI-2 acceptance, by the owner's separate go.
6. **Credentials are reloaded, not moved.** The tools never read, move or change a credential, key or the owner's
   offline material. systemd reloads the same custodied blobs (K-WIT, K-PAN, K-ACT) at each start.
7. **Host identifiers in the public repository.** The production hostname and the derived machine id are recorded
   here. The raw machine id is not, apart from the earlier exposure recorded in §3.1. The route values (address,
   login, key paths) are not recorded.
8. **Protocol behaviour.** The replacement signer's career-correction protocol is verified by owner acceptance and
   the CI-2 steps, not by this tool.
