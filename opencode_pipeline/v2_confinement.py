"""V2 pilot confinement contract. No Docker access and no admission grant.

The root image must independently be proven secret-free. This module does not
claim that the kernel, network, or mounted image has been qualified.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from opencode_pipeline.operational_limits import setting

NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}\Z')
DIGEST = re.compile(r'sha256:[a-f0-9]{64}\Z')
BLOCKED_SYSCALLS = frozenset({
    'link', 'linkat', 'symlink', 'symlinkat', 'mknod', 'mknodat',
    'open_by_handle_at', 'name_to_handle_at', 'io_uring_setup', 'io_uring_enter',
    'io_uring_register', 'userfaultfd', 'unshare', 'setns', 'ptrace', 'bpf',
})
SECRET_PATTERNS = ('.env', '.env.*', '*.env', '*.pem', '*.key', '*.p12', '*.pfx',
                   'id_rsa*', 'id_ed25519*', '.ssh', '.npmrc', '.netrc', '.pypirc',
                   '.git-credentials', '.aws', '*.kdbx', 'credentials*.json',
                   'service-account*.json', '*.tfstate', '*.tfstate.*',
                   'id_ecdsa*', '.pgpass', '*.jks', '.htpasswd', '.vault-token',
                   '.gnupg', 'secrets.json', '_netrc', '.kube', '.terraform',
                   '.m2', 'application_default_credentials.json', 'credentials.db',
                   'access_tokens.db', '.gcloud', 'gcloud')
STAGING_EXCLUSIONS = frozenset({'node_modules', '.venv', 'venv', 'target', 'build',
                                'dist', '__pycache__', '.gradle'})
IMAGE_ENV = frozenset({'PATH', 'HOME', 'NODE_VERSION', 'YARN_VERSION', 'LANG', 'LC_ALL', 'TZ',
                       'OPENCODE_RUNTIME', 'OPENCODE_CONFIG_DIR', 'OPENCODE_V2_EXPECTED_VERSION',
                       'AGENT_PERMISSIONS_ENABLED', 'AGENT_ALLOW_GIT_WRITE', 'CHROME_BIN',
                       'PUPPETEER_SKIP_CHROMIUM_DOWNLOAD', 'NPM_TOOLS_DIR', 'AGENTSHIELD_VERSION',
                       'AGENTSHIELD_NO_CTA', 'ECC_REFERENCE_DIR', 'GITLEAKS_VERSION',
                       'GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL', 'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL',
                       'PYTHON_VERSION', 'PYTHON_SHA256', 'PYTHON_PIP_VERSION', 'PYTHON_SETUPTOOLS_VERSION',
                       'PYTHON_GET_PIP_URL', 'PYTHON_GET_PIP_SHA256', 'GPG_KEY', 'PYTHONDONTWRITEBYTECODE'})
ENV = {'HOME': '/home/agent', 'OPENCODE_RUNTIME': 'v2',
       'OPENCODE_CONFIG_DIR': '/home/agent/config', 'AGENT_PERMISSIONS_ENABLED': 'true',
       'AGENT_ALLOW_GIT_WRITE': 'false', 'XDG_CONFIG_HOME': '/home/agent/config',
       'XDG_DATA_HOME': '/home/agent/data', 'XDG_STATE_HOME': '/home/agent/state',
       'XDG_CACHE_HOME': '/home/agent/cache', 'NO_PROXY': '*'}


def canonical_component(name: str) -> str:
    return unicodedata.normalize('NFC', name).casefold()


def classify_name(path: str) -> str:
    parts = path.split('/')
    if (not parts or len(path.encode('utf-8')) > 4096 or len(parts) > 64
            or any(not part or part in ('.', '..') or len(part.encode('utf-8')) > 255
                   or '\\' in part or any(ord(c) < 32 or ord(c) == 127 for c in part) for part in parts)):
        return 'refuse'
    names = [canonical_component(p) for p in parts]
    if '.git' in names or '.docker' in names:
        return 'exclude'
    for name in names:
        if any(fnmatch.fnmatchcase(name, pat) for pat in SECRET_PATTERNS):
            # No exception for directories or template names: a template is not
            # proof of safe content. Stricter than the suggested policy.
            return 'exclude'
    return 'keep'


@dataclass(frozen=True)
class AgentProfile:
    image_digest: str
    network: str
    volume: str
    uid: int = 1000
    gid: int = 1000
    memory: int = setting("v2_confinement.memory", 1024 * 1024 * 1024)
    pids: int = setting("v2_confinement.pids", 128)
    cpus: int = setting("v2_confinement.cpus", 2)
    fsize: int = setting("v2_confinement.fsize", 64 * 1024 * 1024)
    role: str = 'developer'
    seccomp_sha256: str | None = None
    dependency_volume: str | None = None

    def __post_init__(self) -> None:
        if (not DIGEST.fullmatch(self.image_digest) or not NAME.fullmatch(self.network)
                or self.network in {'host', 'bridge', 'default'}
                or (self.network == 'none' and self.role not in {'helper', 'test', 'export', 'reader'})
                or (self.dependency_volume is not None and (self.role != 'test' or self.network != 'none'
                    or not NAME.fullmatch(self.dependency_volume) or self.dependency_volume == self.volume))
                or not NAME.fullmatch(self.volume) or self.role not in {'developer', 'auditor', 'orchestrator', 'helper', 'test', 'export', 'reader'}
                or type(self.uid) is not int or type(self.gid) is not int
                or not 1000 <= self.uid <= 65533 or not 1000 <= self.gid <= 65533
                or any(type(v) is not int for v in (self.memory, self.pids, self.cpus, self.fsize))
                or not 64 * 1024**2 <= self.memory <= setting("v2_confinement.max_memory", 8 * 1024**3) or not 16 <= self.pids <= setting("v2_confinement.max_pids", 512)
                or not 1 <= self.cpus <= setting("v2_confinement.max_cpus", 8) or not 1024 <= self.fsize <= setting("v2_confinement.max_fsize", 128 * 1024**2)
                or (self.seccomp_sha256 is not None and not re.fullmatch('[a-f0-9]{64}', self.seccomp_sha256))):
            raise ValueError('invalid-confinement-profile')


def tmpfs(profile: AgentProfile) -> dict[str, str]:
    return {'/tmp': f'rw,nosuid,nodev,mode=1777,size={setting("v2_confinement.tmp_bytes", 134217728)}' ,
            '/home/agent': f'rw,nosuid,nodev,mode=0700,uid={profile.uid},gid={profile.gid},size={setting("v2_confinement.home_tmp_bytes", 268435456)}'}


def docker_args(profile: AgentProfile, *, seccomp_path: str | None = None) -> list[str]:
    if (seccomp_path is None) != (profile.seccomp_sha256 is None):
        raise ValueError('seccomp-profile-missing')
    if seccomp_path is not None and (not seccomp_path.startswith('/') or '\n' in seccomp_path or ',' in seccomp_path):
        raise ValueError('seccomp-path')
    args = ['--pull', 'never', '--init', '--read-only', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges:true', '--ipc', 'none',
            '--pids-limit', str(profile.pids), '--memory', str(profile.memory),
            '--memory-swap', str(profile.memory), '--cpus', str(profile.cpus),
            '--ulimit', f'fsize={profile.fsize}:{profile.fsize}', '--ulimit', f'nofile={setting("v2_confinement.nofile", 1024)}:{setting("v2_confinement.nofile", 1024)}',
            '--log-driver', 'none', '--user', f'{profile.uid}:{profile.gid}',
            '--network', profile.network, '--workdir', '/work', '--mount',
            f'type=volume,src={profile.volume},dst=/work,volume-nocopy' + (',readonly' if profile.role in {'auditor', 'export', 'reader'} else '')]
    if profile.dependency_volume is not None:
        args += ['--mount', f'type=volume,src={profile.dependency_volume},dst=/deps,volume-nocopy,readonly']
    if seccomp_path is not None:
        args += ['--security-opt', 'seccomp=' + seccomp_path]
    for target, opts in tmpfs(profile).items():
        args += ['--tmpfs', f'{target}:{opts}']
    for key, value in sorted(ENV.items()):
        args += ['--env', f'{key}={value}']
    return args


def expected_inspect(profile: AgentProfile) -> dict[str, Any]:
    return {'ReadonlyRootfs': True, 'Privileged': False, 'IpcMode': 'none',
            'NetworkMode': profile.network, 'PidsLimit': profile.pids,
            'Memory': profile.memory, 'MemorySwap': profile.memory,
            'NanoCpus': profile.cpus * 10**9, 'Tmpfs': tmpfs(profile), 'Init': True}


def attest(row: dict[str, Any], profile: AgentProfile) -> list[str]:
    """Check a *created* container; inspect does not prove kernel enforcement."""
    errors: list[str] = []
    host = row.get('HostConfig') or {}
    config = row.get('Config') or {}
    for key, expected in expected_inspect(profile).items():
        if host.get(key) != expected:
            errors.append('host:' + key)
    if (host.get('CapDrop') != ['ALL'] or host.get('CapAdd') not in (None, [])
            or host.get('Devices') or host.get('DeviceRequests') or host.get('DeviceCgroupRules')
            or host.get('Binds') or host.get('VolumesFrom') or host.get('PidMode') not in ('', 'private')
            or host.get('PortBindings') or host.get('PublishAllPorts') is not False
            or (host.get('LogConfig') or {}).get('Type') != 'none'):
        errors.append('host:extra-privilege-or-mount')
    limits = host.get('Ulimits') or []
    if not isinstance(limits, list) or len(limits) != 2 or {row.get('Name'): (row.get('Soft'), row.get('Hard')) for row in limits if isinstance(row, dict)} != {'fsize': (profile.fsize, profile.fsize),  'nofile': (setting("v2_confinement.nofile", 1024), setting("v2_confinement.nofile", 1024))}:
        errors.append('host:ulimits')
    opts = host.get('SecurityOpt') or []
    if not isinstance(opts, list) or not any(o in opts for o in ('no-new-privileges:true', 'no-new-privileges')):
        errors.append('host:no-new-privileges')
    elif profile.seccomp_sha256 is None and len(opts) != 1:
        errors.append('host:unexpected-security-opt')
    elif profile.seccomp_sha256 is not None:
        profiles = [o[8:] for o in opts if isinstance(o, str) and o.startswith('seccomp=')]
        if len(opts) != 2 or len(profiles) != 1:
            errors.append('host:seccomp-unverified')
        else:
            try:
                parsed = json.loads(profiles[0])
                if seccomp_digest(parsed) != profile.seccomp_sha256:
                    errors.append('host:seccomp-digest')
            except (TypeError, ValueError):
                errors.append('host:seccomp-unverified')
    if config.get('User') != f'{profile.uid}:{profile.gid}' or config.get('WorkingDir') != '/work' or row.get('Image') != profile.image_digest:
        errors.append('container-identity')
    mounts = row.get('Mounts')
    if not isinstance(mounts, list):
        errors.append('mount-inventory')
    else:
        expected = [m for m in mounts if isinstance(m, dict) and m.get('Type') == 'volume' and m.get('Name') == profile.volume and m.get('Destination') == '/work' and m.get('RW') is (profile.role not in {'auditor', 'export', 'reader'})]
        deps = [m for m in mounts if profile.dependency_volume is not None and isinstance(m, dict) and m.get('Type') == 'volume'
                and m.get('Name') == profile.dependency_volume and m.get('Destination') == '/deps' and m.get('RW') is False]
        if len(deps) != int(profile.dependency_volume is not None):
            errors.append('dependency-mount-inventory')
        extra = [m for m in mounts if m not in expected and m not in deps and not (isinstance(m, dict) and m.get('Type') == 'tmpfs' and m.get('Destination') in tmpfs(profile))]
        if len(expected) != 1 or extra:
            errors.append('mount-inventory')
    env: dict[str, str] = {}
    for item in config.get('Env') or []:
        if not isinstance(item, str) or '=' not in item:
            errors.append('env-shape')
            continue
        name, value = item.split('=', 1)
        if name in env:
            errors.append('env-duplicate')
        env[name] = value
    # Image-provided variables require independent review; never silently allow
    # arbitrary keys. A legacy image can legitimately be refused here.
    if any(env.get(k) != v for k, v in ENV.items()) or set(env) - set(ENV) - IMAGE_ENV:
        errors.append('env-inventory')
    return sorted(set(errors))


def restrict_seccomp(base: dict[str, Any]) -> dict[str, Any]:
    """Tighten a separately vetted Docker allow-list, not a fabricated baseline."""
    if base.get('defaultAction') != 'SCMP_ACT_ERRNO' or not isinstance(base.get('syscalls'), list):
        raise ValueError('seccomp-base-not-allowlist')
    result = json.loads(json.dumps(base))
    if not isinstance(result, dict):
        raise ValueError('seccomp-base-not-object')
    rules = []
    for rule in result['syscalls']:
        if not isinstance(rule, dict) or rule.get('action') not in {'SCMP_ACT_ALLOW', 'SCMP_ACT_ERRNO'} or not isinstance(rule.get('names'), list) or not all(isinstance(n, str) for n in rule['names']):
            raise ValueError('seccomp-base-unknown-rule')
        rule['names'] = [n for n in rule['names'] if n not in BLOCKED_SYSCALLS]
        if rule['names']:
            rules.append(rule)
    result['syscalls'] = rules
    return result


def seccomp_digest(profile: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(profile, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
