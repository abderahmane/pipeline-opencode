#!/usr/bin/env python3
"""Host-only capture of real V2 CLI metadata, after successful offline recipe.

No model calls, host mounts or production credentials. Not a promotion gate.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

if __package__:
    from scripts.safe_git import ArchiveWithoutGit
    from scripts.v2_recipe import LOCK, command, image_info, smoke_args
else:  # CLI historique : python3 scripts/v2_runtime_capture.py
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts.safe_git import ArchiveWithoutGit
    from scripts.v2_recipe import LOCK, command, image_info, smoke_args

PROBES = ('--version', '--help', 'run --help', 'debug config --help')


def check_identity(report: dict, image: dict, base: dict, revision: str, lock_sha: str) -> None:
    expected = {'revision': revision, 'lock_sha256': lock_sha,
                'v2_image_id': image['Id'], 'v1_image_id': base['Id']}
    if (report.get('schema') != 1 or report.get('configuration_smoke_passed') is not True
            or report.get('configuration_smoke_exit') != 0
            or report.get('production_ready') is not False
            or any(report.get(k) != v for k, v in expected.items())
            or image['Id'] == base['Id']):
        raise ValueError('recipe identity or status mismatch')
    labels = image['Config'].get('Labels') or {}
    if labels.get('pipeline.v2.revision') != revision or labels.get('pipeline.v2.lock-sha256') != lock_sha:
        raise ValueError('image labels mismatch')
    if image['Config'].get('Entrypoint') != ['tini', '--', 'python3', '-m', 'opencode_pipeline.opencode_v2_preflight'] or image['Config'].get('Cmd') not in ([], None):
        raise ValueError('unexpected entrypoint')


def probe_args(image_id: str, name: str, probe: str) -> tuple[str, ...]:
    if probe not in PROBES:
        raise ValueError('unknown probe')
    args = smoke_args(image_id, name)
    return (*args[:-1], '--entrypoint', '/usr/local/bin/opencode', args[-1], *probe.split())


def capture(image_id: str, probe: str) -> dict:
    name = 'pipeline-v2-capture-' + uuid.uuid4().hex
    try:
        proc = subprocess.run(probe_args(image_id, name, probe), capture_output=True,
                              timeout=60, check=False)
        # Metadata only; refuse unexpectedly large or non-UTF8 output.
        if len(proc.stdout) + len(proc.stderr) > 1024 * 1024:
            raise ValueError('unexpectedly large CLI metadata')
        return {'argv': probe.split(), 'exit': proc.returncode,
                'stdout': proc.stdout.decode('utf-8'), 'stderr': proc.stderr.decode('utf-8')}
    finally:
        subprocess.run(('docker', 'rm', '-f', name), stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30, check=False)
        if name in command('docker', 'ps', '-a', '--format', '{{.Names}}').splitlines():
            raise RuntimeError('capture container still exists')


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--image', required=True)
    p.add_argument('--base', required=True)
    p.add_argument('--recipe', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    args = p.parse_args()
    # O_EXCL: no overwrite, private from creation. Report is diagnostic only.
    fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    observations: list[dict] = []
    result: dict = {'schema': 1, 'production_ready': False, 'complete': False, 'probes': observations}
    try:
        if command('git', 'status', '--porcelain', '--untracked-files=all'):
            raise ValueError('clean reviewed checkout required; keep output outside repo')
        revision = command('git', 'rev-parse', 'HEAD')
        lock_sha = hashlib.sha256(LOCK.read_bytes()).hexdigest()
        image, base = image_info(args.image), image_info(args.base)
        check_identity(json.loads(args.recipe.read_text()), image, base, revision, lock_sha)
        result.update(revision=revision, lock_sha256=lock_sha, image_id=image['Id'])
        version = json.loads((LOCK.parent / 'package.json').read_text())['dependencies']['@opencode/cli']
        for probe in PROBES:
            observation = capture(image['Id'], probe)
            observations.append(observation)
            if observation['exit'] != 0:
                raise RuntimeError('CLI probe failed')
            if probe == '--version' and observation['stdout'].strip() not in (version, f'opencode v{version}'):
                raise ValueError('CLI version differs from manifest')
        result['complete'] = True
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
        result['failure_type'] = type(exc).__name__
        print(f'Capture refused: {type(exc).__name__}', file=sys.stderr)
        if isinstance(exc, ArchiveWithoutGit):
            print('No .git: clone or initialize a clean reviewed checkout before V2 recipe', file=sys.stderr)
    finally:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump(result, out, indent=2, ensure_ascii=False)
            out.write('\n')
    return 0 if result['complete'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
