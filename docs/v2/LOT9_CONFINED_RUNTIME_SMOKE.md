# Lot 9 — runtime confiné, première recette synthétique

Increment after `opencode-V2-L09-confinement-socle.patch`. Not a closure
candidate. No modifications to V1 or to the production runner.

The first isolated real-runtime recipe (`python3 -m scripts.v2_confined_runtime`)
uses the earlier pure confinement contract for both clean fixture phases.
It requires an existing local pilot image and an operator-reviewed Docker
seccomp allowlist (`--seccomp-base`), an explicit `--authorize-synthetic` flag,
a new `--out` directory, and no configured external credentials/context override.
It never pulls or rebuilds an image. The trusted gateway runs the existing
synthetic delegation fixture, not a real upstream. The agent receives only a
fixed launcher, phase configuration and random synthetic token, with no host
bind mount, no `.git`, and its own volume. The gateway alone uses the existing
trusted source-code fixture mounts. Volume helpers are not agents.

The control sends a synthetic nonce to the gateway before the agent starts. A
403 and the first ledger request/result pair must agree. Subsequent nonce hits
are violations, including in escaped JSON; the detector is literal, not a
proof against arbitrary encodings or covert channels. The nonce is never
stored in the ledger; no call is forwarded or budget reserved for a hit.
The per-run token is destroyed with the gateway container. All returned
statuses remain limited to the smoke scope. Any missing control or incomplete
transport refuses a PASS. Output guard results, host witness fingerprints,
container stop and the trusted gateway snapshot are recorded in a SHA-256
manifest. Hashes detect changes, they do not authenticate the host.

## Not yet implemented/proved

- No real Docker execution in the development environment; Docker inspect and
  seccomp schema must be observed on the operator's runtime. No H1 image-layer
  content scan or general worktree secret scan. Do not run on an unreviewed
  image or a host containing real secrets; only synthetic pilot data.
- The first recipe covers clean TDD and code-review delegation only, not
  hostile variants, new filesystem attack cells or the historical B0 control.
- No independent session acquisition from the agent tmpfs after exit, no
  network/DNS/cgroup proof, no host inotify detector, no complete preflight.
- Host subprocess output is bounded by the fixed fixture and the archive guard
  after capture, not a hardened streaming exporter; volume quota and bounded
  export capture remain to implement for hostile execution.
- Q0–Q9 resumable qualification, actual integration with the real worktree and
  L10–L16, static hygiene verification, and an authenticated evidence pack
  remain open. A smoke PASS never grants qualification or promotion.

Keep the earlier historical failures. Do not replace their evidence with
this report or relaunch the old 96 canaries against an unchanged boundary.
