# V2 installer: offline CGROUP v1 compatibility

`PIPELINE_V2_INSTALLER_MODE=strict` (default) preserves the existing installer checks.
Explicit `offline-compatible` permits Linux AMD64 Docker with CGROUP 1 or 2 for the installer only. Intel macOS still requires `PIPELINE_CGROUP_REQUIRED=false`.

    export PIPELINE_CGROUP_REQUIRED=false
    export PIPELINE_V2_INSTALLER_MODE=offline-compatible
    make build-v2
    make v2-status
    make smoke-v2

CGROUP 1 never grants pipeline admission, never reports pipeline resources ready, and `make cgroup-check` returns 1 with `DOCKER_CGROUP_V1_OFFLINE_ONLY`. Existing image integrity checks, smoke flags, and runtime admission rules remain unchanged. Build still requires a clean tracked commit. Actual Docker support for the smoke flags must be verified on the target. ARM64 and Windows are not implemented by this change.
