# R12.3.2 — FreeLLMAPI ephemeral bootstrap

Exact base tree: `bb0de5a4bbfaf328d7181f71c8365edd57a5ce86`.
Only synthetic pilot qualification, not production. OmniRoute's previous
explicitly configured path, OpenCode, ECC, and ordinary issue paths remain unchanged.

## Existing protected environment

Use `v2-gateway-freellmapi` on branch `opencode-v2-freellmapi` only.
Use an isolated Groq free-only account, no billing path, no production credentials.
The auto-bootstrap is restricted to:

- `V2_GATEWAY_IMAGE`: `ghcr.io/tashfeenahmed/freellmapi@sha256:46faeda9902a9d6bcbf31d5a45d89b4f4b396e3a9657e135d5b5a69be1cd2b27`.
- `V2_GATEWAY_PROVIDER`: `groq`.
- `V2_GATEWAY_MODEL` and `V2_GATEWAY_REQUEST_MODEL`: `openai/gpt-oss-20b`.
- `V2_GATEWAY_ENV_FILE`: the existing three-line secret containing the hex
  encryption key, a `FREEAPI_CONFIG_JSON` object with exactly one Groq key
  (`platform`, `key`, `label`), and `FREELLMAPI_UPDATE_CHECK=off`.
- Leave `V2_GATEWAY_API_KEY` and `V2_GATEWAY_STATE_B64` absent for the automatic path.

Fresh per-run password and instance database, loopback admin login, scope and
budget configuration with read-back, then the unified key is retrieved in memory.
No secrets or databases are uploaded as artifacts. The bootstrap makes no
intentional inference requests. Catalog refresh, model/cooldown probes and
built-in automatic discovery are disabled/restricted through reviewed settings.
Keyless rows are disabled and any additional real key is refused. The existing
native harness is called only after bootstrap and catalog checks. Guardrails
and per-key caps are additionally set to 6 requests and 196608 tokens per
fresh instance; these do not prove actual upstream traffic or cost. The
instance still has network egress: internal health requests, exceptional retries
and the gateway's own behavior are not independently enforced or proven.

## Browser only

1. Push this incremental patch; wait for static checks, regression and Docker
   fixtures. Fixture jobs simulate both contracts and use no real provider keys.
2. Actions > quality-v2-maintenance > Run workflow > select the branch
   `opencode-v2-freellmapi`. If available, choose `live_gateway=freellmapi` and
   `confirm_free_only=true`, then run/approve. This explicitly authorizes the
   real synthetic test, not a paid call or production activity.
3. If GitHub's default-branch workflow schema does not show the new inputs,
   use the existing no-input manual dispatch. First add environment variable
   `V2_FREELLMAPI_MANUAL_LIVE=true` to **v2-gateway-freellmapi only**, after
   verifying the dedicated free-only account. Run the workflow manually on
   the branch. The protected job uses this as explicit authorization only
   when neither a gateway nor confirmation was selected. Remove the variable
   after the run has started its LIVE step to prevent accidental subsequent
   manual runs. Pushes never authorize inference. Explicit OmniRoute dispatch
   still requires its own confirmation and secrets, no change to its runtime.
4. Inspect job `gateway-native-live` and its `summary.json` artifact. A
   missing or mismatching route, HTTP error, missing model or blocked runtime
   is a failed qualification, never an authorization to weaken the checks.

`main` stays unchanged. No GitHub CLI, Homebrew or local Docker required.
`SYNTHETIC_NATIVE_PASS` is not proof of zero billing or production admission.
Docker pull/startup, exact live responses, Ruff and mypy remain CI gates.
