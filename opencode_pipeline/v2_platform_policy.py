"""Operator-selected Docker host policy for the V2/V3 LIVE controller.

cgroup v2 is the default. cgroup v1 is an explicit operator choice
(``PIPELINE_CGROUP_VERSION=1``) and is admitted only when the daemon can enforce
the same memory, swap, PID, CPU and seccomp restrictions. Nothing here reads
issue text or target-repository content, and nothing relaxes a container flag.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

VERSION_ENV = 'PIPELINE_CGROUP_VERSION'
EMULATION_ENV = 'V2_ALLOW_AMD64_EMULATION'
DOCKER_INFO = '{{.OSType}}/{{.Architecture}}/{{.CgroupVersion}}'
NATIVE_ARCHITECTURES = ('x86_64', 'amd64')
EMULATING_ARCHITECTURES = ('aarch64', 'arm64')
V1_CAPABILITIES = ('MemoryLimit', 'SwapLimit', 'PidsLimit', 'CpuCfsPeriod', 'CpuCfsQuota')
# Deliberately small fixed values for the kernel witness, not business limits.
PROBE_MEMORY = 64 * 1024**2
PROBE_PIDS = 32
PROBE_PROGRAM = '''import json
from pathlib import Path
def read(*names):
    for name in names:
        try:
            return int(Path('/sys/fs/cgroup', name).read_text().strip())
        except (OSError, ValueError):
            pass
    return None
print(json.dumps({
    'memory': read('memory/memory.limit_in_bytes'),
    'memory_swap': read('memory/memory.memsw.limit_in_bytes'),
    'pids': read('pids/pids.max'),
    'cpu_quota': read('cpu/cpu.cfs_quota_us', 'cpu,cpuacct/cpu.cfs_quota_us'),
    'cpu_period': read('cpu/cpu.cfs_period_us', 'cpu,cpuacct/cpu.cfs_period_us'),
}))
'''


def cgroup_version(env: Mapping[str, str]) -> str:
    value = (env.get(VERSION_ENV) or '2').strip()
    if value not in ('1', '2'):
        raise ValueError('invalid-pipeline-cgroup-version')
    return value


def emulation_allowed(env: Mapping[str, str]) -> bool:
    value = (env.get(EMULATION_ENV) or 'false').strip().lower()
    if value not in ('true', 'false'):
        raise ValueError('invalid-v2-allow-amd64-emulation')
    return value == 'true'


def architectures(env: Mapping[str, str]) -> tuple[str, ...]:
    """Daemon architectures able to run the pinned linux/amd64 images."""
    return NATIVE_ARCHITECTURES + (EMULATING_ARCHITECTURES if emulation_allowed(env) else ())


def check_v1_capabilities(info: Mapping[str, Any]) -> None:
    if any(info.get(name) is not True for name in V1_CAPABILITIES):
        raise ValueError('cgroup-v1-resource-limits-unavailable')
    options = info.get('SecurityOptions')
    if not isinstance(options, list) or not any(
            isinstance(item, str) and item.startswith('name=seccomp') for item in options):
        raise ValueError('cgroup-v1-seccomp-unavailable')


def require_daemon(env: Mapping[str, str], query: Callable[[str], str]) -> int:
    """Check the local daemon; ``query`` runs ``docker info --format <value>``."""
    wanted = cgroup_version(env)
    reason = f'linux-amd64-cgroup-v{wanted}-required'
    accepted = {f'linux/{arch}/{wanted}' for arch in architectures(env)}
    if query(DOCKER_INFO).strip() not in accepted:
        raise ValueError(reason)
    if wanted == '1':
        try:
            info = json.loads(query('{{json .}}'))
        except (ValueError, TypeError):
            raise ValueError('cgroup-v1-docker-info-invalid') from None
        if not isinstance(info, dict):
            raise ValueError('cgroup-v1-docker-info-invalid')
        check_v1_capabilities(info)
    return int(wanted)


def probe_cgroup_v1(command: Callable[[list[str]], str], image: str, seccomp: Path) -> dict[str, int]:
    """Prove the v1 kernel really applies the limits Docker reports.

    Inspecting a created container shows the request only. This one reads the
    controller files from inside a disposable, unprivileged, offline container.
    """
    raw = command([
        'docker', 'run', '--rm', '--pull', 'never', '--network', 'none', '--read-only',
        '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
        '--security-opt', 'seccomp=' + str(seccomp), '--ipc', 'none', '--user', '1000:1000',
        '--memory', str(PROBE_MEMORY), '--memory-swap', str(PROBE_MEMORY),
        '--pids-limit', str(PROBE_PIDS), '--cpus', '1', '--log-driver', 'none',
        '--entrypoint', 'python3', image, '-I', '-c', PROBE_PROGRAM,
    ])
    try:
        row = json.loads(raw)
        enforced = (row['memory'] == PROBE_MEMORY and row['memory_swap'] == PROBE_MEMORY
                    and row['pids'] == PROBE_PIDS and row['cpu_period'] > 0
                    and row['cpu_quota'] == row['cpu_period'])
    except (ValueError, TypeError, KeyError):
        raise ValueError('cgroup-v1-enforcement-unproven') from None
    if not enforced:
        raise ValueError('cgroup-v1-enforcement-unproven')
    return dict(row)
