# R12.6.2 — parallel qualification and current resources for staged LIVE

Base: R12.6.1a, tree `5fc2949ca3df42ab45ff82f33ca3fb52174b8547`.

## CI (no provider calls)

`qualification-v2-final` starts full regression and the two independent
Docker/ECC profiles in parallel. All three jobs and all ten maintenance
checks must pass for the actual reviewed commit; neither a cancelled nor a
skipped run is qualification. Push runs supersede old pushes on the same
branch. Manual runs have separate groups. The Python download cache uses the
locked requirements file; `--require-hashes --only-binary=:all:` remains
mandatory. Each synthetic Docker qualification logs elapsed phase seconds.
No imported Docker layer cache or remote Node package cache is added; the
existing local Docker build cache can still be used, with identity, scans,
ancestry and smoke checks unchanged. Duration gains depend on runners and
actual cache availability; no performance result is asserted.

## Trusted persistent Linux host (WorkBuddy)

Keep the existing service account, private HOME, provider credentials, real
quota database (if present), pinned gateway image and the 100-attempt cap.
Before LIVE, validate the GitHub workflows, the actual isolated free-only
account and its remaining provider limits. Use a clean verified R12.6.2 Git
checkout, with the same tree as the approved GitHub run (a snapshot commit
may differ). Use the locked Python environment and exact Docker daemon.

Create a fresh private, operator-owned qualification directory outside the
repository on a filesystem where the scanner is executable and pack_tree
works. Do not remount unrelated filesystems or bypass security controls;
if the environment is unsuitable, stop. Perform synthetic qualification
without provider or forge secrets present, e.g. in a separate sanitized
operator process:

```sh
qual="$HOME/v2-qual-r1262-python-$(date -u +%Y%m%dT%H%M%SZ)"
python -m scripts.v2_final_qualification --authorize-synthetic \
  --profile python-unittest --out "$qual"
```

Retain the **whole** `qual` directory, including `summary.json`, `resources/`
and the actual scanner, not only the two JSON locks. The Node profile is
also mandatory in the final GitHub workflow; either qualified profile can
supply the public canary runtime. The R12.6.0 proofs were valid for that
source tree only; do not rewrite their hashes or change the summary tree.
The policy key remains unchanged by these host/controller changes; local
Docker layers may be reused by the normal qualification mechanism.

The final and staged-cycle commands require `--qualification-dir` and
`--qualification-sha256` (the SHA-256 of the reviewed summary). Verify the
synthetic summary and all accompanying evidence first. The new verifier
checks source tree, policy, all 13 evidence files, scanner pin, seccomp,
current image lock, build and registry cross-references, ECC joint proof,
and local Linux/amd64 image IDs. Each of the seven stages revalidates the
same evidence and uses the qualified agent/helper/scanner/seccomp/catalogue.
There is no fallback to historical images in this staged cycle. Older
single-role/handoff and fixture paths retain their historical qualification
scope, not current resource admission. These are trusted local proofs, not
signed attestations against a compromised operator or daemon.

Only after the operator has securely injected the existing configuration,
reviewed the exact summary and explicitly authorized inference, run once:

```sh
summary_sha=$(sha256sum "$qual/summary.json" | cut -d' ' -f1)
out="$HOME/v2-r1262-live-$(date -u +%Y%m%dT%H%M%SZ)"
python -m scripts.v2_release_qualification \
  --expected-tree APPROVED_R1262_TREE \
  --qualification-dir "$qual" --qualification-sha256 "$summary_sha" \
  --trusted-local-host --confirm-isolated-free-account --out "$out"
```

The older staged `v2_live_cycle` entry point uses the same two required
qualification arguments (with optional `--native-ecc`). Do not run multiple
campaigns in parallel or restart a failed campaign automatically. Return
only sanitized summary files. The final verifier binds every sealed stage
evidence to the same resource identity. All production, live admission,
publication, autonomous TDD, independent audit and GitLab flags remain false.
No provider or GitLab calls are made by the synthetic jobs.
