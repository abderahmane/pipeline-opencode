# R10.3 — ECC 2.2.3 preview for OpenCode 2.3.0

This is a separate **offline compatibility preview**, not a replacement of the qualified R10.2-C pilot or the default V1 Docker image. It never enables ECC in the pilot profile. The only supported execution location is the disposable `/tmp/ecc-v2-work` fixture in the Docker exercise.

## Apply and run on the Mac

Base: R10.2-C with `opencode-V2-R10.2C-from-current-8d44ac5.patch` already applied, and the `opencode-V2-R10.2C-ECC-mac-probe.patch` that produced the previous logs and source export.

```
git apply --check ~/Downloads/opencode-V2-R10.3-ECC-preview.patch &&
git apply ~/Downloads/opencode-V2-R10.3-ECC-preview.patch
python3 scripts/v2_ecc_port_mac.py
```

The single exercise uses the existing local V1 image `opencode-pipeline`, and extracts only the verified OpenCode 2.3.0 binary from the existing pinned Agent image. It verifies the ECC 2.2.3 source identities in the V1 image against the exported source manifest. It runs with no external network, no Docker socket, no project or user-home mount, no real provider credentials, read-only root, uid 1000, no capabilities and temporary writable directories. It uses an ephemeral loopback synthetic model; no paid AI or GitLab. No image rebuild or downloads. The original ECC/V1 installation and R10.2-C production configuration are unchanged. The script automatically produces `~/Downloads/R103-ECC-*.zip`, including native.log and image identities, even if the exercise fails. Upload that file for review.

## Implementation and limitations

- Seven original ECC tool implementations adapted from the user's `ecc-source.zip`: old `tool.schema` declarations translated to JSON Schema, old plugin import removed; preserved tool logic. Git summary subprocess is bounded and external diff/textconv are disabled. Some original ECC tools generate commands or report pending analysis rather than running commands. They still do so here. This is not a vulnerability scanner certification.
- Eighth tool, `changed-files`: session-scoped tracking with JSON or a flat text listing; exact old nested-tree rendering is not yet ported. File effects tracked only for completed native edit/write callbacks, not for all watcher events.
- V2 structural entrypoint and registrations for before/after tool execution, shell environment, compaction guidance, permission audit, and lifecycle events. No automatic permission approval or policy change. Warnings, tracking, environment, compaction and lifecycle logic are exercised by local contract tests using fake V2 context; real SDK/server compatibility is not asserted from these tests.
- Strict auto-format/tsc execution, desktop notifications, watcher/todo events and persistent ECC memory are not yet ported. The command/skill files are copied only into disposable configuration; actual ECC command execution, agent delegation, skills, MCP and other plugins remain to be tested. Legacy agent settings/instructions are deliberately not activated in this isolated exercise. The original configuration is not replaced in the image.
- No `@opencode-ai/plugin` dependency at runtime. The entry uses a structural `{id, setup}` definition according to the V2 loader contract; actual OpenCode 2.3.0 load must be observed on the Mac. Documentation: https://opencode.ai/docs/build/plugins/migrate-v1 and https://opencode.ai/docs/build/plugins/server/.
- The native offline harness requires correlated tool results, eight observed custom tool callbacks, an actual native edit, console warning and shell environment evidence; it reports `PASS_NATIVE_OFFLINE` only when all those observations match. It does not imply full ECC qualification, persistent memory, real OmniRoute, or production permission.

## Local tests

```
node --test scripts/ecc_v2_port/test_bridge.mjs
python3 scripts/ecc_v2_port/test_native_fixture.py
```

These tests do not invoke OpenCode. The native exercise requires the operator's existing Docker images. No G0–G4 rerun is requested.

Source attribution: ECC 2.2.3, Affaan Mustafa and ECC contributors, MIT license according to the exported package metadata. Upstream: https://github.com/affaan-m/ECC . Original source hashes in `source-sha256.json`; original V1 files are not modified.
