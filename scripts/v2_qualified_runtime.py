"""Bind the staged LIVE pilot to locally qualified resources, never to a bare lock.

This is operator-owned local evidence, not a signed remote attestation. No
pull, rebuild, provider access, credential handling or promotion is performed.
"""
from __future__ import annotations

import os
import re
import stat
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_contract import parse_json
from opencode_pipeline.v2_docker import Docker
from opencode_pipeline.v2_image_lock import ROLES, load_lock, policy_key, sha
from opencode_pipeline.v2_staging import scanner_identity
from scripts import v2_actions_prepare as prep
from scripts import v2_install as install
from scripts.v2_ecc_evidence import import_proof

ERRORS = frozenset({
    'qualification-directory', 'qualification-directory-private', 'qualification-source-directory',
    'qualification-file', 'qualification-object', 'qualification-summary-pin', 'qualification-source-or-status',
    'qualification-evidence-inventory', 'qualification-evidence-digest', 'qualification-lock',
    'qualification-registry', 'qualification-image-evidence', 'qualification-cross-evidence',
    'qualification-local-image', 'qualification-malformed-evidence', 'qualification-source-dirty', 'image-lock-invalid',
    'image-lock-content', 'image-role-unqualified', 'image-evidence-changed', 'image-evidence-mismatch',
})
EVIDENCE_FILES = frozenset(('agent-image.lock.json', 'seccomp.json', 'build.json', 'prepared.json',
                            'registry.json', 'provider.json', 'ecc-joint-evidence.zip', 'ecc-source.zip',
                            'agent-image.json', 'helper-image.json', 'test-image.json',
                            'gateway-image.json', 'proxy-image.json'))


@dataclass(frozen=True)
class Qualification:
    directory: Path
    summary_sha256: str

    def arguments(self) -> list[str]:
        return ['--qualification-dir', str(self.directory), '--qualification-sha256', self.summary_sha256]


@dataclass(frozen=True)
class Runtime:
    images: dict[str, str]
    seccomp: Path
    scanner: Path
    scanner_sha256: str
    ecc_source: Path
    identity: dict[str, Any]


def private_directory(path: Path) -> None:
    if path.resolve() != path or not path.is_dir():
        raise ValueError('qualification-directory')
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('qualification-directory-private')


def private_file(path: Path) -> None:
    info = path.lstat()
    if (path.resolve() != path or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or not 0 < info.st_size <= 64 * 1024**2):
        raise ValueError('qualification-file')


def obj(path: Path) -> dict[str, Any]:
    private_file(path)
    row = parse_json(path.read_bytes())
    if not isinstance(row, dict):
        raise ValueError('qualification-object')
    return row


def load(spec: Qualification, docker: Docker) -> Runtime:
    """Require the exact current tree, all recorded evidence and local Docker IDs."""
    try:
        return _load(spec, docker)
    except (KeyError, TypeError, AttributeError, zipfile.BadZipFile):
        raise ValueError('qualification-malformed-evidence') from None


def _load(spec: Qualification, docker: Docker) -> Runtime:
    root = spec.directory
    resources = root / 'resources'
    private_directory(root)
    private_directory(resources)
    if root == install.ROOT or install.ROOT in root.parents:
        raise ValueError('qualification-source-directory')
    summary_path = root / 'summary.json'
    summary = obj(summary_path)
    if not re.fullmatch('[a-f0-9]{64}', spec.summary_sha256) or sha(summary_path) != spec.summary_sha256:
        raise ValueError('qualification-summary-pin')
    install.clean_commit()
    if install.git('status', '--porcelain', '--untracked-files=all'):
        raise ValueError('qualification-source-dirty')
    source = summary.get('source')
    policy = policy_key()
    if (summary.get('schema') != 'v2-final-resource-qualification/1'
            or summary.get('scope') != 'synthetic-resource-qualification'
            or summary.get('status') != 'PASS_SYNTHETIC'
            or summary.get('profile') not in ('python-unittest', 'node')
            or summary.get('pilot_only') is not True
            or any(summary.get(k) is not False for k in ('production_ready', 'provider_called', 'published',
                                                        'full_native_live_qualified'))
            or not isinstance(source, dict) or source.get('tree') != install.git('rev-parse', 'HEAD^{tree}')
            or source.get('policy_key') != policy):
        raise ValueError('qualification-source-or-status')
    inventory = summary.get('evidence_sha256')
    if not isinstance(inventory, dict) or set(inventory) != EVIDENCE_FILES:
        raise ValueError('qualification-evidence-inventory')
    for name in EVIDENCE_FILES:
        path = resources / name
        private_file(path)
        if sha(path) != inventory[name]:
            raise ValueError('qualification-evidence-digest')
    scanner = resources / 'gitleaks'
    private_file(scanner)
    historical, _, _ = prep.historical()
    scanner_sha = historical['scanner_sha256']
    scanner_identity(scanner, scanner_sha)
    seccomp = resources / 'seccomp.json'
    lock = load_lock(resources / 'agent-image.lock.json', seccomp, scanner, scanner_sha)
    if lock['content_key'] != summary.get('lock') or lock['policy_key'] != policy:
        raise ValueError('qualification-lock')
    build = obj(resources / 'build.json')
    prepared = obj(resources / 'prepared.json')
    registry = obj(resources / 'registry.json')
    roles = set(ROLES) | {'proxy'}
    images: dict[str, str] = {}
    if set(registry) != roles:
        raise ValueError('qualification-registry')
    for role in sorted(roles):
        image = registry[role]
        proof = obj(resources / (role + '-image.json'))
        if (not isinstance(image, str) or not re.fullmatch('sha256:[a-f0-9]{64}', image)
                or (role in ROLES and image != lock['images'][role]['image_id'])
                or proof.get('image') != image or proof.get('review', {}).get('unresolved') != 0
                or proof.get('smoke', {}).get('status') != 'PASS'):
            raise ValueError('qualification-image-evidence')
        images[role] = image
    ecc = resources / 'ecc-joint-evidence.zip'
    ecc_source = resources / 'ecc-source.zip'
    catalog = summary.get('ecc_catalog_tests', {})
    if (build.get('schema') != 'v2-actions-derived-build/1' or build.get('source_policy') != policy
            or lock.get('build_sha256') != inventory['build.json']
            or any(build.get('images', {}).get(role) != image for role, image in images.items())
            or prepared.get('status') != 'PASS' or prepared.get('lock') != lock['content_key']
            or prepared.get('production_ready') is not False or prepared.get('provider_called') is not False
            or prepared.get('ecc_evidence_sha256') != inventory['ecc-joint-evidence.zip']
            or prepared.get('proxy_report_sha256') != inventory['proxy-image.json']
            or summary.get('native_packaged_smoke', {}).get('status') != 'PASS_R105_PACKAGED_OFFLINE'
            or catalog.get('status') != 'PASS' or catalog.get('tests') != 5
            or catalog.get('source_sha256') != inventory['ecc-source.zip']):
        raise ValueError('qualification-cross-evidence')
    with tempfile.TemporaryDirectory(prefix='v2-qualified-ecc-') as temp:
        import_proof(ecc, inventory['ecc-joint-evidence.zip'], lock, Path(temp))
    for image in images.values():
        if install.image_id(docker, image) != image:
            raise ValueError('qualification-local-image')
    return Runtime(images, seccomp, scanner, scanner_sha, ecc_source,
                   {'summary_sha256': spec.summary_sha256, 'lock': lock['content_key'],
                    'policy_key': policy, 'images': images})
