# R12.5.0 candidate — persistent public-canary handoff

Base tree `e5497c04b8621b2afa693a00bf8b4f314234e6b7`.

This increment connects two existing native LIVE synthetic sessions on one
trusted persistent Linux Docker host. It is not multi-agent delegation,
a semantic code review, or GitLab issue admission. The developer 20B route
produces a verified archive containing only `canary.txt` (`green`, mode 0644).
The auditor 120B route stages that exact archive and checks read-only output.
Both sessions must seal their run in the existing quota DB. The trusted host
stores the public canary archive, its digest and both run IDs; neither role
can replay a claim, including a claim interrupted before completion. The
trusted operator, not an agent, owns the DB. The operator-authorized Groq native ceiling is now 100 attempts per UTC day
on the trusted host, shared across models, roles and gateways. Other providers
and delegation fixtures retain six; standalone probes retain three. The native
Groq run budget is also capped at 100, still with 240 s and one call in flight.
Provider limits and the remaining daily capacity can be lower.

## Qualification

Push the patch normally; the ten automatic CI controls remain, with new unit
regressions in `gateway-regression`. No secrets or variables to change. Existing
single-role manual GitHub LIVE remains as before. No new LIVE runs on push.
The new handoff specifically refuses GitHub-hosted execution. GitHub artifacts
and caches are not an authoritative quota store. The local ledger cannot
aggregate other hosts or independently prove FreeLLMAPI internal attempts,
provider cost or model independence. Do not use multiple hosts with the same
account to bypass this restriction.

The following is an optional operator procedure, **only after CI passes and a
single dedicated trusted persistent Linux Docker host is available**. It needs
sudo for the sidecar's existing volume-ownership setup, pinned public images,
locked Python dependencies and the same isolated account's existing FreeLLMAPI
configuration. Configure the existing `V2_GATEWAY_IMAGE`, `V2_GATEWAY_PROVIDER`,
`V2_GATEWAY_MODEL`, `V2_GATEWAY_REQUEST_MODEL`, `V2_GATEWAY_ENV_FILE` and
`V2_FREELLMAPI_ROLE_ROUTES` through a trusted secret-injection mechanism, not
in command-line arguments, a shared prompt or Git. Use the same service account,
HOME and database for both runs; bootstrap mode only (no API_KEY or STATE_B64).
Do not move, replace, delete, or restore an older quota DB. Do not set a fake
`GITHUB_ACTIONS` value. No self-hosted GitHub runner is installed by this patch.

From the exact qualified checkout, set an identifier once and use two separate
operator-authorized invocations (same identifier and same private HOME):

```sh
campaign=$(python3 -c 'import secrets; print(secrets.token_hex(12))')
printf '%s\n' "$campaign"
python -m scripts.v2_gateway_sidecar freellmapi --confirm-isolated-free-account \
  --trusted-local-host --campaign-id "$campaign" --pilot-role developer \
  --out "$HOME/pilot-${campaign}-developer"
```

Review `summary.json`: require `SYNTHETIC_NATIVE_PASS`, `run_quota.status=SEALED`,
`handoff.status=DEVELOPER_VERIFIED`. Record the campaign identifier privately.
The sidecar consumes credentials from its process environment; supply them
securely again for a fresh invocation. Only after verifying that result:

```sh
python -m scripts.v2_gateway_sidecar freellmapi --confirm-isolated-free-account \
  --trusted-local-host --campaign-id "$campaign" --pilot-role auditor \
  --out "$HOME/pilot-${campaign}-auditor"
```

Require `SYNTHETIC_NATIVE_PASS`, `run_quota.status=SEALED`,
`handoff.status=HANDOFF_VERIFIED`, distinct run IDs and matching
`developer_export_sha256` and `audit_input_sha256`. Audit archive metadata can
differ; the content and mode must not. A failed or interrupted claim cannot be
retried with the same campaign. Stop and review; do not reset reservations.
The total cap remains shared, not 100 per agent. If insufficient capacity remains, stop rather
than try to circumvent it. No real issue, arbitrary prompt, shell grants or
publication. `audit_independence_proven=false`, `production_ready=false`,
`live_admission=false`, `pilot_only=true` remain truthful.

Not yet qualified: shared quota across independent hosts, genuine native
multi-agent delegation over LIVE, agent-generated tests and review decisions,
full ECC commands/profiles, real GitLab issue and production admission.
