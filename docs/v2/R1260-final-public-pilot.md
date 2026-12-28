# R12.6.0 — final public pilot qualification candidate

> Historical instructions. For current staged LIVE commands, use
> [R12.6.2](R1262-qualified-live.md), which requires fresh qualified resources.

Base tree: `e6dd86ceb90fe56c6f00168225b39202346f2a78` (R12.5.1).

This release adds a source-bound, operator-only qualification entry point. It
requires a clean Git checkout and the expected reviewed tree from the operator;
it launches the existing native ECC public cycle once, then compares the actual
seven sealed SQLite receipts with the seven stage evidence files and six native
command witnesses. The source commit and tree must remain unchanged throughout.
The report is not a production admission or proof against a compromised host.
An absent, changed or unsealed witness blocks the release. No retry or reset.

## GitHub qualification (no inference or secrets)

Push to `opencode-v2-freellmapi`. Require all ten `quality-v2-maintenance`
automatic checks, and all three `qualification-v2-final` checks (full local
regression, including V1 tests, plus two actual synthetic Docker/ECC resource
qualifications for `python-unittest` and `node`). The final workflow now runs
on this branch when its listed paths change, including this release entrypoint.
Retain the exact commit/tree and both Docker resource proof packages; their
`PASS_SYNTHETIC` verdict is not a LIVE verdict. Do not rerun old-commit evidence
as proof of this release. Existing `opecode-v2` behavior is unchanged.

## WorkBuddy (after both workflows pass)

Use the dedicated persistent trusted Linux host with the existing secure
configuration and prerequisite checks in R1250-live-staged-cycle.md and
R1251-native-ecc-live.md. No direct SSH access is required; the operator may
provide a Git bundle or exact Git archive with an independently checked tree,
reconstruct a clean local Git checkout and verify that tree before execution.
Never include secrets in the archive or prompt. Use one isolated free-only
account, one persistent private HOME, no other concurrent users of that account.
The host must have working Docker and the pinned images. Do not use a hosted
GitHub runner. Preserve the SQLite database and 100-attempt shared daily cap.
The account's actual provider quota and free-only status need operator review.

After explicit operator authorization and successful original public LIVE
pilot, from the clean checkout (replace TREE with the published tree):

```sh
out="$HOME/v2-r1260-$(date -u +%Y%m%dT%H%M%SZ)"
python -m scripts.v2_release_qualification --expected-tree TREE \
  --trusted-local-host --confirm-isolated-free-account --out "$out"
```

Return the final `summary.json` and `cycle/summary.json` (if present), and
on failure the relevant stage summary only. Never send SQLite files, raw
session stores or private logs. Require `FINAL_PUBLIC_PILOT_PASS` only after
execution; the report must retain all negative admission flags.

## Scope not qualified by this release

The exercise uses separate sequential native sessions and prescribed public
TDD steps. LIVE native parent-child delegation, autonomous test authorship,
independent semantic audit, all ECC profiles and commands, cross-host quota
coordination, real GitLab issue execution and production promotion remain open.
Neither a synthetic Docker PASS nor a public LIVE PASS authorizes GitLab or
production. No changes to V1 runtime, main, provider routes, quota or gates.
