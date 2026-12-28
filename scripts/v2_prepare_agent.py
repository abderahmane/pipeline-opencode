"""Extract a verified local R9 binary into a minimal, private build context.

No build, pull, npm or provider calls. Does not qualify either image.
The npm SHA512 refers to a package archive, not the extracted executable.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_confinement import DIGEST

ROOT = Path(__file__).resolve().parents[1]
INSTALL = '/opt/opencode-v2'
BINARY = 'node_modules/@opencode/cli-linux-x64-musl/bin/opencode'
LOCK = ROOT / 'docker/npm-tools-v2/package-lock.json'
GATEWAY_SOURCES = (
    ('opencode_pipeline', ('__init__.py', 'operational_limits.py', 'v2_budget.py', 'v2_contract.py', 'v2_gateway.py', 'v2_failure_detail.py', 'v2_ledger.py', 'v2_confinement.py', 'v2_real_provider.py', 'v2_direct_provider.py', 'v2_external_gateway.py', 'native_v2.py', 'ecc_v2.py', 'agent_permissions.py', 'env_flags.py', 'prompt_rules.py')),
    ('scripts', ('v2_r10_gateway.py', 'v2_real_gateway.py', 'v2_r10_native_fixture.py', 'v2_wire_probe.py', 'v2_permission_probe.py')),
)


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


def recover_manifest(out: Path, archive: Path) -> dict[str, Any]:
    """Verify the npm tarball against the pinned lock and the installed ELF."""
    platform = json.loads(LOCK.read_text())['packages'][BINARY.rsplit('/bin/', 1)[0]]
    if platform['version'] != '2.3.0' or not re.fullmatch(r'sha512-[A-Za-z0-9+/]{86}==', platform['integrity']):
        raise ValueError('invalid-platform-lock')
    if archive.is_symlink() or not archive.is_file() or not 0 < archive.stat().st_size <= 256 * 1024**2:
        raise ValueError('invalid-platform-archive')
    with archive.open('rb') as stream:
        actual = base64.b64encode(hashlib.file_digest(stream, 'sha512').digest()).decode('ascii')
        if 'sha512-' + actual != platform['integrity']:
            raise ValueError('platform-archive-integrity-mismatch')
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode='r:gz') as package:
            members = [m for m in package.getmembers() if m.name == 'package/bin/opencode']
            if len(members) != 1 or not members[0].isfile() or members[0].size != (out / 'opencode').stat().st_size:
                raise ValueError('platform-archive-binary-mismatch')
            binary = package.extractfile(members[0])
            if binary is None:
                raise ValueError('platform-archive-binary-missing')
            with binary:
                digest = hashlib.sha256()
                while chunk := binary.read(1024 * 1024):
                    digest.update(chunk)
                binary_sha = digest.hexdigest()
            if binary_sha != sha(out / 'opencode'):
                raise ValueError('platform-archive-binary-mismatch')
    (out / 'source-manifest.json').write_text(json.dumps({
        'schema': 'v2-binaries/1', 'packages': ['cli-linux-x64-musl'],
        'files': {'package-lock.json': sha(LOCK), BINARY: binary_sha},
        'origin': 'reconstructed-from-lock-verified-npm-archive',
        'platform_package_integrity': platform['integrity'],
    }, sort_keys=True) + '\n')
    return verify_context(out) | {
        'package_tarball_integrity_verified': True,
        'source_manifest_origin': 'reconstructed-from-lock-verified-npm-archive',
    }


def recover_cached_manifest(out: Path, name: str, packages: Path | None,
                            docker: Callable[..., str]) -> dict[str, Any]:
    platform = json.loads(LOCK.read_text())['packages'][BINARY.rsplit('/bin/', 1)[0]]
    if not re.fullmatch(r'sha512-[A-Za-z0-9+/]{86}==', platform['integrity']):
        raise ValueError('invalid-platform-lock')
    key = base64.b64decode(platform['integrity'][7:], validate=True).hex()
    suffix = f'_cacache/content-v2/sha512/{key[:2]}/{key[2:4]}/{key[4:]}'
    local = [Path.home() / '.npm' / suffix]
    if packages is not None:
        local.insert(0, packages / 'opencode-platform.tgz')
    for candidate in local:
        if candidate.is_file():
            return recover_manifest(out, candidate)
    archive = out / 'platform-cache.tgz'
    for cache in ('/root/.npm', '/home/node/.npm', '/opt/opencode-v2/.npm'):
        try:
            docker('cp', f'{name}:{cache}/{suffix}', str(archive))
        except subprocess.CalledProcessError:
            archive.unlink(missing_ok=True)
            continue
        try:
            return recover_manifest(out, archive)
        finally:
            archive.unlink(missing_ok=True)
    raise ValueError('npm-platform-archive-not-in-local-cache')


def stage_apks(context: Path, packages: Path | None) -> dict[str, dict[str, str]]:
    """Copy only regular APKs from explicitly supplied role directories.

    APK itself verifies signatures using the pinned base's Alpine keys.
    Record exact archive hashes; no network or package execution here.
    """
    result: dict[str, dict[str, str]] = {}
    if packages is not None and (packages.is_symlink() or not packages.is_dir()):
        raise ValueError('invalid-apk-directory')
    for role in ('agent', 'helper'):
        dest = context / 'apks' / role
        dest.mkdir(parents=True, exist_ok=False)
        (dest / 'manifest.json').write_text('{}\n')
        files: dict[str, str] = {}
        if packages is not None:
            source = packages / role
            if source.is_symlink() or not source.is_dir():
                raise ValueError('invalid-apk-role-directory')
            for path in sorted(source.iterdir()):
                if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9+_.-]*\.apk', path.name)
                        or path.is_symlink() or not path.is_file()
                        or not 0 < path.stat().st_size <= 128 * 1024**2):
                    raise ValueError('invalid-apk-file')
                before = sha(path)
                shutil.copyfile(path, dest / path.name)
                if sha(dest / path.name) != before:
                    raise ValueError('apk-copy-mismatch')
                files[path.name] = before
            if not files:
                raise ValueError('empty-apk-role-directory')
        (dest / 'manifest.json').write_text(json.dumps(files, sort_keys=True) + '\n')
        result[role] = files
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='Full immutable R9 image ID')
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--offline-apks', type=Path, help='directory containing agent/ and helper/ signed APKs')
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
        try:
            docker('cp', f'{name}:{INSTALL}/BINARY.sha256.json', str(args.out / 'source-manifest.json'))
        except subprocess.CalledProcessError:
            evidence = recover_cached_manifest(args.out, name, args.offline_apks, docker)
        else:
            evidence = verify_context(args.out)
        evidence['source_image_id'] = args.image
        evidence['offline_apks'] = stage_apks(args.out, args.offline_apks)
        (args.out / 'BINARY.sha256.json').write_text(json.dumps(evidence, sort_keys=True) + '\n')
        (args.out / 'PILOT_ONLY').touch(mode=0o400)
        shutil.copyfile(ROOT / 'Dockerfile.agent-v2', args.out / 'Dockerfile')
        gateway = args.out / 'gateway-src'
        for folder, names in GATEWAY_SOURCES:
            dest = gateway / folder
            dest.mkdir(parents=True)
            for filename in names:
                shutil.copyfile(ROOT / folder / filename, dest / filename)
        (args.out / '.dockerignore').write_text('*\n!Dockerfile\n!opencode\n!BINARY.sha256.json\n!PILOT_ONLY\n!gateway-src/\n!gateway-src/**\n!apks/\n!apks/**\n')
        (args.out / 'opencode').chmod(0o500)
    finally:
        docker('rm', '-f', name)
    print(json.dumps(evidence | {'qualified': False, 'production_ready': False}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
