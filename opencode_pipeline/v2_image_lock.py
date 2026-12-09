"""R10: content-bound, fail-closed local image admission (trusted host).

No promotion or provider grant. All roles are separately scanned and pinned.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .v2_confinement import DIGEST, seccomp_digest
from .v2_contract import parse_json
from .v2_staging import scanner_identity

ROLES = ('agent', 'helper', 'test', 'gateway')
HEX = re.compile('[a-f0-9]{64}')
ROOT = Path(__file__).resolve().parents[1]


def sha(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError('not-regular-file')
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def policy_key(root: Path = ROOT) -> str:
    # Only build inputs: reviews and host-only fixes must not force a rebuild.
    # Review and source identities are bound independently by lock/validation.
    from scripts.v2_prepare_agent import GATEWAY_SOURCES

    paths = [root / name for name in ('Dockerfile.agent-v2', 'docker/npm-tools-v2/package-lock.json', 'scripts/v2_prepare_agent.py')]
    paths.extend(root / folder / name for folder, names in GATEWAY_SOURCES for name in names)
    return digest({p.relative_to(root).as_posix(): sha(p) for p in paths})


def review_scan(report: dict[str, Any], review: dict[str, Any]) -> dict[str, Any]:
    """Exact finding identity; reject stale, duplicate or malformed review entries.

    No path-wide, rule-wide, or binary-wide exceptions. Sensitive names use a
    separate identity containing the layer and exact entry metadata/content.
    """
    if report.get('diagnostics_complete') is not True or report.get('error') or report.get('status') not in ('PASS', 'VIOLATION', 'INCONCLUSIVE'):
        raise ValueError('incomplete-image-scan')
    if review.get('schema') != 'r10-image-review/1' or not isinstance(review.get('entries'), list):
        raise ValueError('review-schema')
    observed: dict[str, dict[str, Any]] = {}
    automatic = 0
    config = report['config_scan']
    for layer, scan in [('config', config), *((r['diff_id'], r['scan']) for r in report['layers'])]:
        fps = scan.get('fingerprints', [])
        if len(fps) != scan['finding_count'] or scan['status'] not in ('PASS', 'VIOLATION'):
            raise ValueError('finding-inventory')
        for f in fps:
            item = {'kind': 'finding', 'layer': layer, 'path': f.get('path', '<config>'),
                    **{k: f[k] for k in ('rule', 'line', 'file_sha256', 'value_sha256')}}
            if not all(HEX.fullmatch(item[k]) for k in ('file_sha256', 'value_sha256')):
                raise ValueError('finding-digest')
            # Repeated identical detections are still counted separately.
            key = digest(item)
            if key in observed:
                raise ValueError('duplicate-finding')
            observed[key] = item
        for e in scan.get('sensitive_entries', []):
            item = {'kind': 'sensitive-name', 'layer': layer, 'path': e['path'], 'entry_sha256': e['entry_sha256']}
            if e.get('public_certificate') is True:
                automatic += 1
            else:
                key = digest(item)
                if key in observed:
                    raise ValueError('duplicate-sensitive-entry')
                observed[key] = item
    if sum(len(r['scan'].get('sensitive_entries', [])) for r in report['layers']) != report['sensitive_names']:
        raise ValueError('sensitive-inventory')
    accepted: set[str] = set()
    for entry in review['entries']:
        if entry.get('image') != report['image']:
            continue
        key = entry.get('identity')
        if (not isinstance(key, str) or key not in observed or key in accepted
                or entry.get('status') not in ('NOT_A_SECRET', 'PUBLIC_VERIFIED')
                or any(not isinstance(entry.get(k), str) or not entry[k].strip() for k in ('reviewer', 'date', 'reason', 'reference'))):
            raise ValueError('invalid-or-stale-review')
        if entry['status'] == 'PUBLIC_VERIFIED' and not entry['reference'].startswith('https://'):
            raise ValueError('public-reference-required')
        if entry['status'] == 'NOT_A_SECRET' and entry['reason'] not in ('documentation-example', 'type-definition', 'test-vector', 'public-binary-data', 'public-certificate-link', 'empty-configuration'):
            raise ValueError('review-reason')
        accepted.add(key)
    remaining = [{'identity': k, **v} for k, v in observed.items() if k not in accepted]
    return {'status': 'PASS' if not remaining else 'FAIL', 'resolved': len(accepted) + automatic,
            'unresolved': len(remaining), 'remaining': remaining, 'automatic_public_certificates': automatic}


def load_lock(path: Path, seccomp: Path, scanner: Path, scanner_sha: str, *, root: Path = ROOT) -> dict[str, Any]:
    scanner_identity(scanner, scanner_sha)
    lock = parse_json(path.read_bytes())
    if (not isinstance(lock, dict) or lock.get('schema') != 'r10-image-lock/1'
            or lock.get('status') != 'QUALIFIED' or lock.get('policy_key') != policy_key(root)
            or lock.get('seccomp_sha256') != seccomp_digest(parse_json(seccomp.read_bytes()))
            or lock.get('scanner_sha256') != scanner_sha or lock.get('review_sha256') != sha(root / 'docs/v2/q1-review.json')
            or set(lock.get('images', {})) != set(ROLES)):
        raise ValueError('image-lock-invalid')
    if lock.get('content_key') != digest({k: v for k, v in lock.items() if k != 'content_key'}):
        raise ValueError('image-lock-content')
    for role in ROLES:
        row = lock['images'][role]
        if (not DIGEST.fullmatch(row.get('image_id', '')) or row.get('unresolved') != 0
                or row.get('status') != 'PASS' or not HEX.fullmatch(row.get('report_sha256', ''))):
            raise ValueError('image-role-unqualified')
        evidence = path.parent / (role + '-image.json')
        if sha(evidence) != row['report_sha256']:
            raise ValueError('image-evidence-changed')
        proof = parse_json(evidence.read_bytes())
        if (proof.get('image') != row['image_id'] or proof.get('review', {}).get('unresolved') != 0
                or proof.get('smoke', {}).get('status') != 'PASS'):
            raise ValueError('image-evidence-mismatch')
    return lock


def runtime_manifest(images: dict, seccomp: Path, scanner_sha: str) -> dict[str, Any]:
    """Runtime identities, not a qualification certificate."""
    row = {'schema': 'v2-runtime-images/1', 'status': 'UNQUALIFIED',
           'images': {r: {'image_id': images[r]} for r in ROLES},
           'seccomp_sha256': seccomp_digest(parse_json(seccomp.read_bytes())),
           'scanner_sha256': scanner_sha}
    return row | {'content_key': digest(row)}


def load_runtime_manifest(path: Path, seccomp: Path, scanner: Path, scanner_sha: str) -> dict[str, Any]:
    """Only for explicitly unqualified execution. Never accepted by load_lock."""
    scanner_identity(scanner, scanner_sha)
    row = parse_json(path.read_bytes())
    if (not isinstance(row, dict) or row.get('schema') != 'v2-runtime-images/1'
            or row.get('status') != 'UNQUALIFIED' or set(row.get('images', {})) != set(ROLES)
            or row.get('scanner_sha256') != scanner_sha
            or row.get('seccomp_sha256') != seccomp_digest(parse_json(seccomp.read_bytes()))
            or any(not isinstance(v, dict) or set(v) != {'image_id'} or not DIGEST.fullmatch(v.get('image_id', ''))
                   for v in row['images'].values())
            or row.get('content_key') != digest({k: v for k, v in row.items() if k != 'content_key'})):
        raise ValueError('runtime-image-manifest-invalid')
    return row
