"""R11.1 opt-in native ECC candidate on a trusted Git commit, no OmniRoute.

The producer is NOT an admitted Gateway agent. Only the existing independently
qualified host test/commit path can accept its export. No publication.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import ipaddress
import json
import os
import re
import secrets
import selectors
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from opencode_pipeline.operational_limits import setting
from opencode_pipeline.v2_confinement import canonical_component, seccomp_digest
from opencode_pipeline.v2_docker import Docker, host_env
from opencode_pipeline.v2_image_lock import load_lock
from opencode_pipeline.v2_output_guard import MAX_ARCHIVE, validate_archive
from opencode_pipeline.v2_progress import Progress, private_directory
from opencode_pipeline.v2_progress import snapshot as phase_snapshot
from opencode_pipeline.v2_real_flow import review_bundle
from opencode_pipeline.v2_real_git import (
    bounded_diagnostics,
    inventory,
    prepare,
    qualify,
)
from opencode_pipeline.v2_recovery import durable
from opencode_pipeline.v2_test_sandbox import scan_output
from scripts import v2_ecc_joint_mac
from scripts.ecc_v2_port import ollama_compat

COMMANDS = v2_ecc_joint_mac.COMMANDS
IMAGE = v2_ecc_joint_mac.IMAGE
generation_settings = ollama_compat.settings

ROOT = Path(__file__).resolve().parents[1]
# Explicit per-attempt ceiling for slow local CPU inference.
MAX_NATIVE_SECONDS = setting('v2_ecc_local.max_native_seconds', 7200)
MAX_LINE = 4 * ((MAX_ARCHIVE + 2) // 3) + 32
NATIVE_ERRORS = frozenset({'module', 'config', 'filesystem', 'provider', 'native-incomplete', 'setup-incomplete', 'generation-incomplete'})

NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}')
MODEL = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')


# Exact candidate IDs only. The Linux rebuild is an offline-tested candidate,
# not a G1-qualified image or a grant to use the production Gateway.
LINUX_IMAGE = 'sha256:c9a5a17d4ef5b02ae381e41d94cff628f8dbcebaea13844643937b28d64e177c'


def candidate_image() -> str:
    if sys.platform == 'linux':
        return LINUX_IMAGE
    if sys.platform == 'darwin':
        return IMAGE
    raise ValueError('ecc-candidate-platform-unsupported')


class NativeIncomplete(ValueError):
    pass


def endpoint(docker: Docker, network: str, provider: str) -> tuple[str, str]:
    if (not NAME.fullmatch(network) or not NAME.fullmatch(provider)
            or network in ('bridge', 'host', 'none', 'default')):
        raise ValueError('dedicated-local-network-required')
    net = docker.inspect('network', 'inspect', network)
    row = docker.inspect('inspect', provider)
    cid = row['Id']
    attached = row['NetworkSettings']['Networks']
    if (net.get('Internal') is not True or net.get('Driver') != 'bridge' or net.get('Scope') != 'local'
            or row['State'].get('Running') is not True or set(attached) != {network}
            or set(net.get('Containers') or {}) != {cid} or row['HostConfig'].get('PortBindings')):
        raise ValueError('provider-must-be-alone-on-private-internal-network')
    ip = ipaddress.IPv4Address(attached[network]['IPAddress'])
    if not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified:
        raise ValueError('provider-address')
    return cid, str(ip)


def scope(names: dict[str, int], allowed: tuple[str, ...]) -> None:
    if (not allowed or len(set(allowed)) != len(allowed) or not set(allowed) <= set(names)
            or any(any(c in p for c in '*?[]{}') for p in allowed)
            or sum(len(p.encode()) for p in allowed) > 16000):
        raise ValueError('allowed-existing-files-required')
    for name in names:
        parts = [canonical_component(p) for p in name.split('/')]
        if set(parts) & {'.opencode', 'opencode.json', 'opencode.jsonc', '.mcp.json'}:
            raise ValueError('repository-runtime-config-refused')
        if name in allowed and ('tests' in parts or 'test' in parts or parts[-1].startswith('test_')
                                or parts[-1] in {'conftest.py', 'pytest.ini'}):
            raise ValueError('test-files-protected')


class ChildProgress:
    def __init__(self, root: Path):
        self.root = root
        self.phase = 'DEVELOPMENT'
        self.children = dict.fromkeys(COMMANDS, 'WAITING')
        self.write()

    def write(self) -> None:
        private_directory(self.root)
        fd, name = tempfile.mkstemp(prefix='.children-', dir=self.root)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump({'attempt': self.phase, 'children': self.children}, stream)
            os.replace(name, self.root / 'children.json')
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def reset(self, phase: str) -> None:
        self.phase = phase
        self.children = dict.fromkeys(COMMANDS, 'WAITING')
        self.write()

    def event(self, row: Any) -> None:
        if (not isinstance(row, dict) or set(row) != {'event', 'name'} or row['name'] not in COMMANDS
                or row['event'] not in ('child-request', 'child-waited')):
            raise ValueError('native-child-event')
        name = row['name']
        expected, state = ('WAITING', 'REQUEST_OBSERVED') if row['event'] == 'child-request' else ('REQUEST_OBSERVED', 'WAIT_RETURNED')
        if self.children[name] != expected:
            raise ValueError('native-child-order')
        self.children[name] = state
        self.write()


def snapshot(root: Path) -> dict[str, Any]:
    state = phase_snapshot(root)
    from scripts.v2_ecc_joint_mac import private_read
    row = json.loads(private_read(root, 'children.json', 4096))
    if not isinstance(row, dict) or set(row) != {'attempt', 'children'} or not isinstance(row['children'], dict):
        raise ValueError('native-child-monitor-shape')
    children = row['children']
    if (set(children) != set(COMMANDS) or row['attempt'] not in ('DEVELOPMENT', 'CORRECTION')
            or any(v not in ('WAITING', 'REQUEST_OBSERVED', 'WAIT_RETURNED') for v in children.values())):
        raise ValueError('native-child-monitor')
    return {**state, 'scope': 'NATIVE_ECC_LOCAL_CANDIDATE', 'attempt': row['attempt'], 'children': children}


PAGE = b'''<!doctype html><html lang="fr"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ECC local V2</title><style>body{font:16px system-ui;max-width:640px;margin:24px auto;padding:0 16px}li{padding:8px}</style><h1>OpenCode 2.3 / ECC</h1><p>Candidat local, lecture seule. Pas de verdict de revue deduit d'une attente.</p><h2 id="phase">Chargement</h2><ul id="children"></ul><ol id="history"></ol><p id="time"></p><script>function fill(id,items){let n=document.getElementById(id);n.replaceChildren();for(let s of items){let li=document.createElement('li');li.textContent=s;n.append(li)}}async function refresh(){try{let r=await fetch('/status',{cache:'no-store'});if(!r.ok)throw Error();let s=await r.json();document.getElementById('phase').textContent=s.phase+' / '+s.attempt;fill('children',Object.entries(s.children).map(([k,v])=>k+' : '+v));fill('history',s.history.map(x=>x.phase));document.getElementById('time').textContent='Derniere observation : '+new Date(s.updated*1000).toLocaleString()}catch{document.getElementById('phase').textContent='Indisponible';fill('children',[]);fill('history',[]);document.getElementById('time').textContent=''}}refresh();setInterval(refresh,2000)</script></html>'''


def receive(name: str, children: ChildProgress, seconds: int) -> bytes:
    """Stream only controller frames; never display provider text or secrets."""
    deadline = time.monotonic() + seconds + 30
    data = bytearray()
    export: bytes | None = None
    with subprocess.Popen(['docker', 'start', '-a', name], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=host_env()) as process:
        try:
            assert process.stdout is not None
            with selectors.DefaultSelector() as sel:
                sel.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not sel.select(remaining):
                        raise TimeoutError('native-producer-timeout')
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > MAX_LINE:
                        raise ValueError('native-frame-limit')
                    while (end := data.find(b'\n')) >= 0:
                        line = bytes(data[:end])
                        del data[:end + 1]
                        if export is not None:
                            raise ValueError('native-frame-after-export')
                        if line.startswith(b'R111_EVENT ') and len(line) <= 256:
                            children.event(json.loads(line[11:]))
                        elif line.startswith(b'R111_ERROR ') and len(line) <= 64:
                            reason = line[11:].decode('ascii')
                            if reason not in NATIVE_ERRORS:
                                raise ValueError('unknown-native-error')
                            raise NativeIncomplete(reason)
                        elif line.startswith(b'R111_EXPORT '):
                            export = base64.b64decode(line[12:], validate=True)
                            validate_archive(export)
                        else:
                            raise ValueError('unknown-native-frame')
            if data or process.wait(timeout=max(1, deadline - time.monotonic())) or export is None:
                raise ValueError('native-producer-incomplete')
            if any(children.children[n] != 'WAIT_RETURNED' for n in ('plan', 'code-review')):
                raise ValueError('native-delegation-incomplete')
            return export
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def producer(raw: bytes, task: str, diagnostics: str, out: Path, allowed: tuple[str, ...],
             docker: Docker, network: str, provider: str, port: int, model: str, seccomp: Path,
             children: ChildProgress, seconds: int, *, generation: dict | None = None) -> Path:
    image = candidate_image()
    docker.image(image)
    cid, address = endpoint(docker, network, provider)
    name = 'pl2-r111-' + secrets.token_hex(12)
    created = False
    with tempfile.TemporaryDirectory(prefix='native-input-', dir=out) as tmp:
        context = Path(tmp)
        context.chmod(0o755)
        if ',' in str(context):
            raise ValueError('mount-path')
        (context / 'baseline.tar').write_bytes(raw)
        (context / 'spec.json').write_text(json.dumps({'sha256': hashlib.sha256(raw).hexdigest(),
            'task': task, 'diagnostics': bounded_diagnostics(diagnostics), 'allowed': allowed, 'model': model,
            'address': address, 'port': port, 'seconds': seconds,
            'generation': generation_settings(**(generation or {}))}))
        for file in ('local_runner.py', 'local_plugin.mjs', 'ollama_compat.py'):
            shutil.copyfile(ROOT / 'scripts/ecc_v2_port' / file, context / file)
        package = context / 'opencode_pipeline'
        package.mkdir()
        (package / '__init__.py').touch()
        for file in ('v2_output_guard.py', 'v2_worktree_guard.py', 'v2_confinement.py'):
            shutil.copyfile(ROOT / 'opencode_pipeline' / file, package / file)
        for entry in context.rglob('*'):
            entry.chmod(0o755 if entry.is_dir() else 0o444)
        try:
            docker.command('create', '--name', name, '--pull', 'never', '--network', network,
                '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
                '--security-opt', 'seccomp=' + str(seccomp), '--user', '1000:1000', '--init',
                '--ipc', 'none', '--pids-limit', '128', '--memory', '2g', '--memory-swap', '2g', '--cpus', '2',
                '--log-driver', 'none', '--tmpfs', '/tmp:rw,exec,nosuid,nodev,mode=1777,size=536870912',
                '--tmpfs', '/home/node:rw,exec,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=536870912',
                '--mount', f'type=bind,source={context},target=/r111-input,readonly',
                '--entrypoint', 'python3', image, '-I', '/r111-input/local_runner.py')
            created = True
            row = docker.inspect('inspect', name)
            host = row['HostConfig']
            mounts = [m for m in row['Mounts'] if m['Type'] != 'tmpfs']
            opts = host.get('SecurityOpt') or []
            profiles = [o[8:] for o in opts if o.startswith('seccomp=')]
            if (row['Image'] != image or row['Config']['User'] != '1000:1000' or host['NetworkMode'] != network
                    or host['ReadonlyRootfs'] is not True or host['Privileged'] is not False or host['CapDrop'] != ['ALL']
                    or host.get('CapAdd') or host.get('Devices') or host.get('DeviceRequests') or host.get('PortBindings')
                    or host.get('VolumesFrom') or host.get('PublishAllPorts') or host.get('PidMode') not in ('', 'private')
                    or len(mounts) != 1 or mounts[0]['Type'] != 'bind' or mounts[0]['RW'] is not False
                    or mounts[0]['Destination'] != '/r111-input' or mounts[0]['Source'] != str(context)
                    or len(opts) != 2 or len(profiles) != 1 or not any(o in ('no-new-privileges', 'no-new-privileges:true') for o in opts)
                    or seccomp_digest(json.loads(profiles[0])) != seccomp_digest(json.loads(seccomp.read_text()))):
                raise ValueError('native-candidate-attestation')
            result = receive(name, children, seconds)
            if docker.stopped(name) != 0:
                raise ValueError('native-container-exit')
        finally:
            if created:
                docker.remove(name)
    if endpoint(docker, network, provider) != (cid, address):
        raise ValueError('local-provider-changed')
    target = out / ('native-' + children.phase.lower() + '.tar')
    durable(target, result)
    return target


def generation(a: argparse.Namespace) -> dict:
    return generation_settings(getattr(a, 'provider_mode', 'ollama'),
                               getattr(a, 'output_tokens', 512), getattr(a, 'frequency_penalty', 0.8))


def preflight(a: argparse.Namespace) -> tuple[str, Path, Path, Path, Path, Path, tuple[str, ...], Docker, Path]:
    """Read-only admission checks shared by the operator and the actual run."""
    if (not MODEL.fullmatch(a.model) or not 1 <= a.provider_port <= 65535
            or type(a.seconds) is not int or not 1 <= a.seconds <= MAX_NATIVE_SECONDS
            or not 1 <= a.test_timeout <= setting("v2_test_sandbox.max_test_timeout", 300)):
        raise ValueError('local-provider-limits')
    generation(a)
    if a.task_file.stat().st_size > 32000:
        raise ValueError('task-size')
    task = a.task_file.read_text()
    if not task.strip() or len(task.encode()) > 32000:
        raise ValueError('task-size')
    source, out, lock, seccomp, scanner = (getattr(a, k).resolve() for k in ('source', 'out', 'lock', 'seccomp', 'scanner'))
    monitor = a.monitor_directory.absolute()
    if out.exists() or out == source or source in out.parents:
        raise ValueError('fresh-output-outside-source-required')
    if (monitor != monitor.resolve() or monitor.exists() or not monitor.parent.is_dir()
            or not out.parent.is_dir() or source in monitor.parents or monitor == source
            or out in monitor.parents or monitor == out or monitor in out.parents):
        raise ValueError('fresh-separate-monitor-required')
    allowed = tuple(a.allow)
    scope(inventory(source, a.commit), allowed)
    admission = load_lock(lock, seccomp, scanner, a.scanner_sha256)
    docker = Docker()
    for row in admission['images'].values():
        docker.image(row['image_id'])
    docker.image(candidate_image())
    endpoint(docker, a.network, a.provider)
    scan_output(task.encode(), scanner, a.scanner_sha256)
    return task, source, out, lock, seccomp, scanner, allowed, docker, monitor


def run_local(a: argparse.Namespace) -> dict[str, Any]:
    if not a.authorize_local_provider:
        raise ValueError('local-provider-authorization-required')
    task, source, out, lock, seccomp, scanner, allowed, docker, monitor = preflight(a)
    progress = Progress(monitor, native_hooks_requested=True)
    children = ChildProgress(monitor)
    report: dict[str, Any] = {'status': 'FAIL', 'scope': 'NATIVE_ECC_LOCAL_CANDIDATE', 'production_ready': False,
                              'qualified': False, 'published': False}
    admitted = False
    try:
        progress('ADMISSION')
        prepare(source, a.commit, out, scanner, a.scanner_sha256)
        admitted = True
        progress('DEVELOPMENT')
        def generate(raw: bytes, diagnostics: str) -> Path:
            return producer(raw, task, diagnostics, out, allowed, docker, a.network, a.provider, a.provider_port,
                            a.model, seccomp, children, a.seconds, generation=generation(a))
        candidate = generate((out / 'baseline.tar').read_bytes(), '')
        def fix(path: Path, diagnostics: str) -> Path:
            progress('CORRECTION')
            children.reset('CORRECTION')
            return generate(path.read_bytes(), diagnostics)
        report.update(qualify(out, candidate, allowed, lock, seccomp, scanner, a.scanner_sha256,
                              timeout=a.test_timeout, fix=fix, progress=progress))
        if report['status'] == 'PASS':
            progress('BUNDLE')
            report['review_bundle'] = review_bundle(out, report).name
            progress('LOCAL_PASS')
        else:
            progress('FAIL')
    except Exception as exc:
        report.update(status='FAIL', error_type=type(exc).__name__)
        if isinstance(exc, NativeIncomplete) and str(exc) in NATIVE_ERRORS:
            report['native_reason'] = str(exc)
        progress('FAIL')
    finally:
        if admitted:
            durable(out / 'ecc-local.json', json.dumps(report, sort_keys=True).encode())
    return report


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='action', required=True)
    run = sub.add_parser('run')
    for name in ('source', 'out', 'task-file', 'lock', 'seccomp', 'scanner', 'monitor-directory'):
        run.add_argument('--' + name, type=Path, required=True)
    for name in ('commit', 'scanner-sha256', 'network', 'provider', 'model'):
        run.add_argument('--' + name, required=True)
    run.add_argument('--allow', action='append', required=True)
    run.add_argument('--provider-port', type=int, required=True)
    run.add_argument('--seconds', type=int, required=True)
    run.add_argument('--test-timeout', type=int, default=120)
    run.add_argument('--provider-mode', choices=('ollama', 'openai-compatible'), default='ollama')
    run.add_argument('--output-tokens', type=int, default=512)
    run.add_argument('--frequency-penalty', type=float, default=0.8)
    run.add_argument('--authorize-local-provider', action='store_true')
    monitor = sub.add_parser('monitor')
    monitor.add_argument('--directory', type=Path, required=True)
    monitor.add_argument('--port', type=int, default=8787)
    a = p.parse_args()
    if a.action == 'monitor':
        if not 1024 <= a.port <= 65535:
            p.error('invalid port')
        from scripts.v2_operator import serve
        serve(a.directory.absolute(), a.port, reader=snapshot, page=PAGE)
        return 0
    try:
        report = run_local(a)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        report = {'status': 'FAIL', 'error_type': type(exc).__name__, 'production_ready': False}
    print(json.dumps(report, sort_keys=True))
    return int(report['status'] != 'PASS')


if __name__ == '__main__':
    raise SystemExit(main())
