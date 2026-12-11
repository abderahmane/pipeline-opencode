# R11.0 — ECC and the synthetic pipeline on the same project

Base: R10.9 incremental patch on the user's verified R10.8 Git export
(`a886caf40f0da90e46e3b7ea55dc9c0b843d063e`), 705 source files. R10.9's actual
user HEAD was not received. This patch must not be applied to an older base.

## One local check, no provider or image rebuild

The exact R10.5 packaged image exercised successfully on the user's Mac is
`sha256:3ca79a5f5ef0f1f1226bb24ebcb6a7b4b0d33dfb28ce123394ec57001a02bea3`.
The command refuses if that image is unavailable, never pulls an image and
never replaces the R10.2-C admitted image. It mounts only the new synthetic
controller read-only into the existing fixed fixture entrypoint. It does not
mount the user repository, home, Git credentials, API keys or Docker socket.
The container remains non-root, network none, read-only root filesystem,
capabilities dropped, no-new-privileges, tmpfs for its disposable work.

```sh
make ecc-pipeline-v2
```

Equivalent: `python3 -m scripts.v2_ecc_joint_mac run`. Use `--out` with an
existing output parent when `$HOME/Downloads` is not available. It creates a
private `R110-ECC-*` report directory and a small ZIP. This command tests one
fixture; it is NOT another G0–G4 campaign. No historical V1 build, Compose or
pipeline entrypoint is changed. No need to rerun R10.5 or R10.8 separately.

The new synthetic exercise orders native plan -> edit -> TDD/build-fix ->
correction -> review/security. The trusted fixture controller executes its own
fixed npm test at the initial, intermediate and final source states; it records
exit codes [1,1,0], exact source identities, unchanged test identity and test
output. It rejects extra tracked/untracked modifications, mismatched native
replays, missing children, wrong phases and incomplete native evidence. It
commits only after the existing R10.5 native evidence checks (including session
memory and vault restoration) succeed on that same fixture. The host validates
the final report and ordered progress, including all 21 correlated native tool
results (19 initial, 2 resumed) and the five distinct linked child sessions.
Commands and corrections are scripted by a local fake provider: this does not
prove reasoning quality, useful child-agent output or arbitrary task execution.
The original eight tools still include command suggestions, not unrestricted
shell execution. Only the fixed npm test is executed by the controller.

## Read-only supervision

While the test runs, use its printed report directory in a separate terminal:

```sh
python3 -m scripts.v2_ecc_joint_mac monitor --directory "$REPORT_DIR" --port 8787
```

Open `http://127.0.0.1:8787` or tunnel the loopback port through a private,
authenticated SSH connection to Safari. No public bind, no arbitrary logs,
file access, controls, prompts or credentials. Subagent labels are restricted
to the five named commands. `REQUEST_OBSERVED` is not completion; `WAIT_RETURNED`
is not the final host-validated verdict. Status remains NOT_FINAL until the
host result exists and the log hash and report verify. Crash/timeout may leave
last observed state; there is no fabricated liveness indicator.

## Actual limits — no silent promotion

This is a same-project offline ECC workflow in the **separate R10.5 sandbox**.
It does not grant the real R10.9 read/edit Gateway additional tools or native
subagents. The R10.8 admitted synthetic pipeline and R10.9 real pilot are
unchanged; they are still the separate qualified-boundary paths. Neither the
historical Docker build default (V1) nor production status is switched. The
existing monitor for the real pipeline remains available, with no new native
child events in that path. The additional mobile view is for this offline
workflow only. All other plugins, unrestricted ECC hooks, actual provider,
GitLab and mobile access remain unverified. OmniRoute is out of scope.

The development environment has no Docker executable or native V2 process,
so the new joint exercise is not claimed PASS. Unit/controller tests use local
Git/npm and synthetic protocol fixtures. A local user Git ZIP after applying
this incremental patch is required before any WorkBuddy transmission.
