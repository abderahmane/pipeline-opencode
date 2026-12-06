# Candidate R6 — remaining-Q consolidation, not final qualification

Base: exact `opencode-V2-L9-L16-candidate-r5.zip`. Production V1 and promotion
locks unchanged. No Docker execution, provider calls, downloads, or image build
in this delivery.

## Implemented

- Q4: Linux inotify on a synthetic host witness in each cgroup-enabled confined
  run, with positive access control, queue-loss rejection and replay checks.
  Fixed OS fixture exercises rename+alias creation and dirfd hardlink creation.
  These are not a concurrent race or full parent-agent matrix.
- Q5/Q7: 14 local Gateway fault cells across both phases (429, upstream 500,
  timeout, empty/truncated stream, cancellation, disconnect) against a synthetic
  upstream. A fifteenth case kills a disposable local child after committing a
  SQLite reservation and verifies no replay or reclaim after restart. This is
  not the OpenCode failure matrix or a container crash/quiescence proof.
- Q6: private UDP and TCP fixed controls; UDP delivery is determined by receipt
  at the witness, not UDP connect/send alone. External DNS and other protocols
  remain unproved. New UDP fixture not executed on Docker in this delivery.
- Q8: a selected local worktree can be packed/scanned by the existing guards
  with a pinned scanner and no agent launch. The archive is discarded. The
  cross-component synthetic rehearsal also includes the fault suite. No real
  PA/n8n or production adapter.
- Q0/Q9: `--require-all-probes` refuses missing available controls and non-Linux
  host. It does NOT assert full qualification. The completion inventory checks
  selected Q0/Q1/Q5/Q6/Q7 evidence and explicitly keeps every remaining blocker.
  Even if all available controls pass, the strict command exits 1 (NO-GO).
  Hashes do not establish provenance against a malicious host.

## Apply R6

From the existing R5 checkout:

```sh
git apply --check ~/Downloads/opencode-V2-L9-L16-candidate-r6.patch && \
git apply ~/Downloads/opencode-V2-L9-L16-candidate-r6.patch
git diff --check
```

Offline campaign (existing Python dependencies only; no Docker needed):

```sh
python3 -m scripts.v2_offline_qualification \
  --out "$HOME/Downloads/lot9-r6-offline" --authorize-synthetic
```

Q0 requires the pinned Ruff and mypy versions and zero suite failures. This
campaign also runs Q8 synthetic rehearsals even if Q0 is inconclusive. Output
must be fresh and outside the source tree. On this development host Ruff,
mypy, Docker, Gitleaks are unavailable; no new global suite claim is made.

Native Linux disposable host only, after Q0 and the operator's written
approval, with reviewed default seccomp JSON, pinned installed Gitleaks,
existing docker-save archive of the exact image and a dedicated empty cgroup:

```sh
python3 -m scripts.v2_qualify --image opencode-recette-v2-fixed \
  --out "$HOME/lot9-r6-all-probes" --seccomp-base "$SECCOMP_BASE" \
  --scanner "$SCANNER" --scanner-sha256 "$SCANNER_SHA256" \
  --image-archive "$IMAGE_ARCHIVE" --cgroup-parent "$CGROUP_PARENT" \
  --authorize-synthetic --with-offline --build-proof --boundary-probes \
  --independent-sessions --require-all-probes
```

Variables are operator-supplied paths/digest, not generated or guessed. No
remote Docker, provider credentials, downloads or rebuild. The old image may
fail Q1 (immutable build manifest or sensitive filenames). Do not bypass it.

## Remaining mandatory scope

Full hostile matrix (parent and live race), actual runtime failure outcomes,
external DNS/non-TCP egress, actual runtime crash and authoritative budget
recovery, real integrations L10-L16, full quality, real proof pack and
independent review. Never promote automatically. R6 is a development
candidate, not `FINAL`.
