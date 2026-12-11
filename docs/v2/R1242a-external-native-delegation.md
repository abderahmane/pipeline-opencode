# R12.4.2a — external native delegation (offline first increment)

Base tree: `3bb9e2d62828a1ce34b4f515737db8de92cb7f41` (R12.4.1).

The previous LIVE canaries exercised one primary session per role. This patch
adds the first external-transport parent/child exercise. It deliberately reuses
the existing pinned G3 native configuration, work-volume guards, session
reader and verdict. No production paths or image pins change.

Two fixed cases run automatically in `gateway-native-delegation-fixture`:

* `developer-edit`: the native parent delegates to its developer child, which
  edits only the public canary. The final export and observed edit must agree.
* `auditor-read`: the parent delegates to its auditor child, with a read-only
  worktree; the canary must remain unchanged.

The host's existing external transport transforms nonstreaming fixture
responses back to the native wire protocol, with route and usage validation.
Distinct fake role/model IDs are mapped to the exact fixture; only the expected
subagent and exact leaf tool arguments are emitted. No external HTTP request,
sidecar, provider credential or real issue is involved. The historical G3
12-call total applies only to each offline case, with at most six calls per
fake route. This does **not** alter the six-attempt real LIVE limit or prove
account-wide quotas. The report cross-checks local budget, gateway ledger and
fixture quota per role. Two native sessions with a correlated child and
independently read store are required for each PASS. A missing/failed case,
wrong model, partial proof, or incomplete accounting blocks the campaign.

## Operator

Apply only the incremental patch, on the exact base above. Push the branch
`opencode-v2-freellmapi`. Eight automatic checks are expected (the previous
seven plus `gateway-native-delegation-fixture`). No new secret, environment
variable, or manual LIVE run is needed for this increment. Keep the R12.4.1
role routes. The new job is a prerequisite of subsequent manual LIVE runs.

Open the new job's summary or download `gateway-native-delegation-fixture-*`.
The expected status is `FIXTURE_NATIVE_DELEGATION_PASS`, both cases `PASS`,
`session.sessions=2`, `session.independent_reader=true`, `external_transport.status=PASS`,
`real_inference_calls=0`. A skipped job is not a qualification.

## Still outstanding

This is **not** the whole R12.4.2: original ECC command registration/invocation
with external routing, complete host-observed RED/GREEN/REFACTOR, audit repair
loop, actual FreeLLMAPI multi-agent inference and independent audit remain
separate work. No actual native Docker run was performed in the development
container. The new GitHub job is the integration proof to obtain; local Python
regression tests are not that proof. Production admission remains disabled.
