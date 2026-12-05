# V2-L9-L16 — consolidated candidate, not FINAL

## Base

Original ZIP `(5)` SHA-256 `53de46a38bdddfdbbb008af071d751259571ff4e67f02205be51cb0609a5dde2`.
Reconstructed in order with `WP1-contract-capture`, `consolidation-socle`, `three-blocks`, `isolated-recipe-r2`, `title-reaudit`, `title-order`, `grouped-validation`, `filesystem-admission`, `confinement-socle`, `confined-runtime`, `qualification-campaign`, `resume-staging` (all `opencode-V2-L09-*.patch`). The new incremental patch applies to this reconstructed base; the source ZIP contains the combined result. The ZIP v2_7 reviewed by Claude was not supplied; byte identity to that archive is not established.

## Changes in this delivery

- Extend the limited synthetic OpenCode behavior matrix to ten cases (eight negative x3, two positive x1 = 26 runs). Add secret edit, outside read/edit and dotdot read. Audit-phase work volume is read-only. Preserve existing B0 and positive controls.
- Optional pinned Gitleaks scans of exact staged and exported bytes in the confined synthetic runtime, fail closed when requested. Not a real worktree admission or a full image scan.
- Optional local binary-manifest and 2.3.0/PILOT_ONLY probe, without build/pull. No image-layer content scan.
- Optional Q6 fixed private TCP/DNS fixture with positive witness and attested isolated profile; no external DNS/egress claim. Optional Q7 fixed Linux cgroup kill witness with pre-provisioned parent, real host PID/setsid checks and parent emptiness checks. No real OpenCode lifecycle proof.
- Q0 pinned Ruff/mypy and pytest JUnit evidence, no automatic waiver of failures. Q8 synthetic parity/audit/cost and readiness inventories. Integrate optional stages with `v2_qualify.py` and bind the plan/scanner to checkpoint identity. No production integration.
- Correct technical environment variable inventory; narrow validated rule types in the V2 contract. The exact locked linters remain unexecuted.

## Verified in this delivery

Two disjoint pytest invocations: 558/558 V2/core and 265/265 integration/contract tests (823 total). The 265 includes the corrected environment-drift test. Python tests and offline fixture rehearsals only. Docker, Gitleaks, locked Ruff/mypy unavailable. Separate exploratory full-suite run started before the final changes, 4580 passed / 22 failed / 8 skipped; not a valid final-source result. Environment-drift failure was corrected and retested, remaining failures not classified as harmless. Two broader targeted runs exceeded local time limits and are not counted as complete runs.

## Operator commands (preliminary only)

Offline, no Docker:

```sh
python3 -m scripts.v2_offline_qualification --out "$HOME/Downloads/v2-offline-review" --authorize-synthetic
```

On an approved local Docker daemon, only with a separately reviewed seccomp allowlist, already installed locked dependencies, pinned local scanner and pre-provisioned dedicated cgroup parent on native Linux; illustrative combined pilot command (do not run until prerequisites are reviewed):

```sh
python3 -m scripts.v2_qualify --image opencode-recette-v2-fixed \
  --out "$HOME/Downloads/v2-consolidated-pilot" \
  --seccomp-base "$SECCOMP_REVIEWED" --authorize-synthetic \
  --with-offline --build-proof --boundary-probes \
  --scanner "$GITLEAKS_ABSOLUTE" --scanner-sha256 "$GITLEAKS_SHA256" \
  --cgroup-parent "$V2_DEDICATED_CGROUP"
```

This is still a preliminary pilot. Q0 requires zero failures by default; even known environmental failures require review, not automatic exclusion. Existing image may not have a build manifest; the probe must refuse rather than rebuilding it. Resume with same arguments plus `--resume --confirm-cleanup` only after cleanup is verified. No real provider/credentials, no production promotion, no npm download or image pull/build.

## Remaining, blocking

Full Q0 final-source suite with locked lint and typing; Q1 image-layer content scan; full Q4 matrix including dynamic link/race/role/shell cases and independent host detectors; Q5 independent capture of the runtime store and fault/cancellation cases; Q6 external egress/DNS attestation; Q7 per-OpenCode-run kernel quiescence and orphan/reservation recovery; actual per-run admission of real worktrees and guarded output import; shared confinement for parity and parallel audit backends, PA/n8n contract and host-controller integrations, authoritative costs/budget and L16 evidence verification. Historical real evidence directories from operator's Mac were not supplied: reported console output is not a verified evidence pack.

`qualified`, `production_ready` and the promotion decision remain false/no-go. `PILOT_ONLY` and fail-closed boundaries are not relaxed. No V1 production paths were edited by this incremental delivery.
