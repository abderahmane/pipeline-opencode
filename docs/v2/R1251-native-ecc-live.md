# R12.5.1 candidate — opt-in native ECC commands for the public LIVE pilot

> Historical instructions. For current staged LIVE commands, use
> [R12.6.2](R1262-qualified-live.md), which requires fresh qualified resources.

Base tree: `0d67f444f67dc3992da041dd42546304dcafa513`.

This increment keeps the previously qualified sequential public exercise and
adds an explicit `--native-ecc` mode. Plan remains a regular planner session;
the four developer stages invoke `/tdd`, and the two auditor stages invoke
`/code-review`, using the native `session.command` API. The source catalogue
is extracted from the existing pinned ECC image and verified using the
existing manifest. No additional tools or permissions are granted. The
independent reader must observe the expanded command in the root user
message. The campaign controller checks the matching sealed evidence hash
before proceeding. Existing mode (without the flag) is unchanged.

After the automatic GitHub checks and a successful original WorkBuddy LIVE
pilot, use the same trusted Linux host, private persistent HOME, reviewed
FreeLLMAPI configuration and isolated account. See R1250-live-staged-cycle.md.
Check the remaining quota and obtain explicit authorization before each
campaign. Do not run multiple campaigns in parallel or reset the registry.

```sh
out="$HOME/v2-live-ecc-$(date -u +%Y%m%dT%H%M%SZ)"
python -m scripts.v2_live_cycle --trusted-local-host \
  --confirm-isolated-free-account --native-ecc --out "$out"
```

Expected only after actual execution: `LIVE_STAGED_PUBLIC_CYCLE_PASS`,
`native_ecc_stage_commands_observed=true` and six command witnesses in
`native_ecc_stage_commands`. Return only summary.json; if blocked, return
also the relevant stage summary.json. Do not send credentials, database,
raw session stores or logs. A wrong result or missing witness blocks the
campaign. Do not automatically retry. No change to the quota (100), provider,
models, V1, main or production admission.

This remains a public, fixed, sequential exercise. The controller prescribes
all test content and implementation stages. LIVE parent-child delegation,
autonomous TDD, full ECC command/profile catalogue, independent semantic
audit, cross-host quotas, real GitLab access and production qualification
are not delivered or qualified here. All broad admission flags stay false.
Local unit tests exercise contracts and launch construction; Docker, native
command execution and actual inference require their respective CI/host gates.
