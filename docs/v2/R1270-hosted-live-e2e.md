# R12.7.0 — Hosted real staged public pilot

Base: R12.6.2b tree `206f0509ffa0dec41c7ab0e0ed2168f5c7bac10b`.

This increment runs the existing seven-session real native OpenCode staged
public cycle with six native ECC command witnesses on GitHub-hosted Actions.
The task is a deliberately bounded, controller-prescribed declarative canary,
not arbitrary source-code generation, autonomous native parent/child delegation,
a genuine issue or production admission. It delivers the actual final sealed
`canary.txt` and a controller-generated diff against the original file.

## Manual authorization

1. Push only to `opencode-v2-freellmapi`. Require the existing automatic static,
   regression, fixture and final qualification jobs to pass on that commit.
   No inference or quota reservation is run on push.
2. Confirm the Groq account is genuinely free-only, isolated for this repository's
   pilot and not used by any other workflow, branch, host, user or application
   that UTC day. Confirm its available quota and service limits. The code cannot
   independently prove free billing or global upstream attempts. No paid fallback.
3. Retain the existing protected environment `v2-gateway-freellmapi`, its five
   non-confidential variables and its bootstrap-only `V2_GATEWAY_ENV_FILE`
   secret. Set the **repository Actions variable** `V2_GITHUB_E2E_DAY` to the
   intended current UTC date (YYYY-MM-DD); this is an explicit day-limited
   operator authorization. Do not set until the automatic qualification passes.
4. Manually dispatch **quality-v2-maintenance** on `opencode-v2-freellmapi`.
   Select `freellmapi` and `confirm_free_only=true` if inputs are available.
   If the default branch's form has no inputs, a manual dispatch with the dated
   variable also authorizes the pilot. Remove the variable after dispatch/run.
   A stale day, wrong branch, push or rerun cannot authorize a campaign.
5. Reserve with more than 60 minutes left in the UTC day; verify the reservation
   for execution with more than 45 minutes left. The earlier automatic jobs and
   resource qualification also need time. The unchanged five-minute transport
   cutoff can abort a slow campaign; completing before it is not guaranteed.
   The reservation job uses
   the built-in GitHub token with `contents:write` to create exactly one new
   `refs/heads/opencode-v2-live-quota/groq-YYYY-MM-DD` ref. Its commit binds the
   exact source tree, reviewed commit, repository, run id, attempt and 100-call
   allocation. Never delete, move or reuse reservation refs. Restrict their
   updates and deletions where feasible. Do not relax repository protections to
   force a successful reservation. A conflict or uncertain API response fails
   closed, and a created reservation burns the entire day, even for cancellation
   or zero calls. No retries and no refund. The historical manual FreeLLMAPI
   single-role path is replaced on this branch; OmniRoute stays explicit and is
   not part of this pilot.
6. The inference job uses read-only GitHub permission and a fresh local HOME.
   It qualifies resources on its own Docker daemon, reads and validates the
   remote reservation and consumes a local once-only receipt. The token is
   removed before inference; the native shared SQLite quota remains mandatory.
   All actual transports are bounded by the reserved day; no requests in its
   final five minutes. Only trusted reviewed workflow code may consume this
   account. This is not a general cross-repository or cross-host quota service.
7. Inspect `gateway-live-e2e-<run_id>-<attempt>` artifacts. Require
   `FINAL_PUBLIC_PILOT_PASS`, seven sealed stages, six verified native command
   witnesses, qualified resource identity, quota evidence and matching canary
   file/patch hashes. Keep a BLOCKED result as a failure, not a success.
   No raw model messages, secrets, SQLite or unreviewed archive are uploaded.

## Limits

WorkBuddy's existing trusted-host path is unchanged; do not use the same account
there during a reserved day. Native autonomy, independent audit, actual GitLab
issues, OmniRoute LIVE, global quota and production admission remain unqualified.
All production/admission flags remain false; PILOT_ONLY remains true.
