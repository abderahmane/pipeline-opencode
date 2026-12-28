# R12.5.0 — security increment (not final admission)

Base tree: `21339e2bf1dbc2705e6a636bba4f700f4ac2b81e` (R12.4.2e).

## Scope

- The existing local SQLite quota is migrated transactionally without dropping
  existing reservations. Legacy attempts still count toward the provider/day
  ceiling and are reported as unattributed. The shared limits remain three
  standalone probes or six native pilot attempts, per provider and UTC day.
- A native pilot run claims a unique ID, with the day, gateway, provider, model,
  request model, port, dispatch flag and role bound before inference. A second
  claim of that ID, a substituted route/role, or a change of UTC day is refused.
- Every new native pilot reservation carries its run and role. Failed, pending
  and uncertain attempts still consume quota. No automatic refund or retry.
- Before success the trusted controller reconciles request/result IDs and counts
  in the existing gateway ledger, the cancelled run budget and the host quota.
  The quota seals only matching successful reservations with reported usage.
  This is count and scope reconciliation, not exact per-attempt cross-ledger
  identity or proof of internal upstream retries.
- The existing daily quota report adds counts by model and role; `run_quota`
  reports the sealed run separately. No prompts, model responses or secrets
  are added to that report. All existing admission and cost flags are unchanged.

## Operator

Apply only to the exact R12.4.2e tree. The existing ten automatic jobs run on
push, with the quota tests added to gateway-regression. No new secrets, GitHub
variables, live authorization, or inference call on push. In the four existing
native role fixtures, require `run_quota.status=SEALED` and the matching role,
route and call count. The OmniRoute fixture remains simulated. Existing staged
cycle, ECC and delegation fixtures are unchanged.

The local database stays at `~/.opencode-v2-gateway-probes/gateway-quota.sqlite3`
for the existing live harness; fixtures use their private temporary databases.
Do not delete or restore an older copy of a live quota database. The quota is
shared across processes that use that same database on a trusted host. GitHub
hosted runners do not share this file between jobs. A durable trusted execution
host or an authoritative transactional external store is still required for a
cross-runner cap. GitHub caches/artifacts are not a quota authority. No cap is
raised to make a multi-agent scenario fit.

## Remaining work (not included)

This is an incomplete R12.5.0 security increment. The real-issue dispatch still
rejects external gateway models (`external-gateway-not-qualified`). The
existing synthetic commands and stages are not switched to real inference.
An independent LLM audit, distinct provider qualification, actual upstream
attempt/cost evidence, native multi-agent LIVE orchestration, and a real GitLab
issue qualification remain unproved and unimplemented here. The same-provider
20B/120B configuration is not proof of audit independence. Keep PILOT_ONLY,
V1, main, existing guards and the deferred OmniRoute LIVE status unchanged.
