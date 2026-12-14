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
from dataclasses import replace
from pathlib import Path

from opencode_pipeline.v2_docker import Docker, host_env
from opencode_pipeline.v2_external_gateway import (
    PORTS,
    ProbeQuota,
    Route,
    catalog,
    request,
)
from opencode_pipeline.v2_external_live import GroqPacer
from opencode_pipeline.v2_live_cycle import STAGES, stage_spec
from opencode_pipeline.v2_provider_preflight import run_probes
from opencode_pipeline.v2_recovery import durable
from opencode_pipeline.v2_role_routes import select_role_route
from scripts import v2_github_live as hosted_live
from scripts import v2_qualified_runtime as qualified
from scripts.v2_external_live import observe_transport, run
from scripts.v2_freellmapi_bootstrap import Admin, configure, prepare

IMAGES = {'freellmapi': 'ghcr.io/tashfeenahmed/freellmapi',
          'omniroute': 'cheaperinference/omniroute'}
DATA_DIR = {'freellmapi': '/app/server/data', 'omniroute': '/app/data'}
MAX_STATE = 16 * 1024 * 1024
# Only fixed, reviewed error identifiers can enter public diagnostics.
BOOTSTRAP_REASONS = frozenset({
    'bootstrap-not-ready', 'bootstrap-admin-http', 'bootstrap-admin-size',
    'bootstrap-admin-transport', 'bootstrap-admin-token', 'bootstrap-admin-path',
    'bootstrap-duplicate-json-key', 'bootstrap-key-list', 'bootstrap-key-schema',
    'bootstrap-unexpected-provider', 'bootstrap-route-readback',
    'bootstrap-guardrails-readback', 'bootstrap-unify-readback', 'bootstrap-model-readback',
    'bootstrap-unified-key',
    'sidecar-image-user', 'sidecar-port-or-identity', 'sidecar-bootstrap-user',
    'sidecar-not-ready-or-model-unlisted', 'sidecar-image-identity',
    'role-route-role', 'role-route-bootstrap-required', 'role-route-size',
    'role-route-schema', 'role-route-unreviewed', 'bootstrap-unreviewed-route-or-image',
}) | qualified.ERRORS


def failure_reason(exc: Exception) -> str:
    if type(exc) is ValueError and len(exc.args) == 1:
        reason = exc.args[0]
        if isinstance(reason, str) and reason in BOOTSTRAP_REASONS:
            return reason
    if isinstance(exc, json.JSONDecodeError):
        return 'invalid-json'
    if isinstance(exc, subprocess.TimeoutExpired):
        return 'subprocess-timeout'
    if isinstance(exc, subprocess.SubprocessError):
        return 'subprocess-failed'
    if isinstance(exc, OSError):
        return 'os-error'
    if isinstance(exc, ValueError):
        return 'validation-failed'
    if isinstance(exc, KeyError):
        return 'missing-field'
    return 'runtime-error'


