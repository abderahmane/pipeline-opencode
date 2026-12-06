"""Extract a verified local R9 binary into a minimal, private build context.

No build, pull, npm or provider calls. Does not qualify either image.
The npm SHA512 refers to a package archive, not the extracted executable.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_confinement import DIGEST

ROOT = Path(__file__).resolve().parents[1]
INSTALL = '/opt/opencode-v2'
BINARY = 'node_modules/@opencode/cli-linux-x64-musl/bin/opencode'
LOCK = ROOT / 'docker/npm-tools-v2/package-lock.json'


def sha(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError('not-regular-file')
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verify_context(out: Path) -> dict[str, Any]:
    original = json.loads((out / 'source-manifest.json').read_text())
    lock = json.loads(LOCK.read_text())
    platform = lock['packages']['node_modules/@opencode/cli-linux-x64-musl']
    if (original.get('schema') != 'v2-binaries/1'
            or 'cli-linux-x64-musl' not in original.get('packages', [])
            or platform['version'] != '2.3.0'
            or not re.fullmatch(r'sha512-[A-Za-z0-9+/]{86}==', platform['integrity'])
            or original['files']['package-lock.json'] != sha(LOCK)
            or original['files'][BINARY] != sha(out / 'opencode')):
        raise ValueError('binary-manifest-or-lock-mismatch')
    with (out / 'opencode').open('rb') as stream:
        header = stream.read(20)
    if len(header) != 20 or header[:6] != b'\x7fELF\x02\x01' or header[18:20] != b'\x3e\x00':
        raise ValueError('binary-not-linux-amd64-elf')
    return {'schema': 'v2-minimal-binary/1', 'binary_sha256': sha(out / 'opencode'),
            'lockfile_sha256': sha(LOCK), 'platform_package_integrity': platform['integrity'],
            'source_manifest_sha256': sha(out / 'source-manifest.json'),
            'package_tarball_integrity_verified': False,
            'source_binary_matches_manifest': True}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='Full immutable R9 image ID')
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    if not DIGEST.fullmatch(args.image) or any(os.getenv(k) for k in ('DOCKER_HOST', 'DOCKER_CONTEXT')):
        parser.error('immutable local image ID and default local Docker required')
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'LANG', 'LC_ALL') if k in os.environ}

    def docker(*argv: str) -> str:
        return subprocess.run(['docker', *argv], env=env, text=True, capture_output=True,
                              timeout=120, check=True).stdout.strip()

    endpoint = docker('context', 'inspect', '--format', '{{.Endpoints.docker.Host}}')
    if not endpoint.startswith('unix://'):
        raise ValueError('nonlocal-docker')
    if docker('image', 'inspect', '--format', '{{.Id}}', args.image) != args.image:
        raise ValueError('image-mismatch')
    args.out.mkdir(mode=0o700, parents=True, exist_ok=False)
    name = 'pl2-extract-' + secrets.token_hex(12)
    docker('create', '--name', name, '--pull', 'never', '--network', 'none',
           '--entrypoint', '/bin/false', args.image)
    try:
        docker('cp', f'{name}:{INSTALL}/{BINARY}', str(args.out / 'opencode'))
        docker('cp', f'{name}:{INSTALL}/BINARY.sha256.json', str(args.out / 'source-manifest.json'))
        evidence = verify_context(args.out)
        evidence['source_image_id'] = args.image
        (args.out / 'BINARY.sha256.json').write_text(json.dumps(evidence, sort_keys=True) + '\n')
        (args.out / 'PILOT_ONLY').touch(mode=0o400)
        shutil.copyfile(ROOT / 'Dockerfile.agent-v2', args.out / 'Dockerfile')
        gateway = args.out / 'gateway-src'
        for folder, names in (('opencode_pipeline', ('__init__.py', 'v2_budget.py', 'v2_contract.py', 'v2_gateway.py', 'v2_ledger.py')),
                              ('scripts', ('v2_r10_gateway.py',))):
            dest = gateway / folder
            dest.mkdir(parents=True)
            for filename in names:
                shutil.copyfile(ROOT / folder / filename, dest / filename)
        (args.out / '.dockerignore').write_text('*\n!Dockerfile\n!opencode\n!BINARY.sha256.json\n!PILOT_ONLY\n!gateway-src/\n!gateway-src/**\n')
        (args.out / 'opencode').chmod(0o500)
    finally:
        docker('rm', '-f', name)
    print(json.dumps(evidence | {'qualified': False, 'production_ready': False}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
