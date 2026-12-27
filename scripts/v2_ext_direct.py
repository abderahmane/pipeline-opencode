"""V2 candidate: explicit native Big Pickle route and offline image check.

Reuses the existing confined native provider flow and its HTTPS egress policy.
No external LLM gateway, automatic provider call, or publication. Only a
public, explicitly authorized local code fixture is supported here.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from opencode_pipeline import v2_native_provider
from opencode_pipeline.operational_limits import setting
from opencode_pipeline.v2_acceptance_resume import read_private
from opencode_pipeline.v2_contract import parse_json
from opencode_pipeline.v2_docker import Docker
from opencode_pipeline.v2_image_lock import load_runtime_manifest
from opencode_pipeline.v2_real_flow import private_key, run
from opencode_pipeline.v2_test_sandbox import valid_test_timeout
from scripts import v2_ext_routing
from scripts.v2_ecc_mac_probe import BINARY_SHA

MODEL = 'opencode/big-pickle'
VERSION = '2.3.0'
BASE_URL = v2_native_provider.ROUTES['opencode'][0]
IMAGE = re.compile(r'sha256:[a-f0-9]{64}')
COMMIT = re.compile(r'[a-f0-9]{40}')
SHA = re.compile(r'[a-f0-9]{64}')


def profile() -> dict[str, Any]:
    return {'schema': 'v3-native-direct-profile/1', 'model': MODEL, 'provider': 'opencode',
            'base_url': BASE_URL, 'version': VERSION, 'binary_sha256': BINARY_SHA,
            'auth': 'private-api-key-file', 'external_gateway': False,
            'local_egress_proxy_required': True, 'production_ready': False,
            'free_proven': False, 'automatic_live': False, 'published': False}


def image_probe_args(image: str) -> list[str]:
    if not IMAGE.fullmatch(image):
        raise ValueError('v2-exact-image-required')
    script = (f"set -eu; printf '%s  %s\\n' {BINARY_SHA} /usr/local/bin/opencode | sha256sum -c - >/dev/null; "
              f'test "$(timeout 20 /usr/local/bin/opencode --version)" = "opencode v{VERSION}"; '
              "printf 'V2_VERSION_PIN_OK\\n'")
    return ['run', '--rm', '--pull', 'never', '--network', 'none', '--read-only',
            '--user', '1000:1000', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--pids-limit', '64', '--memory', '256m', '--cpus', '1', '--workdir', '/tmp',
            '--tmpfs', '/tmp:rw,nosuid,nodev,mode=1777,size=64m',
            '--tmpfs', '/home/agent:rw,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=64m',
            '--env', 'HOME=/home/agent',
            '--entrypoint', '/bin/sh', image, '-c', script]


def check_image(docker: Docker, image: str) -> dict[str, Any]:
    args = image_probe_args(image)
    docker.image(image)
    if docker.command(*args, timeout=40, limit=4096) != b'V2_VERSION_PIN_OK\n':
        raise ValueError('v2-version-evidence')
    return {'schema': 'v3-image-pin/1', 'status': 'PIN_VERIFIED', 'image': image,
            'version': VERSION, 'binary_sha256': BINARY_SHA, 'production_ready': False}


def runtime(a: argparse.Namespace) -> tuple[str, str]:
    row = load_runtime_manifest(a.lock.resolve(), a.seccomp.resolve(), a.scanner.resolve(), a.scanner_sha256)
    agent = row['images']['agent']['image_id']
    proxy = a.proxy_image
    docker = Docker()
    docker.image(proxy)
    check_image(docker, agent)
    return agent, proxy


def validate(a: argparse.Namespace) -> None:
    if (a.authorize_public_code is not True or not COMMIT.fullmatch(a.commit)
            or not SHA.fullmatch(a.scanner_sha256) or not IMAGE.fullmatch(a.proxy_image)
            or not valid_test_timeout(a.timeout) or not a.allow
            or type(a.max_calls) is not int or not 1 <= a.max_calls <= setting("v2_ext_direct.max_calls", 12)
            or type(a.seconds) is not int or not 1 <= a.seconds <= setting("v2_ext_direct.max_seconds", 600)):
        raise ValueError('v2-explicit-public-authorization-or-limits')
    source, key, out = a.source.resolve(), a.key_file.absolute(), a.out.resolve()
    if (not source.is_dir() or key != key.resolve() or key.is_relative_to(source)
            or key.is_relative_to(out) or out.is_relative_to(source) or source.is_relative_to(out)
            or a.out.exists() or a.out.is_symlink()):
        raise ValueError('v2-source-output-key-separation')
    # Reuse the native controller's ownership and mode checks. Never print the key.
    if not key.is_file() or key.stat().st_size > 8192:
        raise ValueError('v2-key-size-or-type')
    private_key(key)


def read_task(a: argparse.Namespace) -> str:
    task_file: Path = a.task_file
    if not task_file.is_file() or task_file.stat().st_size > setting("v2_ext_direct.max_task_bytes", 32000):
        raise ValueError('v2-task-limit')
    with task_file.open('rb') as stream:
        task = stream.read(setting("v2_ext_direct.max_task_bytes", 32000) + 1).decode('utf-8')
    if not task.strip() or len(task.encode()) > setting("v2_ext_direct.max_task_bytes", 32000):
        raise ValueError('v2-task-limit')
    return task


def routing_scope(a: argparse.Namespace, task: str) -> str:
    return v2_ext_routing.fingerprint({'purpose': 'public-edit', 'source': str(a.source.resolve()),
        'commit': a.commit, 'task': task, 'allow': list(a.allow), 'max_calls': a.max_calls,
        'seconds': a.seconds, 'timeout': a.timeout, 'proxy_image': a.proxy_image,
        'scanner_sha256': a.scanner_sha256, 'egress_network': a.egress_network})


def run_candidate(a: argparse.Namespace, *, flow: Callable[..., dict[str, Any]] = run,
                  inspect_runtime: Callable[[argparse.Namespace], tuple[str, str]] = runtime,
                  admit: Callable[[str], dict[str, Any]] | None = None) -> dict[str, Any]:
    if flow is run:
        from scripts import v2_ext_operational_runner
        v2_ext_operational_runner.require_inference_config(
            getattr(a, 'strict_central_config', None), 'public-edit')
    validate(a)
    task = read_task(a)
    receipt = admit(task) if admit is not None else None
    agent, proxy = inspect_runtime(a)
    if not IMAGE.fullmatch(agent) or proxy != a.proxy_image:
        raise ValueError('v2-runtime-image-identity')
    # Private, ephemeral host-only config. The actual model guard is installed
    # by V2's native controller, not by user-provided project configuration.
    with tempfile.TemporaryDirectory(prefix='v2-native-route-') as tmp:
        cfg = Path(tmp) / 'provider.json'
        fd = os.open(cfg, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump({'provider': 'opencode', 'base_url': BASE_URL, 'proxy_image': proxy}, stream)
        result = flow(a.source.resolve(), a.commit, a.out.resolve(), task, tuple(a.allow),
                      a.lock.resolve(), a.seccomp.resolve(), a.scanner.resolve(), a.scanner_sha256,
                      key_file=a.key_file.absolute(), model=MODEL, egress=a.egress_network,
                      authorized=True, max_calls=a.max_calls, seconds=a.seconds, test_timeout=a.timeout,
                      provider_config=cfg, runtime_unqualified=True, max_corrections=0,
                      phase_options={'ecc_enabled': False})
    if result.get('published') is not False or result.get('production_ready') is not False:
        raise ValueError('v2-unexpected-admission')
    if result.get('status') == 'PASS' and result.get('provider_transport') != 'native-opencode':
        raise ValueError('v2-unexpected-provider-transport')
    report = {**profile(), 'agent_image': agent, 'proxy_image': proxy,
              'status': 'LOCAL_CANDIDATE_PASS' if result.get('status') == 'PASS' else 'BLOCKED'}
    if receipt is not None:
        report['routing'] = receipt
    return report


def run_routed_candidate(a: argparse.Namespace, ledger: v2_ext_routing.RoutingLedger,
                         row: dict[str, Any], approval: str, *, now: int,
                         flow: Callable[..., dict[str, Any]] = run,
                         inspect_runtime: Callable[[argparse.Namespace], tuple[str, str]] = runtime) -> dict[str, Any]:
    def admit(task: str) -> dict[str, Any]:
        return v2_ext_routing.reserve_dispatch(ledger, row, approval, purpose='public-edit',
            scope_sha256=routing_scope(a, task), calls=a.max_calls, now=now)
    return run_candidate(a, flow=flow, inspect_runtime=inspect_runtime, admit=admit)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('profile')
    check = commands.add_parser('check-image')
    check.add_argument('--image', required=True)
    for action in ('run-public-candidate', 'public-scope', 'run-routed-public-candidate'):
        candidate = commands.add_parser(action)
        for name in ('source', 'out', 'key-file', 'task-file', 'lock', 'seccomp', 'scanner'):
            candidate.add_argument('--' + name, type=Path, required=True)
        for name in ('scanner-sha256', 'commit', 'egress-network', 'proxy-image'):
            candidate.add_argument('--' + name, required=True)
        candidate.add_argument('--allow', action='append', required=True)
        candidate.add_argument('--max-calls', type=int, default=6)
        candidate.add_argument('--seconds', type=int, default=180)
        candidate.add_argument('--timeout', type=int, default=120)
        candidate.add_argument('--authorize-public-code', action='store_true')
        candidate.add_argument('--strict-central-config', type=Path)
        if action == 'run-routed-public-candidate':
            candidate.add_argument('--routing-input', type=Path, required=True)
            candidate.add_argument('--routing-ledger', type=Path, required=True)
            candidate.add_argument('--routing-approve', required=True)
    a = parser.parse_args(argv)
    try:
        if a.action in ('run-public-candidate', 'run-routed-public-candidate'):
            from scripts import v2_ext_operational_runner
            v2_ext_operational_runner.require_inference_config(a.strict_central_config, 'public-edit')
        if a.action == 'profile':
            report = profile()
        elif a.action == 'check-image':
            report = check_image(Docker(), a.image)
        elif a.action == 'public-scope':
            validate(a)
            report = {'scope_sha256': routing_scope(a, read_task(a)), 'production_ready': False}
        elif a.action == 'run-routed-public-candidate':
            row = parse_json(read_private(a.routing_input, v2_ext_routing.MAX_INPUT))
            report = run_routed_candidate(a, v2_ext_routing.RoutingLedger(a.routing_ledger),
                                          row, a.routing_approve, now=int(time.time()))
        else:
            report = run_candidate(a)
    except Exception:
        # No raw exception, task contents, credentials or provider output.
        print(json.dumps({'status': 'BLOCKED', 'production_ready': False, 'free_proven': False}))
        return 1
    print(json.dumps(report, sort_keys=True))
    return int(report.get('status') == 'BLOCKED')


if __name__ == '__main__':
    raise SystemExit(main())