def container_state(docker: Docker, name: str) -> dict[str, bool | int]:
    # Inspect may contain credentials in Config.Env; never serialize it.
    try:
        state = docker.inspect('inspect', name).get('State', {})
        result: dict[str, bool | int] = {}
        for field in ('Running', 'OOMKilled'):
            value = state.get(field)
            if isinstance(value, bool):
                result[field] = value
        code = state.get('ExitCode')
        if type(code) is int and 0 <= code <= 255:
            result['ExitCode'] = code
        return result
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
        return {}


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
    parser.add_argument('--pilot-role', choices=('developer', 'auditor', 'orchestrator'), default='developer')
    parser.add_argument('--trusted-local-host', action='store_true')
    parser.add_argument('--github-reserved', action='store_true')
    parser.add_argument('--campaign-id')
    parser.add_argument('--cycle-id')
    parser.add_argument('--cycle-stage', choices=STAGES)
    parser.add_argument('--native-ecc', action='store_true')
    parser.add_argument('--provider-preflight', action='store_true')
    parser.add_argument('--qualification-dir', type=Path)
    parser.add_argument('--qualification-sha256')
    args = parser.parse_args()
    hosted = os.getenv('GITHUB_ACTIONS') == 'true'
    handoff = (args.campaign_id is not None and re.fullmatch('[a-f0-9]{24}', args.campaign_id)
               and args.pilot_role in ('developer', 'auditor') and args.cycle_id is None and args.cycle_stage is None)
    cycle = (args.cycle_id is not None and re.fullmatch('[a-f0-9]{24}', args.cycle_id)
             and args.campaign_id is None and args.cycle_stage is not None
             and stage_spec(args.cycle_stage).role == args.pilot_role)
    if args.provider_preflight and (not cycle or not args.native_ecc or args.cycle_stage not in ('author', 'audit')):
        parser.error('provider preflight requires authorized native cycle role')
    qualification = None
    if cycle:
        if args.qualification_dir is None or args.qualification_sha256 is None:
            parser.error('current qualification required for staged LIVE cycle')
        qualification = qualified.Qualification(args.qualification_dir, args.qualification_sha256)
    elif args.qualification_dir is not None or args.qualification_sha256 is not None:
        parser.error('qualification arguments require staged LIVE cycle')
    if args.github_reserved:
        if (not hosted or args.trusted_local_host or sys.platform != 'linux' or args.gateway != 'freellmapi'
                or not cycle or not args.native_ecc or not args.confirm_isolated_free_account):
            parser.error('reserved GitHub native cycle only')
        try:
            hosted_live.require()
        except (OSError, ValueError):
            parser.error('verified GitHub reservation required')
    else:
        if args.native_ecc and not (cycle and args.trusted_local_host):
            parser.error('native ECC requires trusted local cycle')
        if (not args.confirm_isolated_free_account
                or (args.trusted_local_host and (hosted or sys.platform != 'linux' or args.gateway != 'freellmapi'
                    or not (handoff or cycle)))
                or (not args.trusted_local_host and (not hosted or any(value is not None for value in
                    (args.campaign_id, args.cycle_id, args.cycle_stage))))):
            parser.error('protected GitHub or explicitly authorized trusted Linux pilot only')
    # No credential passed to an external process through argv or ambient env.
    key = os.environ.pop('V2_GATEWAY_API_KEY', '')
    config = os.environ.pop('V2_GATEWAY_ENV_FILE', '')
    state = os.environ.pop('V2_GATEWAY_STATE_B64', '')
    role_routes = os.environ.pop('V2_FREELLMAPI_ROLE_ROUTES', '')
    os.umask(0o077)
    name = 'v2-external-upstream-' + secrets.token_hex(8)
    stage = 'configuration'
    observed: dict[str, bool | int] = {}
    if args.out.resolve() != args.out or args.out.exists():
        parser.error('fresh absolute output directory required')
    try:
        bootstrap = args.gateway == 'freellmapi' and not key
        if (args.trusted_local_host or args.github_reserved) and not bootstrap:
            raise ValueError('handoff-bootstrap-required')
        if args.pilot_role != 'developer' and not bootstrap:
            raise ValueError('sidecar-role-requires-freellmapi-bootstrap')
        if not config or (args.gateway == 'omniroute' and (not key or not state)) or (bootstrap and state):
            raise ValueError('sidecar-configuration-required')
        image = validate_image(args.gateway, os.environ['V2_GATEWAY_IMAGE'])
        route = Route(args.gateway, os.environ['V2_GATEWAY_PROVIDER'], os.environ['V2_GATEWAY_MODEL'],
                      os.environ['V2_GATEWAY_REQUEST_MODEL'], PORTS[args.gateway])
        stage = 'role-route'
        route = select_role_route(role_routes, args.pilot_role, route, bootstrap=bootstrap)
        if args.cycle_stage is not None and route.model != stage_spec(args.cycle_stage).model:
            raise ValueError('live-cycle-route')
        password = ''
        if bootstrap:
            stage = 'bootstrap-config'
            config, password = prepare(config, route, image)
        stage = 'pinned-image'
        docker = Docker()
        if qualification is not None:
            stage = 'qualified-evidence'
            qualified.load(qualification, docker)
            stage = 'pinned-image'
        docker.command('pull', '--platform=linux/amd64', image, timeout=900, limit=4*1024**2)
        info = docker.inspect('image', 'inspect', image)
        expected = image.split('@', 1)[1]
        if not any(ref.endswith('@' + expected) for ref in info.get('RepoDigests', [])):
            raise ValueError('sidecar-image-identity')
        # Reviewed FreeLLMAPI image declares USER root; its entrypoint then
        # chowns and setprivs to node. Neither can work under cap-drop ALL.
        # Start the documented unprivileged user directly, with matching volume
        # ownership. Scope this override to the pinned bootstrap image.
        user_args = ('--user', 'node') if bootstrap else ()
        ids = []
        for flag in ('-u', '-g'):
            value = docker.command('run', '--rm', '--pull', 'never', '--network', 'none', '--read-only',
                                   '--cap-drop', 'ALL', *user_args, '--entrypoint', 'id', image, flag, timeout=20).decode().strip()
            if not re.fullmatch(r'[0-9]{1,8}', value):
                raise ValueError('sidecar-image-user')
            ids.append(value)
        if bootstrap and ids != ['1000', '1000']:
            raise ValueError('sidecar-bootstrap-user')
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
                               '--security-opt', 'no-new-privileges:true', '--log-driver', 'none', *user_args,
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
                    if container.get('Config', {}).get('User') != 'node':
                        raise ValueError('sidecar-bootstrap-user')
                    stage = 'bootstrap-admin'
                    admin = Admin(route.port)
                    admin.login(password)
                    stage = 'bootstrap-route'
                    key = configure(admin, route.model)
                    route = replace(route, qualified_dispatch=True)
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
                if args.provider_preflight:
                    stage = 'provider-preflight'
                    quota_dir = Path.home() / '.opencode-v2-gateway-probes'
                    quota = hosted_live.campaign_quota(quota_dir) if args.github_reserved else ProbeQuota(quota_dir)
                    events: list[dict] = []
                    send = observe_transport(request, events)
                    if args.github_reserved:
                        send = hosted_live.guarded_transport(send)
                    result = run_probes(route, key, quota, role=args.pilot_role, confirmed=True, send=send,
                                        pacer=GroqPacer(quota.path))
                    result['upstream_http'] = events
                    args.out.mkdir(mode=0o700)
                    durable(args.out / 'summary.json', json.dumps(result, sort_keys=True).encode())
                    print(json.dumps(result, sort_keys=True))
                    return 0 if result['status'] == 'PASS_SYNTHETIC_WIRE' else 2
                stage = 'native-session'
                if args.cycle_id is not None:
                    result = run(route, key, args.out, confirmed=True, pilot_role=args.pilot_role,
                                 cycle_id=args.cycle_id, cycle_stage=args.cycle_stage, native_ecc=args.native_ecc,
                                 qualification=qualification)
                elif args.trusted_local_host:
                    result = run(route, key, args.out, confirmed=True, pilot_role=args.pilot_role,
                                 campaign_id=args.campaign_id)
                else:
                    result = run(route, key, args.out, confirmed=True, pilot_role=args.pilot_role)
                print(json.dumps(result, sort_keys=True))
                return 0 if result['status'] == 'SYNTHETIC_NATIVE_PASS' else 2
            except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
                if bootstrap:
                    observed = container_state(docker, name)
                raise
            finally:
                if docker.result('inspect', name, timeout=10)[0] == 0:
                    docker.remove(name)
                subprocess.run(['sudo', 'chown', '-hR', '--', f'{os.getuid()}:{os.getgid()}', str(data)], env=host_env(),
                               check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, binascii.Error, tarfile.TarError) as exc:
        if not args.out.exists():
            args.out.mkdir(mode=0o700)
            report = {
                'schema': 'v2-external-native-pilot/1', 'gateway': args.gateway, 'status': 'BLOCKED',
                'failed_stage': stage, 'synthetic': True, 'pilot_only': True, 'production_ready': False,
                'free_proven': False, 'live_admission': False, 'published': False,
                'failure_reason': failure_reason(exc), 'container_state': observed,
            }
            encoded = json.dumps(report, sort_keys=True)
            durable(args.out / 'summary.json', encoded.encode())
            print(encoded)
        print('external-sidecar-refused', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
