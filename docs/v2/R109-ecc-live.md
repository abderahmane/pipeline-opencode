# R10.9 — real ECC hook pilot, reusing R10.8 evidence

Base: user's actual Git export `pipeline-opencode-opecode-v2 (9).zip`,
commit a886caf40f0da90e46e3b7ea55dc9c0b843d063e, 702 source files, all
byte-identical to the R10.8 source reference (excluding packaging SHA256SUMS).
Apply only the incremental R10.9 patch. No new G0–G4 campaign or image rebuild.

`ecc-run` and `ecc-issue-run` are explicit V2 operator commands, requiring the
compact R10.8 evidence ZIP and its operator-verified SHA256. They default to
ECC TDD guidance, admit native change hooks only and never synthesize provider
or publication authorization. The importer checks the same admitted lock,
plugin identity, report and both archived stage witnesses (checkpoint, journal,
export, guard, independently read session, gateway ledger and hook evidence).
Only fixed paths are copied into a temporary private directory, then deleted.
The existing real flow validates the imported native probe again. The compact
archive omits the test journals; this import is not a new joint qualification,
an external signature, or an independent rerun of the synthetic tests.

## One real local-repository pilot

Use the same admitted images/lock/scanner/seccomp from the successful R10.8
run, the operator's original `ecc-source.zip`, a small trusted Python unittest
project with an existing application file and a pinned commit. No production
repo or RIMSPOTS. If the target host lacks the exact images and lock resources,
stop; do not substitute image IDs, alter scanner review or regenerate evidence.
The existing R10.6 monitor remains read-only, bound to loopback. No new native
subagent rights, arbitrary shell, MCP or custom tool grants are introduced.

Set actual absolute paths on the target host (not placeholders in a real run).
`EVIDENCE` is the WorkBuddy `opencode-R108-ecc-pipeline-check-evidence.zip`;
its supplied archive SHA256, independently checked in development, is
`6ab554b607c76a43d7b89cfdd3b8d3006952524baef19620bf895c81bee2a034`.
The matching lock is the one from that archive's `02-resources/` directory,
with its four sibling reports, not a regenerated lock. Keep key files outside
source/output, owner-readable only (0600); never send keys via chat.

```sh
python3 -m scripts.v2_operator ecc-run \
  --source "$SOURCE" --commit "$COMMIT" --out "$OUTPUT" \
  --task-file "$TASK" --allow app.py --ecc-source "$ECC_SOURCE" \
  --ecc-joint-evidence "$EVIDENCE" \
  --ecc-evidence-sha256 6ab554b607c76a43d7b89cfdd3b8d3006952524baef19620bf895c81bee2a034 \
  --model "$MODEL" --egress-network "$NETWORK" --key-file "$OMNI_KEY" \
  --lock "$LOCK" --seccomp "$SECCOMP" --scanner "$SCANNER" \
  --scanner-sha256 "$SCANNER_SHA" --monitor-dir "$MONITOR" \
  --max-calls 12 --seconds 180 --timeout 120 --authorize-real-provider
```

Only run the command after the operator explicitly authorizes actual provider
requests and possible cost. No GitLab publication is involved. For an issue
pilot, use `ecc-issue-run`, replace `--task-file` with the issue admission
options from R106; add `--authorize-draft-publication` only if the operator
specifically authorizes a draft MR. Neither path merges. The existing proof
file interface and advisory-only `run`/`issue-run` remain available; the new
ECC aliases never silently fall back. For supervision, use
`python3 -m scripts.v2_operator monitor --directory "$MONITOR" --port 8787`
and a private authenticated SSH tunnel as described in R106. No public bind.

## Limits

This delivery is a transition to the first real pilot, not the full integration
of the eight ECC tools and 25 subagents in the real provider path. The separate
R10.5 packaged offline exercise remains available. The qualified gateway
still filters read/edit; changing that boundary requires a new narrowly scoped
runtime and targeted adversarial checks. The default historical Docker launch
is still V1. No real provider, Docker, GitLab, mobile or production run was
performed in this delivery. No production-ready or promotion flag is changed.
