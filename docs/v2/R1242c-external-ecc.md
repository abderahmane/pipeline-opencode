# R12.4.2c — External native ECC command fixture and frozen RED/GREEN

Base tree: `53c0c7c8af40ea0f246d3d75be9b4c35ebbea2e6`.

The R12.4.2b external delegation fixture was reported successful for both
parent/child cases. This increment adds a separate, automatic, credential-free
qualification job `gateway-native-ecc-fixture`. It never calls a real upstream.
The original delegation fixture and historical admission gates stay in place.

* Read the original ECC 2.2.3 catalogue from the pinned ECC image through
  `v2_actions_prepare.ecc_source`, verifying all 53 source digests. Use the
  existing verified `guidance` extraction; do not import legacy grants.
* Register only `/tdd` (developer) or `/code-review` (auditor) in the existing
  restricted parent profile. Both commands are bound to the existing synthetic
  orchestrator, not the original ECC agent configuration. Invoke the existing
  native `session.command` API, not a textual imitation of a slash command.
* Keep the same external fixture routes, call budgets, tool restrictions,
  no-secret and export guards. The independent store reader must reconcile
  both sessions, ledger and complete command expansion. Missing evidence blocks.
* Run the same controller-authored canary assertion in the pinned helper with
  a read-only work mount and network disabled, before any gateway/agent activity
  (exit 1 with an assertion failure), and after the verified edit (exit 0).
  Verify the export did not change during GREEN. Never execute agent-written
  code on the host. The test is outside the agent's work volume.

Expected artifact: `gateway-native-ecc-fixture-<run>-<attempt>/summary.json`,
status `FIXTURE_NATIVE_ECC_RED_GREEN_PASS`; both cases PASS, `ecc_command.status`
PASS, `red.status=RED_OBSERVED`, `green.status=GREEN_OBSERVED`, identical frozen
test digests, `real_inference_calls=0`.

No environment variables or secrets are needed; do not dispatch LIVE for this
increment. A successful fixture would prove two command expansions in native
sessions and an independently observed synthetic RED/GREEN, NOT execution of
the entire ECC catalogue, an agent-authored RED test, a REFACTOR stage, or a
real audit/correction loop. Global `native_ecc_commands_qualified`,
`tdd_cycle_qualified`, `audit_independence_proven`, `production_ready`, and
`live_admission` deliberately remain false. `pilot_only` stays true.
