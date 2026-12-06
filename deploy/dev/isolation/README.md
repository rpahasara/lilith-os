# A1 isolation harness (DEV only)

Measures same-host security boundaries between an agent identity and a protected write service, using
**synthetic** users, credentials and databases only. It never reads or changes a real LILITH database,
token, unit or user, and never prints secret values.

- `a1_target.py`: synthetic protected-write service with two postures (`baseline`: shared identity;
  `reference`: the isolation controls the Phase A work is expected to deliver).
- `a1_probes.py`: 14 non-destructive probes run as the agent identity (environment, credential
  directory, database read/write, unauthenticated and agent-token writes, self-approval, approval
  replay, approver key, sudo, signalling, unit restart, process memory, service-code modification).
  Inconclusive outcomes (no connection, missing object) are reported as N/A and never count as a pass.
- `a1_harness.py`: root orchestrator for a disposable systemd host (the DEV container). Creates
  throw-away users `a1-agent`, `a1-core`, `a1-approver`, runs both profiles, then removes everything and
  verifies nothing is left. It refuses to run outside an allowed container host, over existing `a1-*`
  users or units, or on busy ports; probes refuse any path, unit or pid that is not a harness fixture.
- `test_a1_harness.py`: offline tests (no root, no systemd).

```
python3 -m unittest test_a1_harness          # anywhere
sudo python3 a1_harness.py run               # DEV container only; exit 0 = every probe as expected
sudo python3 a1_harness.py observe           # read-only posture facts of the host (no secrets)
```

Regression rule: every Phase A change must keep `reference` at 14/14 REFUSED, and the real DEV services
must be measured with the same probes before any PROD change. Results are kept privately, not in this
repository.
