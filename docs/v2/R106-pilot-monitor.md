# R10.6 — real V2 pilot entrypoint and private supervision

Base: R10.5 **revised** (689 files, including the evidence-fix). The Mac native
packaged exercise R105-ECC-xo7zpbq1 is a separate offline ECC test: it is not
proof that the admitted real provider path loads that native plugin. The
qualified R10.2-C roles and G1 image lock remain unchanged. No Docker build,
new general qualification, new provider permission or V1 default change.

## One real pilot, without a new test campaign

Run from the OpenCode repository root, using the **same local daemon**, exact
reviewed image IDs, scanner binary and seccomp file matching the admitted G1
lock. The `agent-image.lock.json` must have the four sibling `*-image.json`
reports. The R10.2-C WorkBuddy evidence ZIP includes the lock and reports in
`04-G1/` and the restricted seccomp file in `05-G2/seccomp.json`. The scanner
binary and images are NOT in the evidence ZIP. Its Linux scanner hash cannot
be substituted for a Mac binary. On a different host, reuse only resources
whose identities the existing lock accepts; don't rewrite the lock to make
it pass. The WorkBuddy Gateway image `adf5c002...` is different from the old
Mac Gateway `d3a88567...`.

Use a small trusted Git Python/unittest project, with at least one existing
application file, actual tests, and a full pinned commit. Use the operator's
approved OmniRoute model, network and key file. Never paste API keys in chat,
arguments, reports, or source. A real request may cost money. Keys must be
private 0600 files outside the project and output directories. Do not test on
RIMSPOTS or a production repository. Commands below contain placeholders,
not discovered local paths. Set these shell variables to actual absolute
canonical paths/values first:

```sh
# Optional resource check only (no tests, builds, pulls or AI calls)
python3 -m scripts.v2_operator check \
  --lock "$LOCK" --seccomp "$SECCOMP" --scanner "$SCANNER" \
  --scanner-sha256 "$SCANNER_SHA" --ecc-source "$ECC_SOURCE"

# Actual pilot. OUTPUT and MONITOR are distinct new private directories.
python3 -m scripts.v2_operator run \
  --source "$SOURCE" --commit "$COMMIT" --out "$OUTPUT" \
  --task-file "$TASK" --allow app.py --ecc-source "$ECC_SOURCE" \
  --model "$MODEL" --egress-network "$NETWORK" --key-file "$OMNI_KEY" \
  --lock "$LOCK" --seccomp "$SECCOMP" --scanner "$SCANNER" \
  --scanner-sha256 "$SCANNER_SHA" --monitor-dir "$MONITOR" \
  --max-calls 12 --seconds 180 --timeout 120 --authorize-real-provider
```

The new `v2_operator` entrypoint selects V2 without any fallback. It supplies
the verified ECC TDD recipe by default (`--ecc-command plan` overrides it).
The original CLI and normal V1 Docker commands still behave as before. This
is not a native ECC slash-command execution: only original hash-checked
command/agent instructions are given to the read/edit-only pilot. Native ECC
plugin and its 25 subagents remain outside this admitted execution boundary.
The separate packaged R10.5 image is not substituted for the admitted agent.

For a selected GitLab issue, use `issue-run` instead of `run`, omit `--task-file`,
add the existing `--gitlab-url`, `--project`, `--target`, `--issue-project`,
`--issue`, `--allowed-author` and `--gitlab-key-file` parameters. Add
`--authorize-draft-publication` only when a draft branch/MR is explicitly
wanted. No merge or issue mutation is performed. See R102-B-gitlab.md.

## Read-only progress (optional)

Start the monitor in another terminal after the new monitor directory exists:

```sh
python3 -m scripts.v2_operator monitor --directory "$MONITOR" --port 8787
```

Open http://127.0.0.1:8787 locally. From another machine, use a private SSH
local port forward (e.g. `ssh -N -L 8787:127.0.0.1:8787 user@vps`) or a
properly authenticated private tunnel, then open the local URL in Safari.
The server binds to loopback only and refuses other Host values. It has no
application authentication, so do not publish it on a shared or public
network. No Docker socket, source tree, provider data, paths, secrets, logs,
file editing, agent control or arbitrary file serving. `status` prints the
same sanitized snapshot without a web server. A stale timestamp is not proof
of a running process; crash/kill may leave the last observed phase.

Phases come from the trusted host controller at the points where admission,
development, testing, correction, commit, bundle and optional publication
actually begin. Terminal success is recorded only after the existing runner
returns PASS. There is no invented percentage or simulated agent activity.
The monitor does not authorize, retry or advance the pipeline.

## Remaining integration boundary

Native plugin registration, its executable hooks, memory and delegated
sessions inside the *real* admitted agent would require a new least-privilege
runtime profile, pinned image, gateway tool contract and targeted real tests.
The existing boundary rejects anything outside read/edit. We deliberately do
not enable shell/subagent/plugin calls, change the G1 lock, or silently
remove the PILOT_ONLY marker to make it appear complete. Normal `make build`
and historical Compose remain V1 until the native joint path is ready.
The monitor shows host phases, not a live native agent tree. No live provider
or GitLab execution is claimed in this patch. R10.5's offline ECC image remains
unchanged, including its fixture-only entrypoint.
