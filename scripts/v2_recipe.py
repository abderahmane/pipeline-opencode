#!/usr/bin/env python3
"""Host-only, offline Docker smoke recipe. Does not approve or deploy V2.

Use only on a dedicated trusted host with a reviewed image and lockfile.
No host volumes, secrets, network or Docker socket are given to the container.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / 'docker/npm-tools-v2/package-lock.json'
REMAINING = ('native-runtime-events-and-child-quiescence', 'tool-canaries-and-network-isolation',
             'real-gateway-omniroute-provider-accounting', 'v1-v2-matched-benchmarks',
             'runner-publish-gate-and-recovery', 'human-production-approval')


def command(*args: str) -> str:
    if args and args[0] == "git":
        # Lazy import also supports the historical direct-script CLI.
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from scripts.safe_git import read_git

        return read_git(ROOT, *args[1:]).strip()
    return subprocess.check_output(args, cwd=ROOT, text=True, timeout=30).strip()


def image_info(tag: str) -> dict:
    if not tag or tag.startswith('-') or any(c.isspace() for c in tag):
        raise ValueError('invalid image reference')
    info, = json.loads(command('docker', 'image', 'inspect', tag))
    if not isinstance(info, dict):
        raise ValueError('invalid image metadata')
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', info['Id']):
        raise ValueError('invalid image identity')
    return info


def smoke_args(image: str, name: str) -> tuple[str, ...]:
    return ('docker', 'run', '--rm', '--pull=never', '--name', name,
            '--network=none', '--read-only', '--cap-drop=ALL',
            '--security-opt=no-new-privileges', '--pids-limit=256', '--memory=3g',
            '--cpus=2', '--user=1000:1000',
            '--tmpfs', '/tmp:rw,exec,nosuid,nodev,size=1g',
            '--tmpfs', '/home/node:rw,exec,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=512m',
            image)


def recipe(image: str, base: str) -> dict:
    revision = command('git', 'rev-parse', 'HEAD')
    if command('git', 'status', '--porcelain', '--untracked-files=all'):
        raise ValueError('commit reviewed source and npm lockfile before recipe')
    command(sys.executable, str(LOCK.parent / 'check-lock.py'))
    lock_sha = hashlib.sha256(LOCK.read_bytes()).hexdigest()
    info, old = image_info(image), image_info(base)
    if info['Id'] == old['Id']:
        raise ValueError('V1 and V2 images must differ')
    labels = info['Config'].get('Labels') or {}
    if labels.get('pipeline.v2.revision') != revision or labels.get('pipeline.v2.lock-sha256') != lock_sha:
        raise ValueError('image/source/lock labels mismatch; rebuild reviewed candidate')
    if info['Config'].get('Entrypoint') != ['tini', '--', 'python3', '-m', 'opencode_pipeline.opencode_v2_preflight'] or info['Config'].get('Cmd') not in ([], None):
        raise ValueError('unexpected V2 entrypoint')
    name = 'pipeline-v2-recipe-' + uuid.uuid4().hex
    with tempfile.TemporaryFile() as log:
        try:
            try:
                proc = subprocess.run(smoke_args(info['Id'], name), stdout=log,
                                      stderr=subprocess.STDOUT, timeout=600, check=False)
                code = proc.returncode
            except subprocess.TimeoutExpired:
                code = 124
        finally:
            # A timeout of the docker CLI is not proof of container termination.
            subprocess.run(('docker', 'rm', '-f', name), stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30, check=False)
            if name in command('docker', 'ps', '-a', '--format', '{{.Names}}').splitlines():
                raise RuntimeError('pilot container still exists; cleanup required')
        log.seek(0)
        digest = hashlib.file_digest(log, 'sha256').hexdigest()
        log.seek(0, 2)
        log.seek(max(0, log.tell() - 8192))
        print(log.read(8192).decode(errors='replace'), file=sys.stderr)
    # Labels are build metadata, not supply-chain attestation. This report is
    # diagnostic only. It is never consumed as an authorization to run V2.
    return {'schema': 1, 'revision': revision, 'lock_sha256': lock_sha,
            'v1_image_id': old['Id'], 'v2_image_id': info['Id'],
            'configuration_smoke_exit': code, 'log_sha256': digest,
            'configuration_smoke_passed': code == 0, 'production_ready': False,
            'remaining': list(REMAINING)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True)
    parser.add_argument('--base', required=True)
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    try:
        # Reserve a new private artifact; never overwrite a previous report.
        with args.report.open('x', encoding='utf-8') as out:
            args.report.chmod(0o600)
            try:
                data = recipe(args.image, args.base)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
                print(f'Recipe refused: {exc}', file=sys.stderr)
                data = {'schema': 1, 'configuration_smoke_passed': False,
                        'production_ready': False, 'remaining': list(REMAINING),
                        'failure_type': type(exc).__name__}
            json.dump(data, out, indent=2)
            out.write('\n')
        return 0 if data['configuration_smoke_passed'] else 1
    except OSError as exc:
        print(f'Report refused: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
