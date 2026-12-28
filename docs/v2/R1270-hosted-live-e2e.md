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
3. Retain the protected environment `v2-gateway-freellmapi`, its five public
   variables and its bootstrap-only `V2_GATEWAY_ENV_FILE` secret. Set repository
   Actions variable `V2_GITHUB_E2E_DAY` to `manual` for any-hour authorization
   or the intended current UTC date (YYYY-MM-DD) for a date-limited launch.
   Optional `V2_GITHUB_E2E_BUDGET` is an integer 7–1000 (default 50). It is the
   **maximum reserved attempts per entire campaign**, not a promise that seven
   sessions fit. Configure only after automatic qualification passes.
4. Manually dispatch **quality-v2-maintenance** on `opencode-v2-freellmapi`.
   Select `freellmapi` and `confirm_free_only=true` if inputs are available.
   If the default branch's form has no inputs, the explicit `manual` or dated
   variable authorizes the manual dispatch. Confirm the free-only account and
   available quota for every covered day before dispatch. Remove the variable
   after the run. Wrong branch, push or rerun cannot authorize a campaign.
5. There is no forbidden start hour. The reservation job plans coverage for the
   next two hours, reserving the same campaign budget on the next UTC day when
   the job may cross midnight. Each UTC day has its own durable append-only
   `refs/heads/opencode-v2-live-quota/groq-YYYY-MM-DD` ledger. A new commit
   binds the source tree/commit, repo/run/attempt, provider, budget and covered
   dates. First append creates the ref; further appends use non-force updates
   with the previous head as sole parent. A competing sibling loses. The sum
   of all budgets for each day must be at most 1000. Historical schema-2 entries with cap 100 remain charged and must satisfy the original cap before the one-way transition. No refunds, retries, force
   updates or deletion, even after zero calls, cancellation or partial two-day
   reservation. Old schema-1 day reservations remain fully burned. Protect
   these refs from outside updates/deletion and use an exclusive account.
6. The inference job has read-only GitHub permissions, verifies all reserved
   entries in their current day-ledger histories, consumes a local once-only
   receipt and drops its token. Its fresh HOME has a shared SQLite ledger
   anchored to the campaign's reservation date, with a lower campaign budget
   enforced atomically by a host-only lock. All seven sessions share that cap.
   All actual transports require coverage of the current date and next five
   minutes, including during a midnight crossing; only an unexpectedly delayed
   runner outside the reserved dates is refused. This is conservative: the
   **full budget is burned on every reserved date** regardless of the actual
   UTC distribution of requests. No global proof of actual upstream calls or
   free billing. One LIVE job at a time, and no automatic retries or paid fallback.
   Historical single-role FreeLLMAPI is replaced on this branch; OmniRoute
   remains explicit and outside this pilot. No agent receives a GitHub token.
7. Inspect `gateway-live-e2e-<run_id>-<attempt>` artifacts. Require
   `FINAL_PUBLIC_PILOT_PASS`, seven sealed stages, six verified native command
   witnesses, qualified resource identity, quota evidence and matching canary
   file/patch hashes. Keep a BLOCKED result as a failure, not a success.
   No raw model messages, secrets, SQLite or unreviewed archive are uploaded.

## Limits

The two-hour coverage is not a launch deadline. A default 50-attempt allocation
permits up to twenty campaigns on an otherwise unused UTC day; crossing midnight
can consume 50 attempts of the next day before any calls. If a job is queued unusually
long and its reserved coverage expires, it fails closed. A multi-day reservation
can be partial on failure; all entries that were created remain burned.


WorkBuddy's existing trusted-host path is unchanged; do not use the same account
there during a reserved day. Native autonomy, independent audit, actual GitLab
issues, OmniRoute LIVE, global quota and production admission remain unqualified.
All production/admission flags remain false; PILOT_ONLY remains true.
