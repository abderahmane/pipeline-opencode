# R12.5.0 — deliverable staged LIVE pilot

> Historical instructions. For current staged LIVE commands, use
> [R12.6.2](R1262-qualified-live.md), which requires fresh qualified resources.

Base tree: `d0f9c7389ad3c63154321830435248b89a07f251`.

## Scope

This patch delivers a single operator command for seven consecutive **real
model** sessions through pinned FreeLLMAPI/Groq on a trusted persistent Linux
Docker host. Native OpenCode runs the planner (20B), developer (20B) and
code-reviewer (120B). Every session is independent, with the exact previous
public archive transferred through the host-local SQLite registry. The test
is a bounded declarative public example. The controller prescribes the test,
implementation and refactor, evaluates RED/GREEN and the signed-input defect,
and verifies actual review verdicts from the auditor's reconciled session.
The model must report CHANGES_REQUIRED on the defective example and ACCEPTED
on the corrected one. An incorrect verdict blocks the cycle. The receipt
binds each sealed native run, input/export hash, evidence hash and required
model-result hash; no agent can write the registry. No arbitrary agent code
is executed on the host. A failed claim is not reusable.

This is **not** autonomous ECC orchestration: there is no LIVE parent-child
subagent delegation, no native `/tdd` or `/code-review` command execution in
this new LIVE path, no independently authored arbitrary test, no real issue,
no publication and no production admission. The existing ECC fixture path
is unchanged. Neither different models on Groq nor distinct sessions prove
independence of audit, cost or provider-internal attempts. No `PASS` report
is asserted until the actual host run succeeds. All protected admission
flags remain false and `pilot_only` remains true.

## 1. GitHub qualification (no credentials, no LIVE)

Apply the incremental patch to the exact branch and push. Require the ten
existing automatic CI controls. `gateway-regression` includes the new
campaign contract tests; the existing native fixtures remain mandatory.
`gateway-native-live` is not needed for this release and must not run on push.
Ruff/mypy and Docker execution must be validated by CI. No new GitHub secret,
variable, runner or workflow is required.

## 2. WorkBuddy qualification (operator-only, after CI passes)

Use **one dedicated persistent trusted Linux Docker host**, one service user
and one persistent private HOME, with Python 3.11+ and the locked project
dependencies, the existing pinned images, working Docker and the reviewed
sudo chown operation for sidecar state. Verify these prerequisites before
running any LIVE test. Do not run on the Mac directly or on GitHub-hosted
runners. The host needs the same isolated Groq account, provided securely
by the operator: the existing `V2_GATEWAY_IMAGE`, `V2_GATEWAY_PROVIDER`,
`V2_GATEWAY_MODEL`, `V2_GATEWAY_REQUEST_MODEL`, `V2_GATEWAY_ENV_FILE` and
`V2_FREELLMAPI_ROLE_ROUTES` in the controller environment. GitHub environment
secrets do not automatically transfer to WorkBuddy. Do not put keys in a
prompt, chat, archive, command arguments or Git. Do not use
`V2_GATEWAY_API_KEY` or `V2_GATEWAY_STATE_B64`: bootstrap only. Use existing
role map: developer and orchestrator 20B, auditor 120B. `V2_FREELLMAPI_PILOT_ROLE`
is not used by this campaign. No new secret format.

From the exact qualified checkout, after explicit confirmation of the
isolated free-only account and its current limits, run once:

```sh
out="$HOME/v2-live-cycle-$(date -u +%Y%m%dT%H%M%SZ)"
python -m scripts.v2_live_cycle --trusted-local-host \
  --confirm-isolated-free-account --out "$out"
```

The shared local Groq quota is at most 100 reservations per UTC day, including
failures, with one in-flight call per native session and the existing 240 s
budget. The campaign checks the lower bound of seven remaining reservations;
actual needs may be higher. It must complete in one UTC day. Provider limits
may be lower. No retries or quota resets. Do not run a second copy on another
host using the same account. Local persistence does not aggregate GitHub or
other hosts. For quota or stage failure stop and inspect the sanitized
reports; never restart automatically or delete the database.

## 3. Evidence to return

Return only `$out/summary.json`, and, on failure, the relevant stage's
`summary.json` if present. Do not export the SQLite files, raw sessions,
private logs or environment. Require `LIVE_STAGED_PUBLIC_CYCLE_PASS`, seven
stages, matching chained hashes, sealed attempts, expected review-result
hashes and unchanged admission flags. This qualifies the staged public LIVE
pilot only; native LIVE delegation, autonomous TDD, independent audit,
cross-host quota accounting, actual GitLab issue and final production
qualification remain open.
