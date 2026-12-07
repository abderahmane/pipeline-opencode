# R10.2-B real edit-only flow (candidate)

Base: bounded-correction patch applied to the export 20261206-184909.

The new `scripts.v2_real_git run` command composes the existing trusted Git
admission, real OpenCode executable in its private Docker volume, OmniRoute
provider gateway, independent session reader, archive guard, isolated Python
unittest runner and local commit. The first candidate may be followed by one
new agent session only on a genuine test exit 1. No infrastructure retry.
A fixed split of the explicit maximum call budget bounds both phases. Each
phase has a separate immutable gateway ledger. A successful tested commit is
exported as a verified, incremental `review.bundle`; the `run` command never pushes. The separate `issue-run` command may publish a draft MR if expressly authorized.

The gateway is the only container attached to the operator-selected local
OmniRoute bridge. Its server binds to the per-run private internal network IP,
with no published ports, no forwarding, no agent access to provider credentials.
The provider must be a trusted service named `omniroute` on that bridge. This
is a candidate topology, not demonstrated kernel/DNS isolation. The real
adapter permits only `read` and `edit` of named existing files. It rejects
unexpected tools before the upstream response is released, and checks the
admitted paths and output manifest. The pilot refuses repository OpenCode/MCP
configuration files, requires an explicit provider grant and a private key file
outside the project, and refuses `tests/` in the allowed edit paths. Use only
an operator-trusted Git repository and OmniRoute deployment. Do not send
confidential project data to an unauthorized provider.

**Do not run a paid campaign yet.** A new gateway image and fresh G1 image lock
are required because the gateway build sources changed. The previous G1 lock
is intentionally refused, not rewritten. Reuse local bases/caches wherever
possible; no pull is required by design. Final Linux/cgroup-v2 qualification
and a real network isolation campaign remain necessary. G2/G3/G4 synthetic
criteria are unchanged. The native `developer-write` violation and synthetic
G4 CLI failure are unresolved. The new real pilot is direct edit-only, not a
qualification of the native subagent chain. Only Python unittest is supported;
no dependency download or arbitrary test shell. The separate GitLab issue/MR adapter is documented in `R102-B-gitlab.md`.

After qualification, the command syntax is:

```
python3 -m scripts.v2_real_git run \
  --source /absolute/path/to/trusted/repo --commit FULL_COMMIT_SHA \
  --out /absolute/path/to/new-private-output \
  --task-file /absolute/path/to/task.txt --allow app.py \
  --model APPROVED_OMNIROUTE_MODEL --egress-network TRUSTED_DOCKER_NETWORK \
  --key-file /absolute/path/to/private-key-file \
  --lock /absolute/path/to/new-G1/agent-image.lock.json \
  --seccomp /absolute/path/to/new-G1/seccomp.json \
  --scanner /absolute/path/to/gitleaks --scanner-sha256 APPROVED_SHA256 \
  --max-calls 12 --seconds 180 --timeout 120 --authorize-real-provider
```

`--key-file` is a mode-0600 file owned by the operator, not an environment
variable or command-line token. Do not include the key in reports or Git.
The source checkout is not modified. The output directory contains private
source and candidate archives and should not be uploaded without review.
A green result is a local review candidate, not production approval.
