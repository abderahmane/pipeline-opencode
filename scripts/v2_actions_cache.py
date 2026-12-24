"""Reuse qualified images/evidence from the trusted Actions branch only.

No keys, target sources, checkout, logs or raw run directories are stored.
The cache is an optimization, not an alternate qualification authority.
A miss/corrupt entry triggers real preparation; all admissions are rechecked.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from opencode_pipeline.operational_limits import overrides
from opencode_pipeline.v2_docker import Docker, DockerError
from opencode_pipeline.v2_image_lock import ROLES, digest, policy_key, sha
from opencode_pipeline.v2_real_git import git
from scripts.v2_campaign_resume import write_json

ROOT = Path(__file__).resolve().parents[1]
FILES = ('agent-image.lock.json', *(r + '-image.json' for r in (*ROLES, 'proxy')),
         'seccomp.json', 'registry.json', 'provider.json', 'gitleaks', 'ecc-source.zip',
         'ecc-joint-evidence.zip', 'prepared.json', 'build.json',
         'build-contexts/proxy/squid.conf', 'build-contexts/proxy/allowlist.txt')


def cache_key(profile: str, provider: str, url: str, source: Path, commit: str, files: dict) -> str:
    # Include implementation/evidence inputs, not issue number or project source.
    paths = [ROOT / 'Dockerfile.agent-v2', ROOT / 'docker/npm-tools-v2/package-lock.json',
             ROOT / 'docs/v2/q1-review.json']
    for folder in ('scripts', 'opencode_pipeline', 'config/v2-direct', 'docs/v2/r114-qualified'):
        paths.extend(p for p in (ROOT / folder).rglob('*') if p.is_file() and not p.is_symlink()
                     and '__pycache__' not in p.parts and p.suffix != '.pyc')
    inputs = {p.relative_to(ROOT).as_posix(): sha(p) for p in sorted(set(paths))}
    deps = {}
    if profile in ('node', 'node-native', 'angular'):
        import hashlib
        for name in ('package.json', 'package-lock.json'):
            if name in files:
                deps[name] = hashlib.sha256(git(source, 'show', commit + ':' + name, limit=8*1024**2)).hexdigest()
    return digest({'schema': 'v2-actions-cache/1', 'policy': policy_key(), 'inputs': inputs,
                   'profile': profile, 'provider': provider, 'url': url, 'dependency_inputs': deps, 'operational_limits': overrides(),
                   'npm_metadata_quarantine': os.environ.get('V2_NPM_METADATA_QUARANTINE', 'true'),
                   'public_fingerprint_review': os.environ.get('V2_PUBLIC_FINGERPRINT_REVIEW', 'true')})


def cache_root(env: dict[str, str]) -> Path | None:
    value = env.get('V2_QUALIFIED_CACHE_DIR')
    if not value:
        return None
    p = Path(value)
    if p.resolve() != p or p.parent != Path(env['RUNNER_TEMP']).resolve() or p.name != 'v2-qualified-cache':
        raise ValueError('qualified-cache-location')
    if p.exists() and not p.is_dir():
        raise ValueError('qualified-cache-location')
    return p


def copy_resources(source: Path, dest: Path) -> None:
    dest.mkdir(mode=0o700, exist_ok=False)
    for name in FILES:
        original = source / name
        # Neither a symlink nor a path escaping the trusted cache.
        if original.resolve() != original or not original.is_file():
            raise ValueError('qualified-cache-resource-invalid')
        target = dest / name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copyfile(original, target)
    (dest / 'gitleaks').chmod(0o500)
    for name in ('squid.conf', 'allowlist.txt'):
        (dest / 'build-contexts/proxy' / name).chmod(0o644)


def restore(root: Path, key: str, dest: Path) -> dict | None:
    from scripts.ecc_v2_port.real_guidance import guidance
    from scripts.v2_actions import admitted_resources
    from scripts.v2_ecc_evidence import import_proof
    entry = root / key
    if not entry.is_dir() or entry.resolve() != entry:
        return None
    try:
        manifest_path = entry / 'receipt.json'
        if manifest_path.is_symlink():
            raise ValueError('qualified-cache-receipt')
        receipt = json.loads(manifest_path.read_text())
        expected = {'resources/' + n for n in FILES} | {'images.tar'}
        if receipt.get('key') != key or set(receipt.get('files', {})) != expected:
            raise ValueError('qualified-cache-inventory')
        for name in sorted(expected):
            p = entry / name
            if p.resolve() != p or sha(p) != receipt['files'][name]:
                raise ValueError('qualified-cache-digest')
        copy_resources(entry / 'resources', dest)
        lock, scanner, refs, provider = admitted_resources(dest, local=True)
        marker = json.loads((dest / 'prepared.json').read_text())
        if marker['lock'] != lock['content_key'] or sha(dest / 'ecc-joint-evidence.zip') != marker['ecc_evidence_sha256']:
            raise ValueError('qualified-cache-proof-digest')
        guidance(dest / 'ecc-source.zip', 'tdd')
        proof = dest / 'cache-proof-check'
        proof.mkdir(mode=0o700)
        import_proof(dest / 'ecc-joint-evidence.zip', marker['ecc_evidence_sha256'], lock, proof)
        shutil.rmtree(proof)
        docker = Docker()
        docker.command('load', '-i', str(entry / 'images.tar'), timeout=900, limit=4*1024**2)
        for image in set(refs.values()):
            docker.image(image)
        return {'lock': lock['content_key'], 'ecc_evidence_sha256': marker['ecc_evidence_sha256']}
    except (OSError, ValueError, KeyError, TypeError, DockerError, subprocess.SubprocessError):
        if dest.is_dir() and dest.resolve() == dest:
            shutil.rmtree(dest)
        print(json.dumps({'v2_qualification_cache': 'invalid-rebuild'}), flush=True)
        return None


def save(root: Path, key: str, resources: Path, refs: dict) -> None:
    root.mkdir(mode=0o700, exist_ok=True)
    if root.resolve() != root:
        raise ValueError('qualified-cache-location')
    # Stage outside the cached directory; never expose incomplete receipts.
    with tempfile.TemporaryDirectory(prefix='v2-qualified-export-', dir=root.parent) as folder:
        stage = Path(folder) / key
        stage.mkdir(mode=0o700)
        copy_resources(resources, stage / 'resources')
        docker = Docker()
        docker.command('save', '-o', str(stage / 'images.tar'), *sorted(set(refs.values())), timeout=900)
        names = ['resources/' + n for n in FILES] + ['images.tar']
        write_json(stage / 'receipt.json', {'key': key, 'files': {n: sha(stage / n) for n in names}})
        # Only one qualified bundle is retained per workflow cache. Different
        # dependencies or provider configuration require a fresh qualification.
        for child in root.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
        stage.rename(root / key)
