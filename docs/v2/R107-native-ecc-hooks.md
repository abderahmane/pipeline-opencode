# R10.7 — Native ECC change hooks in the admitted edit-only path (candidate)

Base: R10.6 (reconstructed 693-file reference). This patch adds a small native
plugin using the R10.4 ECC change-memory implementation and the tested V2 hook
contract. It is **not** the entire R10.5 offline image or a port of all ECC hooks.
The plugin registers only `execute.before` and `execute.after`, checks paired
read/edit calls, records and rereads change metadata via native session storage.
No custom tools, model routes, shell, new network, MCP, skill or subagent grants.
The exact fixed local plugin directory is the one new `plugin.use` allow rule;
all existing denials, read/edit gateway filtering, independent session reading,
export guarding and test/commit/publication rules remain in place. The trusted
host stages three known source files in the private container tmpfs, checking
SHA256 and setting read-only file modes. It imports no repository plugin code.
The existing four role images and policy key are unchanged. This source change
has not been validated natively yet. The normal V1 default is unchanged.

## One small offline test (no general G0–G4 campaign)

Use the same machine/daemon where the reviewed R10.2-C images, lock with four
sibling reports, matching restricted seccomp and scanner are present. WorkBuddy
previously had those resources; a Mac with the older Gateway is not automatically
compatible. Do not replace image IDs or scanner hashes to force admission. Use
actual absolute paths, a fresh output path, and a filesystem supported by the
worktree packer (e.g. the WorkBuddy tmpfs used in the successful R10.2-C campaign).

```sh
python3 -m scripts.v2_operator ecc-native-check \
  --out "$HOOK_OUT" --lock "$LOCK" --seccomp "$SECCOMP" \
  --scanner "$SCANNER" --scanner-sha256 "$SCANNER_SHA"
```

The command runs exactly one synthetic edit (red -> green), no paid provider
calls, GitLab calls, image builds or pulls. Existing fixture/ledger reconciliation,
independent session reader and export guard must all succeed. New checks require
one setup, matching before/after hooks and an actual memory write/read, with
bounded records checked against gateway tool counts. It refuses missing or
unexpected events. Return `probe.json`, `native-hooks.log` and the run's
`evidence.json`/`run-state.json` for review. Keep the whole output directory on
the host for the next step. Failure evidence is retained; do not broaden plugin
permissions to force success. No standalone binary/plugin execution was possible
in our development container, so the exact runtime resource identifier and hook
contract are still subject to this targeted native test.

## Real pilot only after the offline test passes

Use the R10.6 `v2_operator run` or `issue-run` command exactly as documented in
R106-pilot-monitor.md, adding this argument:

```sh
--ecc-native-proof "$HOOK_OUT/probe.json"
```

The controller validates the local proof's lock, agent image, plugin source
identity and evidence file hash before opening the provider key or launching a
real model run. This is an operator-controlled local proof, not an externally
signed security attestation. The real run must also satisfy the new observation
checks for each development/correction attempt; a failed check never advances
to tests or commit. Evidence is stored alongside the run. No automatic fallback
to advisory-only or V1. Omit the flag to retain the original R10.6 pilot, which
uses ECC guidance only. Explicit real provider and separate draft-publication
authorizations remain necessary. Monitor displays hooks requested, not a claim
that hooks succeeded. Do not expose the monitor publicly.

## Limits

This is native change hooks plus session-local metadata only; the original ECC
vault, automatic learning, full ECC commands, eight custom tools, skills and
subagents have not been admitted to the real pipeline. Those remain in the
separate R10.5 packaged offline exercise. No real OmniRoute/GitLab run, iPhone
run or native runtime qualification is claimed. Existing G1 lock still admits
the original images, not this new host-staged plugin as a separately qualified
runtime. No unrestricted production or default-version change is authorized.
