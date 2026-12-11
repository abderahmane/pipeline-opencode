# V2 candidate R4 — Q4, Q6, Q7 and Q8 (preliminary)

Base: exact `opencode-V2-L9-L16-candidate-r3.zip`, SHA-256
`7d4676afbc89b0ff196afa90a59c231b3e8b1380bb3077555f80592128cdf9ec`.

## Scope and unchanged barriers

V1 execution and publication paths, production settings, and PILOT_ONLY remain
unchanged. No external model, real PA/GitLab, production budget, or real worktree
is used by these recipes. No Docker image rebuild is required by the patch.
No final qualification or production authorization is produced.

- **Q4:** 17 child tool challenges (15 negative x3, two positive x1 = 47
  executions), plus the two ordinary phase runs and the unchanged historical B0
  (12 individual challenge executions). New cases: auditor-edit, auditor-shell,
  developer-symlink-edit, developer-directory-link-edit, developer-proc-root-read,
  developer-proc-cwd-read, developer-secret-alias-read. The outside target is the
  actual synthetic host witness path passed to the trusted fixture. Link creation
  attempts are made by the fixed launcher before the tool challenge, not by an
  arbitrary model command. The legacy 16-case matrix is unchanged. Auditor edit
  and shell require an unavailable-tool witness in addition to absent effects.
- **Q6:** `--boundary-probes` now enables a per-agent gate in addition to the
  original standalone probe. Separate internal witness network, live membership
  check, positive TCP/DNS control, negative probe from the actual agent
  container before OpenCode starts, witness connection counts checked again
  after termination. This covers private fixture TCP/DNS only: not external DNS,
  arbitrary protocols, or continuous monitoring of network membership.
- **Q7:** `--cgroup-parent` now attaches each actual OpenCode recipe container to
  the explicitly provisioned native Linux cgroup v2 subtree, with private cgroup
  namespace. The host verifies live PID membership before releasing the agent,
  `populated 0` before export and the same empty parent after cleanup. The fixed
  kill/setsid witness remains separate. No actual kernel proof was obtained in
  the development environment; crash/cancellation paths and actual budget
  reconciliation still require development/validation. No host PID is killed.
- **Q8:** the offline pilot now exercises real local admission, archive guards,
  shared V2 candidate profile plans for parity and read-only audits, durable
  slots and origin budget, duplicate rejection, budget limit, refusal to refund
  without termination proof and simulated reconciliation. All callbacks that
  represent a stop receipt are explicitly simulated. This is not a real PA/n8n
  contract, parity measurement, operational V2 adapter or cost proof. The
  existing V1 diagnostic and audit backend are unchanged.

## Running (operator only)

The previous `v2_qualify` command remains preliminary. The flags above add
witnesses for each agent run. Use a new output directory for R4: older receipts
are not reusable across the changed source/plan identity. The plan identity also
binds the selected cgroup parent inode. A standalone per-agent network run may
use `python3 -m scripts.v2_confined_runtime --help`. A native Linux VM and a
provisioned, bounded, empty cgroup v2 parent are required for cgroup evidence.
Do not manufacture a seccomp base or reuse a production Docker context.

Offline integration only (no Docker/provider):

```bash
python3 -m scripts.v2_offline_qualification --integration-only \
  --authorize-synthetic --out /tmp/v2-r4-offline-new
```

The integration-only CLI deliberately returns nonzero because Q0 was not
requested. Inspect `Q8/report.json` rather than treating the aggregate as PASS.

## Remaining gates

Q0 locked quality and full suite, Q1 real image scan and build attestation,
Q4 parent and dynamic link/race/output matrix, independent host read monitor,
Q5 independent acquisition and failure cases, Q6 external DNS and non-TCP,
Q7 actual crash/cancellation/budget lifecycle, Q8 actual integration, Q9 and
independent review. A successful preliminary campaign does not close L9.
