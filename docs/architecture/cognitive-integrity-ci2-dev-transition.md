# Cognitive Integrity CI2: the DEV signer/witness transition to the career-correction release

Status: PREPARED (source and offline evidence only). Nothing here has run on a host. Each mutating step needs its own
owner go; this record authorizes nothing.

Mode: `UPGRADE_CI2_CAREER_CORRECTION_DEV_SYNTHETIC`, the DEV container only. Previous record:
[P3 DEV transition](canonical-memory-p3-dev-transition.md).

    contract != authorization;  a staged release != a selected release != an accepted incarnation;  DEV F7 != PROD

## 1. The release

OLD is the installed P3 release `88a1168bd41797109772ffce7df7352c1ae40e4c` (archive `53ae457b…`). NEW is the
independently attested build of the #477 merge into main, `0e37418856de56e75b95c4b701565a700c438fb7`, built with
the accepted V3 builder and wheelhouse on Windows (A) and WSL Ubuntu-24.04 (B).

| | Value |
| --- | --- |
| Archive | `2646eda8f6994e330320b5ea3c62f9881bc3811c1147c6fe0206ef1c0cc681a2`, 5392770 bytes (A = B) |
| Manifest | `bb36e4da5fc6cb8dce0d524932fac4f5e0f99efbdf3b1030f774e7b5273ab669` |
| Builder stamp | `e4f0cff104b23794957481a7d27a4b55fd2462a97c4ececbb33ce7dab04632c0` |
| Identity | `f8a3ec689f43e6e3182a2fb8f92361cc3e0b389d5caf3e119e92d33456dc411a` |
| Attestation | REPRODUCED `be58a69794d351ed8debe76492989df59b6b97accde33277b2d5c11c12fca61d`; `check` PASS on both archives |
| Recipe | `da88093a5345bed908a11a3ecfa1dc15cb801324857d2349a96ec7dc458574db` |
| Release digests | authority `8e3e6d41e0f7e41d24fe0b51d7a2990adb859b2441fd9ebf320f541fbb0cb1fe`; witness `ccc9c5bfed6e2fcba0b584d364deb578232d4429bfbb8657eb4049ac3ec6c790` (unchanged) |
| Evidence | `EVIDENCE-SHA256SUMS` `6992636cc3bf92e62a73091b039f796cf47ca7ad786d654e1e57b319b4d9c17a` (owner workstation, not in Git) |

**Delta against OLD.** Exactly two members, plus the release manifest. Nothing is added or removed; units, tmpfiles,
CLIs, the lock, the wheels and every recovery-witness member are byte-identical, so archive layout v3 and
`install_authority_dev_v3` apply unchanged.

| Member | OLD | NEW |
| --- | --- | --- |
| `lilith_authority_dev/protocol.py` (the career-correction purpose) | `8a082a125e0d9d2a2b3f79e6629f68463799f6530ba93e9e83461b7d210ff829` | `f4adc0b5822a1d84637c29fc664659ad4a69745cf2eed523b06dff9e25e48ada` |
| `lilith_authority_root/cli.py` (the commit-credential bridge form) | `33db13e60562af6ff59651bf83f916d5335968ca33dfe81015e073b63d9af94c` | `afb551d8b0f1b0f8dd0abb6dfedcafb4e60043e32a2d710252a07e66d0eb11f7` |

The witness payload does not change, but the witness unit follows the shared `current` selector, so it starts from
NEW before the signer, in the P3 order.

**No PROD.** The DEV host has no `/etc/lilith-authority-dev/deployment.json`, so NEW runs DEV_SYNTHETIC there. The
CI2 tools contain no PROD name, path, key ID or environment variable, and no route value (test-proven). No key,
credential, custody record, registry or ledger is created or changed.

## 2. The host and the route

DEV now runs in the `lilith-dev` container (machine id `f37c52d936fd4290a47642469275d4ef`), not on `lilith-dev-01`.
The route is the owner's SSH login with its ed25519 host key pinned, then `systemd-run -M lilith-dev --pipe --wait`,
which runs as root inside the container; every command is also guarded by the container's hostname and machine id.
The client, identity, known-hosts file and pins live in a local route file named by `LILITH_CI2_ROUTE`, never in
this repository. The operator checks the route before every launch and each go names the route file's SHA-256.

For the call, the stage tool binds installer V1 to the container (`dev_container`). This changes three things:

