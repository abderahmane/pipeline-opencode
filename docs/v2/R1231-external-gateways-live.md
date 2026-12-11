# R12.3.1 — external gateways: native synthetic LIVE qualification

Base: R12.3.0 pilot, tree `03614e595446baa024d65d7d4392ecc2d52730bb`.
Branch: `opencode-v2-freellmapi`. V1 and the ordinary issue pipeline are unchanged.

## Scope

The new transport connects a real isolated OpenCode edit-only session and ECC
change hooks to a loopback FreeLLMAPI or OmniRoute instance. The public fixture
contains only `canary.txt` (`red`); the required result is exactly `green`.
The existing trusted budget gateway and EditBoundary admit only the pinned
route and allowed file/tool calls. A separate offline reader reconciles the
session, ledger and ECC hooks; the export is independently scanned. No GitLab,
private repository, production issue, merge request or real code is involved.
The previously omitted external gateway Python source is included in the
internal gateway Docker build inventory.

This is not production admission. External issue LIVE is still refused by
`v2_actions` / `v2_direct_provider`. No independent multi-provider ECC audit
has been qualified. The gateway-reported provider identity is evidence, not
cryptographic proof of the ultimate upstream. OmniRoute cannot pass the
identity requirement on the available response contract and returns
`INCONCLUSIVE` even after a successful native edit. FreeLLMAPI can return
`SYNTHETIC_NATIVE_PASS`, not `free_proven` or `production_ready`.

## GitHub Actions

Workflow: `.github/workflows/quality-v2-maintenance.yml`.
A push to the new branch runs locked Ruff/mypy and targeted pytest without
provider secrets. Two native Docker fixture jobs (one per gateway contract)
use a simulated upstream and historical digest-pinned OpenCode images. They
validate the harness, not the external gateway service or a real model.

Only after these pass, dispatch `gateway-native-live` with `live_gateway`
set to one gateway and `confirm_free_only=true`. The job uses a dedicated
protected environment, `v2-gateway-freellmapi` or `v2-gateway-omniroute`.
Configure required reviewers and a deployment branch restriction to
`opencode-v2-freellmapi` in GitHub before creating secrets. Use dedicated
credentials for isolated free-only accounts without a paid billing path.
Do not put production credentials, GitLab credentials, repository contents,
or shared gateway state into the qualification environment.

Environment variables (per protected environment):

- `V2_GATEWAY_IMAGE`: exact digest reference, not a mutable tag. Allowed
  repository names: `ghcr.io/tashfeenahmed/freellmapi` and
  `cheaperinference/omniroute`. Verify the chosen release, digest, image
  provenance and Linux/amd64 support first; no arbitrary image is fetched.
- `V2_GATEWAY_PROVIDER`: exact provider ID, e.g. `groq` only if the gateway
  catalog/configuration uses that ID.
- `V2_GATEWAY_MODEL`: exact upstream model ID from the selected catalog.
- `V2_GATEWAY_REQUEST_MODEL`: exact gateway model ID. For OmniRoute it must
  equal `provider/model`. No automatic model alias or combo.

Environment secrets:

- `V2_GATEWAY_API_KEY`: the isolated gateway's own API access key, not an
  upstream provider key unless that is explicitly the gateway's contract.
- `V2_GATEWAY_ENV_FILE`: reviewed service configuration, one `KEY=value` per
  line, including credentials needed by that gateway. For FreeLLMAPI, the
  documented `FREEAPI_CONFIG_JSON` mechanism may be used with the selected
  release's exact schema. No automatic discovery or acquisition of keys.
- `V2_GATEWAY_STATE_B64`: optional FreeLLMAPI / required OmniRoute state from
  an isolated, stopped and reviewed instance of the same pinned release.
  Only flat regular `.json`, `.db`, `.sqlite`, `.sqlite3` files, compressed
  tar+base64 under 48,000 characters. No directory, symlink or production
  database. The image data mount must match the chosen release. A state that
  needs other filenames, directories, different paths or exceeds this limit
  is refused; no untested conversion is performed.

Before authorizing, review and disable paid routes, provider fallback,
internal retries, caching, background inference and any other billable
activity. The sidecar has its own egress and is not a proof of upstream
free-only operation. Its API is published only on runner loopback. Image
startup itself can have side effects; use a dedicated throwaway free account.
No external service runs on push or fixture jobs.

Manual dispatch (GitHub CLI authenticated on the user's machine):

```
gh workflow run quality-v2-maintenance.yml --ref opencode-v2-freellmapi \
  -f live_gateway=freellmapi -F confirm_free_only=true
```

Repeat with `omniroute` only after reviewing the first result. GitHub may
require the dispatch input definition to exist on the default branch; if the
UI/API does not recognize the new inputs, stop and register the workflow
schema on `main` through a separately reviewed workflow-only change. Do not
merge unqualified runtime code to work around this registration issue.

## Limits and evidence

Maximum six native outbound inference attempts per run, one in flight, 240 s
controller wall-clock budget, 1,024 requested completion tokens and a
32,768-token local accounting ceiling per response. A failed/uncertain
attempt consumes a slot. The quota ledger also shares a per-provider daily
counter across both gateways on the same persistent host. GitHub-hosted
runners are ephemeral, so this is **not** a cross-job or account-wide daily
quota. A socket timeout is not a hard upstream deadline. The gateway may
make internal requests or disregard request token limits. No claim of zero
cost is made. The protected environment authorizes an explicit experiment;
pricing and actual provider identity require separate independent evidence.

Artifacts contain only `summary.json`, redacted quality logs, and pytest
JUnit; no raw model response, session, environment file, SQLite credential
state or gateway logs are uploaded. The fixture and LIVE jobs cannot publish
GitLab changes. Do not lift PILOT_ONLY on the basis of these tests.
