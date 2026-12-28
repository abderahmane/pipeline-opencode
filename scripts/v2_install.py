"""R12: install an offline V2/ECC candidate or restore exact admitted images.

No provider calls, no publication, no new runtime trust grants. A local rebuild
and an admitted pipeline are intentionally different states.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, cast

from opencode_pipeline.env_flags import env_bool, env_choice
from opencode_pipeline.v2_docker import Docker, DockerError, host_env
from opencode_pipeline.v2_platform_policy import (
    architectures,
    cgroup_version,
    check_v1_capabilities,
)
from opencode_pipeline.v2_staging import scanner_identity
from scripts import v2_ecc_setup as setup
from scripts.v2_ecc_image_mac import build_context
from scripts.v2_ecc_local import LINUX_IMAGE as LINUX_IMAGE
from scripts.v2_ecc_mac_probe import BINARY_SHA, probe_args

ROOT = Path(__file__).resolve().parents[1]
TAG = 'opencode-v2-r120:local'
BASE_TAG = 'opencode-v2-r120-base:local'
LOCK = ROOT / 'docker/npm-tools-v2/package-lock.json'
PLATFORM_PACKAGE = 'node_modules/@opencode/cli-linux-x64-musl'
PLATFORM_URL = 'https://registry.npmjs.org/@opencode/cli-linux-x64-musl/-/cli-linux-x64-musl-2.3.0.tgz'
MAX_PACKAGE = 256 * 1024**2
REGISTRY_REF = re.compile(r'[a-z0-9][a-z0-9.:-]*(?:/[a-z0-9][a-z0-9._-]*)+@sha256:[0-9a-f]{64}')
IMAGE_ID = re.compile(r'sha256:[0-9a-f]{64}')
SMOKE_STATUS = 'PASS_R105_PACKAGED_OFFLINE'


def host(docker: Docker) -> dict[str, Any]:
    # V1's flag is retained for the operator interface. In V2 false only
    # relaxes the installer host requirement on Intel macOS. The separate
    # offline mode never authorizes a task.
    required = env_bool('PIPELINE_CGROUP_REQUIRED', True)
    mode = env_choice('PIPELINE_V2_INSTALLER_MODE', 'strict', ('strict', 'offline-compatible'))
    native = sys.platform == 'linux'
    mac = sys.platform == 'darwin'
    if (not native and not (mac and not required)) or platform.machine() != 'x86_64' or sys.version_info < (3, 11):
        raise ValueError('linux-amd64-python311-required; Intel macOS offline installer: PIPELINE_CGROUP_REQUIRED=false')
    row = json.loads(docker.command('info', '--format', '{{json .}}', limit=4*1024**2))
    version = str(row.get('CgroupVersion'))
    wanted = cgroup_version(os.environ)
    allowed_versions = ('1', '2') if mode == 'offline-compatible' else (wanted,)
    if (row.get('OSType') != 'linux' or row.get('Architecture') not in architectures(os.environ)
            or version not in allowed_versions):
        raise ValueError(f'local-linux-amd64-cgroup-v{wanted}-docker-required')
    if mode == 'strict' and version == '1':
        check_v1_capabilities(row)
    return {'host_platform': sys.platform, 'host_architecture': platform.machine(),
            'host_cgroup_required': required, 'docker_cgroup_version': int(version),
            'installer_mode': mode, 'docker_cgroup_v2_available': version == '2',
            'native_linux_host': native, 'host_cgroup_proven': False,
            'scope': ('cgroup-v1-offline-installer-only' if version == '1' else
                      'native-linux-installer' if native else 'macos-offline-installer-only')}


def git(*args: str) -> str:
    return subprocess.check_output(['git', *args], cwd=ROOT, env=host_env(), text=True, timeout=30).strip()


def clean_commit() -> str:
    # Untracked operator files are never sent: the base context is git archive HEAD.
    if git('status', '--porcelain', '--untracked-files=no'):
        raise ValueError('commit-tracked-changes-before-build')
    commit = git('rev-parse', 'HEAD')
    if not re.fullmatch(r'[0-9a-f]{40,64}', commit):
        raise ValueError('source-commit-required')
    return commit


def download(url: str, target: Path, maximum: int) -> None:
    # The expected digests are embedded in the reviewed checkout, not downloaded
    # from the same source as a substitute for verification.
    deadline = time.monotonic() + 600
    with urllib.request.urlopen(url, timeout=30) as response, target.open('xb') as stream:
        remaining = maximum
        while chunk := response.read(min(1024*1024, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0 or time.monotonic() > deadline:
                raise ValueError('download-limit')
            stream.write(chunk)


def extract_member(archive: Path, member: str, target: Path, expected: str,
                   maximum: int = MAX_PACKAGE, *, algorithm: str = 'sha256') -> None:
    # Never unpack the archive tree, symlinks or paths chosen by the archive.
    with tarfile.open(archive, 'r:gz') as tar:
        matches = [m for m in tar.getmembers() if m.name == member]
        if len(matches) != 1 or not matches[0].isfile() or not 0 < matches[0].size <= maximum:
            raise ValueError('archive-member-invalid')
        source = tar.extractfile(matches[0])
        if source is None:
            raise ValueError('archive-member-missing')
        with source, target.open('xb') as output:
            shutil.copyfileobj(source, output, 1024*1024)
    with target.open('rb') as stream:
        if hashlib.file_digest(stream, algorithm).hexdigest() != expected:
            target.unlink()
            raise ValueError('extracted-binary-digest-mismatch')
    target.chmod(0o500)


def obtain_binary(context: Path) -> Path:
    item = json.loads(LOCK.read_text())['packages'][PLATFORM_PACKAGE]
    if (item['version'] != '2.3.0' or item['resolved'] != PLATFORM_URL
            or not re.fullmatch(r'sha512-[A-Za-z0-9+/]{86}==', item['integrity'])):
        raise ValueError('platform-lock-invalid')
    archive = context / 'platform.tgz'
    download(PLATFORM_URL, archive, MAX_PACKAGE)
    with archive.open('rb') as stream:
        integrity = 'sha512-' + base64.b64encode(hashlib.file_digest(stream, 'sha512').digest()).decode('ascii')
    if integrity != item['integrity']:
        raise ValueError('npm-archive-integrity-mismatch')
    binary = context / 'opencode'
    extract_member(archive, 'package/bin/opencode', binary, BINARY_SHA)
    with binary.open('rb') as stream:
        header = stream.read(20)
    if len(header) != 20 or header[:6] != b'\x7fELF\x02\x01' or header[18:20] != b'\x3e\x00':
        raise ValueError('binary-not-linux-amd64-elf')
    archive.unlink()
    return binary


def image_id(docker: Docker, ref: str) -> str:
    row = docker.inspect('image', 'inspect', ref)
    image = row.get('Id', '')
    if (not IMAGE_ID.fullmatch(image) or row.get('Os') != 'linux' or row.get('Architecture') != 'amd64'):
        raise ValueError('image-platform-or-identity')
    docker.image(image)
    return cast(str, image)


def expected_images() -> dict[str, str]:
    lock = setup.read_historical_lock(setup.QUALIFIED / 'agent-image.lock.json', setup.QUALIFIED / 'seccomp.json')
    return {role: item['image_id'] for role, item in lock['images'].items()} | {'ecc': LINUX_IMAGE}


def registry_map(path: Path) -> dict[str, str]:
    from opencode_pipeline.v2_contract import parse_json
    with path.open('rb') as stream:
        raw = stream.read(16385)
    if len(raw) > 16384:
        raise ValueError('registry-map-size')
    row = parse_json(raw)
    if (not isinstance(row, dict) or set(row) != set(expected_images())
            or any(not isinstance(ref, str) or not REGISTRY_REF.fullmatch(ref) for ref in row.values())):
        raise ValueError('registry-map-requires-five-digest-references')
    return row


def restore(docker: Docker, refs: dict[str, str]) -> str:
    # The registry manifest digest is not the image configuration digest. Both
    # must be checked. No ref from this mapping can change the trusted IDs.
    for role, expected in expected_images().items():
        try:
            docker.image(expected)
        except (DockerError, ValueError):
            docker.command('pull', '--platform=linux/amd64', refs[role], timeout=1800, limit=4*1024**2)
            if image_id(docker, refs[role]) != expected:
                raise ValueError('registry-image-id-mismatch:' + role) from None
            if refs[role] not in (docker.inspect('image', 'inspect', refs[role]).get('RepoDigests') or []):
                raise ValueError('registry-manifest-digest-mismatch:' + role) from None
        if image_id(docker, expected) != expected:
            raise ValueError('admitted-image-missing:' + role)
    return LINUX_IMAGE


def build_image(docker: Docker, commit: str, work: Path) -> str:
    # Build V1 as an implementation dependency under its own V2-private tag;
    # never overwrite the user's V1 tag or use an arbitrary working directory.
    archive = work / 'source.tar'
    with archive.open('xb') as stream:
        subprocess.run(['git', 'archive', '--format=tar', commit], cwd=ROOT, env=host_env(),
                       stdout=stream, check=True, timeout=60)
    base_iid = work / 'base.iid'
    with archive.open('rb') as stream:
        subprocess.run(['docker', 'build', '--platform=linux/amd64', '--pull=false',
                        '--build-arg', 'ECC_SHIELD_BUILD=strict', '--build-arg', 'PERMISSIONS_PROBE=strict',
                        '--iidfile', str(base_iid), '-t', BASE_TAG, '-'], stdin=stream, check=True,
                       env=host_env() | {'DOCKER_BUILDKIT': '1'}, timeout=3600)
    base = base_iid.read_text().strip()
    if image_id(docker, BASE_TAG) != base:
        raise ValueError('base-build-identity')
    context = work / 'ecc'
    context.mkdir()
    build_context(context)
    obtain_binary(context)
    # Pin this particular base during the offline build with a unique tag.
    temporary = 'opencode-v2-r120-base:' + secrets.token_hex(12)
    iid = work / 'ecc.iid'
    docker.command('tag', base, temporary)
    try:
        if image_id(docker, temporary) != base:
            raise ValueError('base-tag-identity')
        subprocess.run(['docker', 'build', '--network', 'none', '--pull=false', '--platform=linux/amd64',
                        '--build-arg', 'BASE_IMAGE=' + temporary, '--label', 'org.opencode.r120.source=' + commit,
                        '--iidfile', str(iid), str(context)],
                       env=host_env() | {'DOCKER_BUILDKIT': '0'}, check=True, timeout=900)
        image = iid.read_text().strip()
        if image_id(docker, image) != image or image_id(docker, temporary) != base:
            raise ValueError('ecc-build-identity')
        row, prior = docker.inspect('image', 'inspect', image), docker.inspect('image', 'inspect', base)
        layers = prior['RootFS']['Layers']
        if (row['RootFS']['Layers'][:len(layers)] != layers or row['Config']['User'] != '1000:1000'
                or row['Config']['Entrypoint'] != ['/opt/ecc-port/boot-r105.sh']):
            raise ValueError('ecc-image-ancestry-or-config')
        return image
    finally:
        docker.command('image', 'rm', temporary, timeout=30)


def smoke(docker: Docker, image: str) -> dict[str, Any]:
    # Reuse the native packaged exercise with no bind mount, no provider, no
    # source repository or credentials. It is not a production qualification.
    if image_id(docker, image) != image:
        raise ValueError('smoke-image-id')
    name = 'opencode-r120-smoke-' + secrets.token_hex(12)
    command = probe_args(image, name, 'v2', None)
    command = command[:command.index('--entrypoint')] + [image]
    command[1:1] = ['--pull=never']
    try:
        code, raw = docker.result(*command, timeout=300, limit=8*1024**2, merge_stderr=True)
        # native_smoke prints its terminal JSON with indentation. Read only the
        # actual final object, not a textual PASS substring in diagnostic logs.
        report = None
        decoder = json.JSONDecoder()
        text = raw.decode('utf-8', errors='strict')
        for match in re.finditer(r'(?m)^\{', text):
            try:
                value, end = decoder.raw_decode(text[match.start():])
            except ValueError:
                continue
            if not text[match.start()+end:].strip():
                report = value
        if (code != 0 or not isinstance(report, dict) or report.get('status') != SMOKE_STATUS
                or report.get('production_ready') is not False or report.get('full_ecc_qualified') is not False):
            raise ValueError('packaged-native-smoke-failed')
        return {'status': SMOKE_STATUS, 'sha256': hashlib.sha256(raw).hexdigest()}
    finally:
        # --rm normally removes it; clean up only our own uniquely named test.
        if docker.result('inspect', name, timeout=10)[0] == 0:
            docker.remove(name)



def verify_installed(docker: Docker, image: str) -> None:
    row = docker.inspect('image', 'inspect', image)
    config = row['Config']
    if (config['User'] != '1000:1000' or config['Entrypoint'] != ['/opt/ecc-port/boot-r105.sh']
            or (image != LINUX_IMAGE and (config.get('Labels') or {}).get('org.opencode.r120.source') != clean_commit())):
        raise ValueError('installed-image-config-or-source-mismatch')
    # The packaged binary and ECC version are read from the actual image, not
    # inferred from its tag. Do not run the inherited V1 entrypoint.
    name = 'opencode-r120-check-' + secrets.token_hex(12)
    command = probe_args(image, name, 'v2', None)
    command = command[:command.index('--entrypoint')] + ['--entrypoint', '/bin/sh', image, '-ec',
        'test "$(/usr/local/bin/opencode --version)" = "opencode v2.3.0"; '
        'printf "%s  %s\\n" "' + BINARY_SHA + '" /opt/opencode-v2-ecc-probe | sha256sum -c -; '
        'test "$(node -p \'require("/opt/npm-tools/node_modules/ecc-universal/package.json").version\')" = 2.2.3']
    command[1:1] = ['--pull=never']
    try:
        docker.command(*command, timeout=60, limit=1024*1024)
    finally:
        if docker.result('inspect', name, timeout=10)[0] == 0:
            docker.remove(name)


def reusable(docker: Docker, commit: str) -> str | None:
    try:
        return image_id(docker, LINUX_IMAGE)
    except DockerError:
        pass
    try:
        image = image_id(docker, TAG)
    except DockerError:
        return None
    row = docker.inspect('image', 'inspect', image)
    if (row['Config'].get('Labels') or {}).get('org.opencode.r120.source') != commit:
        return None
    return image


def availability(docker: Docker) -> dict[str, Any]:
    expected = expected_images()
    missing = []
    for role, identity in expected.items():
        try:
            if image_id(docker, identity) != identity:
                raise ValueError('image-identity')
        except (DockerError, ValueError, KeyError):
            missing.append(role)
    lock = setup.read_historical_lock(setup.QUALIFIED / 'agent-image.lock.json', setup.QUALIFIED / 'seccomp.json')
    scanner = None
    for path in setup.scanner_candidates(Path.home(), setup.QUALIFIED / 'agent-image.lock.json'):
        try:
            scanner_identity(path, lock['scanner_sha256'])
            if setup.executable_platform(path):
                scanner = str(path)
                break
        except (OSError, ValueError):
            continue
    current_policy = lock['policy_key'] == setup.policy_key()
    return {'missing_admitted_images': missing, 'verified_scanner': scanner,
            'historical_lock_matches_current_policy': current_policy,
            'pipeline_resources_present': current_policy and not missing and scanner is not None,
            'pipeline_ecc_image_id': LINUX_IMAGE, 'provider_checked': False, 'production_ready': False}


def install_scanner(docker: Docker, image: str) -> str | None:
    # Reuse the V1 build's scanner only if the exact existing Linux trust pin
    # matches. Never replace an existing binary or silently grant trust.
    lock = setup.read_historical_lock(setup.QUALIFIED / 'agent-image.lock.json', setup.QUALIFIED / 'seccomp.json')
    target = Path.home() / '.local/bin/gitleaks'
    if target.exists() or target.is_symlink():
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.parent.resolve() != target.parent:
        raise ValueError('scanner-install-directory-symlink')
    name = 'opencode-r120-scanner-' + secrets.token_hex(12)
    with tempfile.TemporaryDirectory(prefix='r120-scanner-', dir=target.parent) as tmp:
        file = Path(tmp) / 'gitleaks'
        docker.command('create', '--name', name, '--pull', 'never', '--network', 'none', '--entrypoint', '/bin/false', image)
        try:
            if docker.result('cp', name + ':/usr/local/bin/gitleaks', str(file), timeout=120)[0] != 0:
                return None
            file.chmod(0o500)
            try:
                scanner_identity(file, lock['scanner_sha256'])
            except ValueError:
                return None
            if not setup.executable_platform(file):
                return None
            # Atomic no-overwrite. Same directory/filesystem; no symlink follow.
            os.link(file, target)
            return str(target)
        finally:
            docker.remove(name)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=('build', 'check', 'smoke', 'cgroup-check'))
    source = p.add_mutually_exclusive_group()
    source.add_argument('--registry-map', type=Path)
    source.add_argument('--from-source', action='store_true')
    args = p.parse_args()
    if args.action != 'build' and (args.registry_map is not None or args.from_source):
        p.error('build options require build action')
    try:
        docker = Docker()
        boundary = host(docker)
        if args.action == 'cgroup-check':
            print(json.dumps({'status': ('DOCKER_CGROUP_V2_AVAILABLE' if boundary['docker_cgroup_v2_available']
                                         else 'DOCKER_CGROUP_V1_OFFLINE_ONLY'), 'production_ready': False,
                              'provider_called': False, **boundary}, sort_keys=True))
            return 0 if boundary['docker_cgroup_v2_available'] else 1
        proof: dict[str, Any] | None
        if args.action == 'build':
            commit = clean_commit()
            if args.registry_map is not None:
                image = restore(docker, registry_map(args.registry_map))
            else:
                cached_image = None if args.from_source else reusable(docker, commit)
                if cached_image is None:
                    with tempfile.TemporaryDirectory(prefix='opencode-r120-') as tmp:
                        cached_image = build_image(docker, commit, Path(tmp))
                image = cached_image
            verify_installed(docker, image)
            proof = smoke(docker, image)
            if clean_commit() != commit:
                raise ValueError('source-changed-during-build')
            docker.command('tag', image, TAG)
            # If the packaged scanner differs, the existing pin remains required.
            if boundary['native_linux_host'] and boundary['docker_cgroup_v2_available']:
                install_scanner(docker, image)
        else:
            image = image_id(docker, TAG)
            verify_installed(docker, image)
            proof = smoke(docker, image) if args.action == 'smoke' else None
        resources = availability(docker)
        if not boundary['native_linux_host'] or not boundary['docker_cgroup_v2_available']:
            resources['pipeline_resources_present'] = False
        report = {'status': 'IMAGE_AVAILABLE' if args.action == 'check' else 'OFFLINE_IMAGE_READY',
                  'image': image, 'tag': TAG, 'opencode': '2.3.0', 'ecc': '2.2.3',
                  'image_admitted_for_pipeline': boundary['native_linux_host'] and boundary['docker_cgroup_v2_available'] and image == LINUX_IMAGE and resources['historical_lock_matches_current_policy'], 'smoke': proof,
                  'provider_called': False} | resources | boundary
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError, tarfile.TarError) as exc:
        print(json.dumps({'status': 'BLOCKED', 'reason': str(exc) if isinstance(exc, (DockerError, ValueError)) else type(exc).__name__,
                          'provider_called': False, 'production_ready': False}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
