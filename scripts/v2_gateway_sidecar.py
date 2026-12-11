"""Start a dedicated operator-configured, digest-pinned gateway on a CI runner.

The protected GitHub environment supplies the provider credential. A fresh
FreeLLMAPI pilot can provision its own ephemeral local access key.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import io
import json
import os
import re
import secrets
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from opencode_pipeline.v2_docker import Docker, host_env
from opencode_pipeline.v2_external_gateway import PORTS, Route, catalog
from opencode_pipeline.v2_recovery import durable
from scripts.v2_external_live import run
from scripts.v2_freellmapi_bootstrap import Admin, configure, prepare

IMAGES = {'freellmapi': 'ghcr.io/tashfeenahmed/freellmapi',
          'omniroute': 'cheaperinference/omniroute'}
DATA_DIR = {'freellmapi': '/app/server/data', 'omniroute': '/app/data'}
MAX_STATE = 16 * 1024 * 1024


def validate_image(gateway: str, image: str) -> str:
    if not re.fullmatch(re.escape(IMAGES[gateway]) + r'@sha256:[a-f0-9]{64}', image):
        raise ValueError('sidecar-image-pin-required')
    return image


def config_file(raw: str, target: Path) -> None:
    if not raw or len(raw.encode()) > 48000 or '\x00' in raw:
        raise ValueError('sidecar-config-size')
    names: set[str] = set()
    for line in raw.splitlines():
        name, sep, _ = line.partition('=')
        if (not sep or not re.fullmatch(r'[A-Z][A-Z0-9_]*', name) or name in names
                or name in {'PORT', 'HOST', 'HOSTNAME', 'FREELLMAPI_HOST_BIND', 'DOCKER_HOST', 'DOCKER_CONTEXT', 'PATH'}
                or any(term in name for term in ('WATCHTOWER', 'SELF_UPDATE', 'GITLAB', 'GITHUB', 'CHECKPOINT'))):
            raise ValueError('sidecar-config-key')
        names.add(name)
    target.write_text(raw.rstrip('\n') + '\n')
    target.chmod(0o600)


def restore_state(encoded: str, target: Path) -> None:
    """Bounded regular config/database files only, never tar extraction helpers."""
    if not encoded:
        return
    if len(encoded) > 48000:
        raise ValueError('sidecar-state-secret-size')
    raw = base64.b64decode(encoded, validate=True)
    seen: set[str] = set()
    total = 0
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r|gz') as archive:
        for member in archive:
            name = member.name
            if (not member.isfile() or len(seen) >= 32 or name in seen
                    or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,100}\.(?:db|sqlite|sqlite3|json)', name)
                    or '..' in name or member.size < 1):
                raise ValueError('sidecar-state-entry')
            total += member.size
            if total > MAX_STATE:
                raise ValueError('sidecar-state-size')
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError('sidecar-state-entry')
            with stream, (target / name).open('xb') as f:
                content = stream.read(member.size + 1)
                if len(content) != member.size:
                    raise ValueError('sidecar-state-truncated')
                f.write(content)
            seen.add(name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('gateway', choices=sorted(IMAGES))
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--confirm-isolated-free-account', action='store_true')
    args = parser.parse_args()
    if not args.confirm_isolated_free_account or os.getenv('GITHUB_ACTIONS') != 'true':
        parser.error('protected GitHub LIVE qualification only')
    # No credential passed to an external process through argv or ambient env.
    key = os.environ.pop('V2_GATEWAY_API_KEY', '')
    config = os.environ.pop('V2_GATEWAY_ENV_FILE', '')
    state = os.environ.pop('V2_GATEWAY_STATE_B64', '')
    os.umask(0o077)
    name = 'v2-external-upstream-' + secrets.token_hex(8)
    stage = 'configuration'
    if args.out.resolve() != args.out or args.out.exists():
        parser.error('fresh absolute output directory required')
    try:
        bootstrap = args.gateway == 'freellmapi' and not key
        if not config or (args.gateway == 'omniroute' and (not key or not state)) or (bootstrap and state):
            raise ValueError('sidecar-configuration-required')
        image = validate_image(args.gateway, os.environ['V2_GATEWAY_IMAGE'])
        route = Route(args.gateway, os.environ['V2_GATEWAY_PROVIDER'], os.environ['V2_GATEWAY_MODEL'],
                      os.environ['V2_GATEWAY_REQUEST_MODEL'], PORTS[args.gateway])
        password = ''
        if bootstrap:
            stage = 'bootstrap-config'
            config, password = prepare(config, route, image)
        stage = 'pinned-image'
        docker = Docker()
        docker.command('pull', '--platform=linux/amd64', image, timeout=900, limit=4*1024**2)
        info = docker.inspect('image', 'inspect', image)
        expected = image.split('@', 1)[1]
        if not any(ref.endswith('@' + expected) for ref in info.get('RepoDigests', [])):
            raise ValueError('sidecar-image-identity')
        # Resolve the actual image user without secrets or network. Do not add
        # capabilities to make an incompatible image start.
        ids = []
        for flag in ('-u', '-g'):
            value = docker.command('run', '--rm', '--pull', 'never', '--network', 'none', '--read-only',
                                   '--cap-drop', 'ALL', '--entrypoint', 'id', image, flag, timeout=20).decode().strip()
            if not re.fullmatch(r'[0-9]{1,8}', value):
                raise ValueError('sidecar-image-user')
            ids.append(value)
        with tempfile.TemporaryDirectory(prefix='v2-gateway-state-') as temp:
            root = Path(temp)
            cfg, data = root / 'service.env', root / 'data'
            data.mkdir(mode=0o700)
            config_file(config, cfg)
            restore_state(state, data)
            # GitHub-hosted runner is ephemeral. Keep the state private and
            # assign it to the reviewed image's default UID/GID only.
            subprocess.run(['sudo', 'chown', '-hR', '--', ':'.join(ids), str(data)], env=host_env(),
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
            try:
                stage = 'startup'
                docker.command('run', '-d', '--name', name, '--pull', 'never', '--cap-drop', 'ALL',
                               '--security-opt', 'no-new-privileges:true', '--log-driver', 'none',
                               '--pids-limit', '256', '--memory', '3g', '--memory-swap', '3g',
                               '--publish', f'127.0.0.1:{route.port}:{route.port}', '--env-file', str(cfg),
                               '--env', f'PORT={route.port}', '--mount', f'type=bind,src={data},dst={DATA_DIR[args.gateway]}',
                               image, timeout=90)
                container = docker.inspect('inspect', name)
                ports = container['HostConfig'].get('PortBindings') or {}
                if (container['Image'] != info['Id'] or container['HostConfig'].get('Privileged')
                        or ports != {f'{route.port}/tcp': [{'HostIp': '127.0.0.1', 'HostPort': str(route.port)}]}):
                    raise ValueError('sidecar-port-or-identity')
                if bootstrap:
                    stage = 'bootstrap-admin'
                    admin = Admin(route.port)
                    admin.login(password)
                    stage = 'bootstrap-route'
                    key = configure(admin)
                    del admin, password
                # Readiness probes query the model catalog only, not inference.
                stage = 'catalog'
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    try:
                        if catalog(route, key)['status'] == 'LISTED':
                            break
                    except (OSError, ValueError):
                        pass
                    time.sleep(2)
                else:
                    raise ValueError('sidecar-not-ready-or-model-unlisted')
                stage = 'native-session'
                result = run(route, key, args.out, confirmed=True)
                print(json.dumps(result, sort_keys=True))
                return 0 if result['status'] == 'SYNTHETIC_NATIVE_PASS' else 2
            finally:
                if docker.result('inspect', name, timeout=10)[0] == 0:
                    docker.remove(name)
                subprocess.run(['sudo', 'chown', '-hR', '--', f'{os.getuid()}:{os.getgid()}', str(data)], env=host_env(),
                               check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, binascii.Error, tarfile.TarError):
        if not args.out.exists():
            args.out.mkdir(mode=0o700)
            durable(args.out / 'summary.json', json.dumps({
                'schema': 'v2-external-native-pilot/1', 'gateway': args.gateway, 'status': 'BLOCKED',
                'failed_stage': stage, 'synthetic': True, 'pilot_only': True, 'production_ready': False,
                'free_proven': False, 'live_admission': False, 'published': False,
            }, sort_keys=True).encode())
        print('external-sidecar-refused', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
