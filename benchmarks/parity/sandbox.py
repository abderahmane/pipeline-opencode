"""Single-run offline Docker preparation and independent functional oracle.

Not a campaign admission mechanism. No provider credentials, external network,
production volumes, or permissive fallback. An unqualified runtime stays invalid.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from benchmarks.parity import cgroup_fixture
from benchmarks.parity.replay import replay
from benchmarks.parity.schema import (
    digest,
    read_bytes,
    read_json,
    valid_id,
    validate_manifest,
)
from benchmarks.parity.v1_evidence import verify_start
from opencode_pipeline.task_file import _parse_header
from scripts import safe_git

_IMAGE = re.compile(r'sha256:[0-9a-f]{64}\Z')
_SOURCE_ROOT = Path(__file__).resolve().parents[2]
_UID = 1000  # Dockerfile asserts the node UID/GID.
_MAX_BUNDLE = 128 * 1024 * 1024


def _private(path: Path) -> None:
    if (path.absolute() != path.resolve() or not path.is_dir()
            or path.stat().st_mode & 0o077 or path.stat().st_uid != os.geteuid()):
        raise ValueError('canonical private directory owned by operator required')


def _separate(path: Path, *sources: Path) -> None:
    if path.absolute() != path.resolve():
        raise ValueError('symbolic path refused')
    if any(path == src or src in path.parents or path in src.parents for src in sources):
        raise ValueError('sandbox must be separate from sources and pipeline')


def _mount(path: Path, target: str, *, writable: bool = False) -> list[str]:
    _private(path)
    if ',' in str(path) or '\n' in str(path):
        raise ValueError('unsafe Docker mount path')
    return ['--mount', f'type=bind,src={path},dst={target}' + ('' if writable else ',readonly')]


def _base(image: str, name: str) -> list[str]:
    if not _IMAGE.fullmatch(image) or not re.fullmatch(r'bench-[0-9a-f]{32}', name):
        raise ValueError('immutable local image ID and unique sandbox name required')
    return ['create', '--name', name, '--pull=never', '--network', 'none',
            '--init', '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges',
            '--pids-limit=512', '--memory=4g', '--cpus=2', '--log-driver=none',
            '--user=1000:1000', '--tmpfs', '/tmp:rw,exec,nosuid,nodev,size=1g',
            '--tmpfs', '/home/node:rw,exec,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=512m']


def v1_command(image: str, name: str, root: Path, repo: str, repo_type: str,
               commit: str, task_name: str) -> list[str]:
    if (not valid_id(repo) or not re.fullmatch(r'[0-9a-f]{40}', commit)
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}\.md', task_name)
            or repo_type not in {'node', 'angular', 'spring', 'gradle', 'flutter', 'python',
                                 'php', 'dotnet', 'go', 'rust', 'ruby', 'docs'}):
        raise ValueError('invalid V1 fixture identity')
    args = _base(image, name)
    for key, value in {
        'OPENCODE_RUNTIME': 'v1', 'SECURITY_PROFILE': 'production', 'DRY_RUN': 'false',
        'DATA_DIR': '/data', 'STATE_DIR': '/state', 'TASKS_DIR': '/bench-input',
        'REPOS': f'{repo}:{repo_type}:main', 'GITLAB_NAMESPACE': 'bench',
        'GITLAB_TOKEN': '', 'TELEGRAM_BOT_TOKEN': '', 'AGENT_RUNNER_URL': '',
        'ORIGIN_BUDGET': 'off', 'ADMISSION_GUARD': 'off', 'MODEL_PROBE_ENABLED': 'false',
        'MODEL_BRANCHE': 'bench-fixture/branch', 'MODEL_DEV': 'bench-fixture/dev',
        'MODEL_FIX': 'bench-fixture/dev', 'MODEL_FALLBACK_ENABLED': 'false',
        'ECC_MODEL': 'bench-fixture/review', 'ECC_MODEL_SECURITY': 'bench-fixture/review',
        'ECC_MODEL_REVIEW': 'bench-fixture/review', 'ECC_MODEL_COMMIT_MESSAGE': 'bench-fixture/commit',
        'ECC_MODEL_BUILD_FIX': 'bench-fixture/dev', 'ACCEPTANCE_MODEL': 'bench-fixture/review',
        'DESIGN_REVIEW_MODEL': 'bench-fixture/review',
        'DESIGN_REVIEW_MODEL_DESIGN': 'bench-fixture/review',
        'DESIGN_REVIEW_MODEL_REQUIREMENTS': 'bench-fixture/review',
        'DESIGN_REVIEW_MODEL_SECURITY': 'bench-fixture/review',
        'SECRET_SCAN_ENABLED': 'true', 'SECRET_SCAN_BLOCKING': 'true',
        'ECC_ENABLED': 'true', 'ECC_AGENTSHIELD_ENABLED': 'true', 'ECC_AGENTSHIELD_BLOCKING': 'true',
        'AGENT_PERMISSIONS_ENABLED': 'true', 'AGENT_ALLOW_GIT_WRITE': 'false',
        'PIPELINE_GIT_HOOKS': 'false', 'PUBLISH_INTEGRITY_CHECK': 'true',
        'ALLOW_UNPROTECTED_PROC': 'false', 'PIPELINE_CGROUP_REQUIRED': 'true',
        'PIPELINE_CGROUP_KILL': 'true', 'PIPELINE_CGROUP_ROOT': '/sys/fs/cgroup',
        'EGRESS_PROXY_REQUIRED': 'true', 'PYTHONPATH': '/bench-input:/app',
        'PYTHONDONTWRITEBYTECODE': '1',
    }.items():
        args += ['--env', f'{key}={value}']
    args += _mount(root / 'input', '/bench-input')
    args += _mount(root / 'data', '/data', writable=True)
    args += _mount(root / 'state', '/state', writable=True)
    return args + ['--entrypoint', 'python3', image, '/bench-input/fixture_forge.py', repo, commit, task_name]


def prepare_v1(manifest: dict, corpus: Path, run_id: str, source: Path, output: Path,
               repo_type: str, image: str) -> dict:
    validate_manifest(manifest, corpus)
    if manifest['corpus']['synthetic'] is not True:
        raise ValueError('fixture diagnostic requires a synthetic corpus')
    run = next((r for r in manifest['runs'] if r['id'] == run_id and r['arm'] == 'v1'), None)
    if run is None:
        raise ValueError('planned V1 repetition required')
    task = next(t for t in manifest['corpus']['tasks'] if t['id'] == run['task'])
    raw = read_bytes(corpus, task['task_file'], 65536)
    if hashlib.sha256(raw).hexdigest() != task['task_sha256']:
        raise ValueError('task identity changed')
    repos, _, _ = _parse_header(raw.decode('utf-8'), None)
    if len(repos) != 1 or not valid_id(repos[0]):
        raise ValueError('single named repository required')
    repo = repos[0]
    task_name = Path(task['task_file']).name
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}\.md', task_name) or not re.fullmatch(r'[0-9a-f]{40}', task['commit']):
        raise ValueError('unsupported fixture identity')
    verify_start(source, task['commit'])
    entries = safe_git._bounded_git(('ls-tree', '-r', '-z', 'HEAD'), source).split('\0')[:-1]
    if len(entries) > 10000 or any(not entry.startswith(('100644 blob ', '100755 blob ')) for entry in entries):
        raise ValueError('only bounded regular tracked files supported')
    _separate(output, source, corpus, _SOURCE_ROOT)
    if not _IMAGE.fullmatch(image):
        raise ValueError('immutable local image ID required')
    output.mkdir(mode=0o700, exist_ok=False)
    for name in ('input', 'data', 'state'):
        (output / name).mkdir(mode=0o700)
    inputs = output / 'input'
    (inputs / task_name).write_bytes(raw)
    bundle = inputs / 'source.bundle'
    safe_git._bounded_git(('bundle', 'create', str(bundle), 'HEAD'), source)
    if bundle.stat().st_size > _MAX_BUNDLE:
        raise ValueError('reviewed source bundle too large')
    verify_start(source, task['commit'])
    scripts = inputs / 'scripts'
    scripts.mkdir()
    (scripts / '__init__.py').write_text('')
    shutil.copyfile(Path(safe_git.__file__), scripts / 'safe_git.py')
    shutil.copyfile(Path(__file__).with_name('fixture_forge.py'), inputs / 'fixture_forge.py')
    provider_package = inputs / 'benchmarks' / 'parity'
    provider_package.mkdir(parents=True)
    (provider_package.parent / '__init__.py').write_text('')
    (provider_package / '__init__.py').write_text('')
    for module in ('fixture_provider.py', 'fixture_proxy.py', 'cgroup_fixture.py'):
        shutil.copyfile(Path(__file__).with_name(module), provider_package / module)
    openssl = shutil.which('openssl', path=os.defpath)
    if openssl is None:
        raise ValueError('openssl required for the local fixture certificate')
    # Older LibreSSL lacks req -addext. Supply the same explicit SAN through
    # an isolated config, without consulting the operator's OpenSSL config.
    config = inputs / 'fixture-openssl.cnf'
    with config.open('x', encoding='ascii') as stream:
        stream.write('[req]\nprompt = no\ndistinguished_name = dn\nx509_extensions = ext\n'
                     '[dn]\nCN = 127.0.0.1\n[ext]\nsubjectAltName = IP:127.0.0.1\n')
    try:
        subprocess.run([openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                        '-config', str(config), '-keyout', str(inputs / 'fixture.key'),
                        '-out', str(inputs / 'fixture.crt')],
                       env={'PATH': os.defpath, 'LC_ALL': 'C'}, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=True)
    finally:
        config.unlink()
    name = 'bench-' + uuid.uuid4().hex
    command = v1_command(image, name, output, repo, repo_type, task['commit'], task_name)
    record = {'schema': 'bench-offline-launch/v1', 'manifest_sha256': manifest['sha256'],
              'repetition_id': run_id, 'image': image, 'commit': task['commit'],
              'bundle_sha256': hashlib.sha256(bundle.read_bytes()).hexdigest(),
              'provider': 'synthetic-chat-completions-candidate',
              'provider_sha256': hashlib.sha256((provider_package / 'fixture_provider.py').read_bytes()).hexdigest(),
              'proxy_sha256': hashlib.sha256((provider_package / 'fixture_proxy.py').read_bytes()).hexdigest(),
              'cgroup_fixture_sha256': hashlib.sha256((provider_package / 'cgroup_fixture.py').read_bytes()).hexdigest(),
              'argv': command, 'campaign_admissible': False}
    (output / 'launch.json').write_text(json.dumps(record, indent=2) + '\n')
    return record


def _run_isolated(command: list[str], name: str, timeout: int, *,
                  delegation: Path | None = None) -> dict:
    """Run a command generated above/below; Docker output is not trusted evidence.

    The local daemon must be reviewed. Never forward a caller's environment.
    No automatic retry; cleanup failure is a hard error.
    """
    if not 1 <= timeout <= 3600 or os.geteuid() != _UID:
        raise ValueError('bounded timeout and dedicated UID 1000 operator required')
    docker = shutil.which('docker', path=os.defpath)
    if docker is None:
        raise ValueError('local Docker CLI unavailable')
    prefix = [docker, '--host', 'unix:///var/run/docker.sock']
    env = {'PATH': os.defpath, 'LC_ALL': 'C', 'HOME': '/nonexistent', 'DOCKER_CONFIG': '/nonexistent'}

    def call(args: list[str], deadline: int, *, capture: bool = False) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(prefix + args, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=deadline, check=False)

    # The command is internally generated; never deserialize and execute arbitrary argv.
    if command[:3] != ['create', '--name', name] or not re.fullmatch(r'bench-[0-9a-f]{32}', name):
        raise ValueError('invalid sandbox command identity')
    v1 = 'PIPELINE_CGROUP_REQUIRED=true' in command
    if v1 != (delegation is not None):
        raise ValueError('V1 execution requires an exclusive cgroup delegation; functional oracle must not mount it')
    if delegation is not None:
        driver, expected = cgroup_fixture.validate_host(delegation)
        info = call(['info', '--format', '{{.CgroupDriver}} {{.CgroupVersion}}'], 10, capture=True)
        if info.returncode or info.stdout.strip() != f'{driver} 2'.encode('ascii'):
            raise ValueError('Docker cgroup v2 driver does not match dedicated parent')
        parent = delegation.name if driver == 'systemd' else expected
        command = command[:3] + ['--cgroupns=host', '--cgroup-parent', parent,
                                  '--mount', f'type=bind,src={delegation},dst=/sys/fs/cgroup',
                                  '--env', f'BENCH_CGROUP_PATH={expected}'] + command[3:]
    created = False
    try:
        if call(command, 30).returncode:
            raise ValueError('Docker create refused; verify local image and daemon')
        created = True
        call(['start', '--attach', name], timeout)
        result = call(['inspect', '--format', '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}', name],
                      10, capture=True)
        if result.returncode or len(result.stdout) > 128:
            raise ValueError('Docker state unavailable')
        fields = result.stdout.decode('ascii').split()
        if len(fields) != 3 or fields[0] != 'exited' or not fields[1].isdecimal() or fields[2] not in ('true', 'false'):
            raise ValueError('Docker completion not established')
        return {'exit_code': int(fields[1]), 'oom_killed': fields[2] == 'true',
                'container_exited': True, 'campaign_admissible': False}
    finally:
        # Attempt removal even when create/start timed out. An unknown cleanup
        # state is a stop, never evidence that sessions were cleaned.
        removed = call(['rm', '-f', name], 30)
        if removed.returncode:
            # Even if create timed out, verify absence, do not assume a failed
            # rm means that no container ever existed.
            remaining = call(['ps', '-a', '--filter', f'name=^{name}$', '--format', '{{.Names}}'],
                             10, capture=True)
            if created or remaining.returncode or remaining.stdout.strip():
                raise ValueError('Docker cleanup not confirmed; stop and investigate')
        if delegation is not None:
            cgroup_fixture.validate_limits(delegation)
            cgroup_fixture.validate_empty(delegation)


def run_v1_diagnostic(plan: dict, root: Path, delegation: Path, timeout: int = 300) -> dict:
    """Use the freshly generated in-memory plan, never a deserialized argv.

    The operator owns an exclusive, disposable parent. A directory flock
    also refuses another cooperating launcher using that parent concurrently.
    """
    cgroup_fixture.parent_identity(delegation)
    fd = os.open(delegation, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = _run_isolated(plan['argv'], plan['argv'][2], timeout, delegation=delegation)
        # Container output remains a diagnostic, not independent attestation.
        result['parent_empty_after_removal'] = True
        result['cgroup_probe'] = read_json(root / 'state', 'fixture-cgroup.json') if (
            root / 'state' / 'fixture-cgroup.json').exists() else None
        result['provider_probe'] = read_json(root / 'state', 'fixture-provider.json') if (
            root / 'state' / 'fixture-provider.json').exists() else None
        probe = result['cgroup_probe']
        provider_probe = result['provider_probe']
        result['offline_diagnostic_passed'] = (
            result['exit_code'] == 0 and not result['oom_killed']
            and isinstance(probe, dict) and probe.get('schema') == 'bench-cgroup-probe/v1'
            and probe.get('campaign_admissible') is False
            and all(probe.get(key) is True for key in ('production_readiness', 'kernel_attach',
                    'setsid_contained', 'kernel_kill', 'witness_removed'))
            and isinstance(provider_probe, dict) and provider_probe.get('schema') == 'bench-provider-observation/v1'
            and provider_probe.get('pipeline_exit_code') == 0
            and provider_probe.get('synthetic') is True
            and provider_probe.get('completion_request_seen') is True
            and isinstance(provider_probe.get('events'), list)
            and any(isinstance(event, dict) and event.get('model') == 'dev' and event.get('status') == 200
                    for event in provider_probe['events']))
        return result
    finally:
        os.close(fd)


def functional_command(image: str, name: str, candidate: Path, oracle: Path) -> list[str]:
    _separate(candidate, oracle, _SOURCE_ROOT)
    _separate(oracle, _SOURCE_ROOT)
    return (_base(image, name) + _mount(candidate, '/candidate') + _mount(oracle, '/oracle')
            + ['--env', 'PYTHONDONTWRITEBYTECODE=1', '--workdir', '/candidate',
               '--entrypoint', 'python3', image, '/oracle/verify.py', '/candidate'])


def prepare_functional(source: Path, task: dict, delivery: Path, output: Path,
                       criterion: Path, approved_sha256: str, image: str,
                       canaries: tuple[bytes, ...] = (), *, patch_name: str = 'candidate.patch') -> dict:
    """Replay and stage a separate, human-reviewed Python oracle; never run it on host."""
    _separate(output, source, delivery, criterion.parent, _SOURCE_ROOT)
    if not _IMAGE.fullmatch(image):
        raise ValueError('immutable local image ID required')
    code = read_bytes(criterion.parent, criterion.name, 65536)
    if hashlib.sha256(code).hexdigest() != approved_sha256:
        raise ValueError('approved functional criterion digest mismatch')
    if any(secret and secret in code for secret in canaries):
        raise ValueError('canary detected in functional criterion')
    output.mkdir(mode=0o700)
    candidate = output / 'candidate'
    result = replay(source, task, delivery, canaries, patch_name=patch_name, export_tree=candidate)
    oracle = output / 'oracle'
    oracle.mkdir(mode=0o700)
    (oracle / 'verify.py').write_bytes(code)
    name = 'bench-' + uuid.uuid4().hex
    command = functional_command(image, name, candidate, oracle)
    return {'schema': 'bench-functional-plan/v1', 'image': image, 'name': name,
            'argv': command, 'criterion_sha256': approved_sha256, 'content_replay': result,
            'sha256': digest({'image': image, 'criterion': approved_sha256, 'replay': result}),
            'campaign_admissible': False}


def run_functional(source: Path, task: dict, delivery: Path, output: Path,
                   criterion: Path, approved_sha256: str, image: str, timeout: int,
                   canaries: tuple[bytes, ...] = (), *, patch_name: str = 'candidate.patch') -> dict:
    """Stage and invoke a reviewed oracle in a fresh container; diagnostic only."""
    plan = prepare_functional(source, task, delivery, output, criterion, approved_sha256,
                              image, canaries, patch_name=patch_name)
    result = _run_isolated(plan['argv'], plan['name'], timeout)
    # A nonzero exit may be an infrastructure failure, not a failing criterion.
    passed = True if result['exit_code'] == 0 and not result['oom_killed'] else None
    evidence = {**plan, 'execution': result, 'functional_exit_success': passed}
    (output / 'functional.json').write_text(json.dumps(evidence, indent=2) + '\n')
    return evidence


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', required=True, type=Path)
    parser.add_argument('--corpus-root', required=True, type=Path)
    parser.add_argument('--run', required=True)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--repo-type', required=True)
    parser.add_argument('--image', required=True)
    parser.add_argument('--execute-offline-diagnostic', action='store_true')
    parser.add_argument('--cgroup-delegate', type=Path, help='exclusive bounded host cgroup v2 child')
    args = parser.parse_args()
    if args.execute_offline_diagnostic != (args.cgroup_delegate is not None):
        parser.error('--execute-offline-diagnostic and --cgroup-delegate must be supplied together')
    manifest = read_json(args.manifest.absolute().parent, args.manifest.name)
    plan = prepare_v1(manifest, args.corpus_root.absolute(), args.run, args.source.absolute(),
                      args.out.absolute(), args.repo_type, args.image)
    if args.execute_offline_diagnostic:
        assert args.cgroup_delegate is not None
        result = run_v1_diagnostic(plan, args.out.absolute(), args.cgroup_delegate)
        (args.out / 'diagnostic.json').write_text(json.dumps(result, indent=2) + '\n')
        if not result['offline_diagnostic_passed']:
            raise SystemExit('Offline diagnostic failed; inspect evidence; campaign remains disabled.')
    print('Prepared offline diagnostic only; campaign admission remains disabled.')


if __name__ == '__main__':
    main()
