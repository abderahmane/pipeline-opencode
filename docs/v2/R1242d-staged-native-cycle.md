# R12.4.2d — Staged synthetic ECC cycle

Base tree: `49656a37e99387b848e1f49b1d7c195d14bf81bd` (R12.4.2c).

This increment reuses the qualified parent/child route, original ECC command
expansion witnesses and pinned native OpenCode image. It adds a **scripted**
six-stage fixture, not a general autonomous developer or real audit. No
provider endpoint is contacted, no credentials are read, and no real issue
or repository is loaded. No V1 or production policy changes.

| Stage | Command | Native child effect | Controller gate |
|---|---|---|---|
| author | /tdd | edit declaration from empty to `2:4` | RED (zero returns 0) |
| implement | /tdd | change zero to abs-double | GREEN |
| refactor | /tdd | change abs-double to abs-add | GREEN and equivalence for -10 through 10 |
| audit | /code-review | read only | negative input -2 fails expected -4 |
| correct | /tdd | change abs-add to add | both assertions pass |
| reaudit | /code-review | read only | both assertions pass |

The synthetic `canary.txt` contains a small declarative operation and a test
specification, not executable agent-written code. Only exact enumerated public
states are admitted. The controller evaluates assertions using a fixed small
interpreter, without executing arbitrary code. The child edits the declaration
through the native edit tool with the original path-only permission. The
controller freezes the test digest after authoring; it must remain identical
through the last stage. The initial test intentionally misses negative inputs.
The controller's negative-input assertion acts as the scripted review gate;
this is not an independent model review or model-generated correction.

Every stage has a fresh disposable volume, exact verified input/output bytes,
independently reconciled parent and child sessions, original ECC expansion,
route ledger, archive scan and mode checks. The next stage is seeded with the
same exact bytes as the prior verified export; arbitrary exports are never
reused or applied. The existing per-case fixture quota is not increased and
no LIVE budget changes. Stop on the first failure; partial evidence never
promotes the overall verdict. The new CI job is required before LIVE jobs.

## Operator verification

After pushing the patch, check the ten automatic jobs in
`quality-v2-maintenance`. The new `gateway-native-cycle-fixture` job must emit
`FIXTURE_NATIVE_STAGED_CYCLE_PASS` with six successful stages, RED in author,
GREEN in all later stages, unchanged test digest, bounded refactor equivalence,
`CHANGES_REQUIRED` in audit and `ACCEPTED` in reaudit, and no real inference.
The summary is uploaded even on failure. No new environment variable or
secret. Do not dispatch LIVE for this increment.

`native_ecc_commands_qualified`, `tdd_cycle_qualified`,
`audit_independence_proven`, `live_admission`, `production_ready` remain false.
This fixture is a staging milestone toward the full autonomous ECC cycle:
actual source/test authoring, a single ongoing orchestrator session, real
review decisions, and LIVE multi-agent orchestration remain unqualified.