- the DEV identity is the container's;
- the container has no sudo binary, so the service account's sudo check gets the denial answer it requires;
- with no needrestart installed, `NEEDRESTART_CONTROL_CHANGED` restates a fact and is allowed. If any needrestart path
  exists, it stays a failure.

Installer V1 itself is byte-unchanged; outside the call its own pins apply. The start commands run without the
`sudo -n` prefix, because the route is already root.

## 3. The phases (option (a), owner decision 2026-12-08)

The container restarted after P3, and the signer and witness are static units, so both have been stopped since the
boot. The transition starts from that state. It never stops or restarts a unit:

| Phase | State |
| --- | --- |
| `F0_OLD_STOPPED` | OLD only, selected; signer and witness stopped and not run since the boot (incarnation `""` / `0`) |
| `F1_NEW_STAGED` | NEW staged beside OLD |
| `F4_NEW_SELECTED` | `current` → NEW; both units still stopped |
| `F5_WITNESS_RUNNING` | the witness runs from NEW (one start) |
| `F6_SIGNER_RUNNING` | the signer runs from NEW (one start) |
| `F7_OLD_RETIRED` | OLD removed; only the accepted replacements use NEW |

P3's two stop steps are replaced by read-only checks, `ci2_operator check SIGNER|WITNESS`. Each is recorded once,
after STAGE, and confirms that the unit is stopped and has no invocation since the boot. The SELECT go names both
check records. A unit that has run since the boot is `FS_ENDING_INCARNATION_CHANGED`, a STOP.

## 4. The tools

| File | Role |
| --- | --- |
| `tools/ci2_signer_upgrade.py` | the contract: OLD, NEW, attestation record, the 2-member delta, `ready_to_transition()` True |
| `tools/ci2_release_stages.py` | `ci2-status` / `ci2-stage` / `ci2-select` / `ci2-retire-old` (root in the container, BOOT-bundled) |
| `tools/ci2_operator.py` | the owner-laptop operator: route, pins, status, preflight, checks, render, five steps, verify, accept, and the recovery R1 `rebaseline` |
| `tests/ci2_transform.py` | the complete difference from the P3 tools |

The stage tool and the operator are the accepted P3 tools moved by `ci2_transform`; the P3 files are byte-unchanged
(test-proven). Steps, in order: STAGE, SELECT, WITNESS_START, SIGNER_START, RETIRE. Witness and signer acceptance
come between the starts, as in P3.

## 5. Evidence

`tests/test_ci2_transition.py` runs the real stage tool on the E-23 fake-systemd root in the container shape:

- the full F0 → F7 rehearsal, with custody, ledger, witness state and the anchor chain untouched;
- the mocked operator end to end, with the mutations exactly stage, select, the witness start, the signer start and
  retire;
- every stop and refusal;
- the route checks;
- the transform proof and the pins.

It also proves the delta from the Git bytes of both commits.

## 6. Recovery R1 (owner decision 2026-12-08)

Window A ran on 2026-12-08 and reached F5: the replacement witness was verified. About 40 minutes later the host's
daily automatic security upgrade restarted the `lilith-dev` container, as it had on 2026-12-03. The witness stopped
with the container's clean shutdown, and the container came back at F4: NEW selected, the signer and witness stopped and
not run since the boot. The ledger, the owner registration, K-WIT, K-PAN, the Privacy anchor and the signer
credentials were unchanged. Only two foreign incarnations changed: the Core API service and the broker socket.

The accepted tools had no path back to F5. WITNESS_START is single-use in its record directory, and every verification
compares the foreign units with the preflight baseline. The recovery adds one read-only operator form:

- `rebaseline <repo> <old-workdir> <workdir>` needs a new, empty record directory and an old one that reached SELECT,
  with both stopped-state checks confirmed, no witness acceptance and no signer start;
- it carries the old directory's STAGE and SELECT records, both checks, the preflight and the observations up to the
  SELECT post status, byte-exact, and leaves the old directory as it is;
- it records one new baseline from a fresh F4 status. The signer and witness must be stopped and not run since the
  boot; K-WIT, K-PAN, the anchor and the signer credentials must equal the preflight's; every foreign unit must be in
  its preflight state. Only the foreign incarnations may differ, and the record keeps the ones they replace.

The witness then starts once more under its own go, in the new directory, and every later step and verification judges
against the new baseline. The tests cover the recovery end to end (F4 → F7 in the new directory, the old directory
unchanged) and its stops: a unit that ran since the boot, a changed anchor, a foreign unit in another state, a
non-empty or reused directory, and an old directory past the witness acceptance.
