# R12.4.0 — FreeLLMAPI synthetic role qualification (first integration stage)

Base tree: `671589a1e8c00c0267dfaec725a5c863d14be0c2` (R12.3.9).

The actual R12.3.9 LIVE report recorded 3 successful developer calls, 3333
reported tokens, a native session reconciled by an offline reader, and a
successful native change hook. It explicitly did not prove free operation,
upstream attempts, audit independence or production admission.

## Operator instructions (browser only)

Push this incremental patch to `opencode-v2-freellmapi`. The existing locked
Ruff/mypy and gateway regression checks remain mandatory. The simulated
native fixture matrix retains both developer fixtures and adds two
FreeLLMAPI read-only roles. The new simulated cases never use secrets or an
external inference service.

After all automatic checks pass, in Settings > Environments >
`v2-gateway-freellmapi` > Environment variables, set the optional variable
`V2_FREELLMAPI_PILOT_ROLE` to `auditor`. Run the existing
`quality-v2-maintenance` workflow manually on this branch, selecting
FreeLLMAPI and confirming the isolated free-only account exactly as in
R12.3.9. If the default-branch dispatch interface has no inputs, the existing
manual authorization variable is still required; the role variable is not
an authorization. After reviewing the report, change the role variable to
`orchestrator` and run manually again. Remove the optional role variable
when done (the default is `developer`). Do not change credentials, image,
provider or model variables. No OmniRoute LIVE required.

For each new role, require `status=SYNTHETIC_NATIVE_PASS`, the expected
`pilot_role`, `native_session.status=PASS`, `native_session.independent_reader=true`,
`canary_read=PASS`, `readonly_export=PASS`, and matching role counts in
`budget`. Do not accept a skipped job as successful. Keep `pilot_only=true`,
`live_admission=false`, `production_ready=false`, and `published=false`.

## Scope and boundaries

- Developer: unchanged qualified edit fixture and native change-hook path.
- Auditor: separate native OpenCode `code-reviewer`-named session.
- Orchestrator: separate native OpenCode `planner`-named session. It is a
  planning-role transport qualification, NOT a parent/child delegation test.
- Both new sessions use only a fixed public canary, a read-only Docker
  mount (auditor container profile), the trusted gateway restricted to one
  role alias, one permitted read tool and one allowed file. No delegation,
  shell, edit, write, other files, arbitrary prompts, or real issue content.
- The independent reader checks the role/model/agent identity, request/result
  pairing, observed read-tool inventory and expected response digest.
  The export must be unchanged, including file modes. No raw response or
  secret is published. Change hooks are not applicable for these two roles.
- Each run keeps the 6-attempt local cap, one in flight and 240 s budget.
  The persistent local provider-day quota still applies, but GitHub-hosted
  runner quotas do not aggregate across runs. No new automatic retries.
- Both roles deliberately use the same qualified FreeLLMAPI route, Groq
  `openai/gpt-oss-20b`. The role-specific alias and accounting are distinct,
  but separate upstream models/providers are not enabled by this patch.
- The role configurations do not load the original ECC catalogue commands or
  prompts. The full ECC plan/review/acceptance pipeline, real orchestrator
  delegation, independent model selection and real GitLab issue admission
  remain separate qualification work. No production gate was relaxed.

## Acceptance gates

1. Existing developer fixtures and all regression/static checks pass.
2. Both new simulated roles pass in pinned native Docker containers.
3. Explicitly authorized LIVE runs pass for each new role, without writes,
   disallowed tool calls, or unexpected route changes.
4. Model/provider independence and internal gateway attempt/cost evidence
   must be qualified before production review can depend on these routes.
