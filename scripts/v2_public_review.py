"""Operator reviews of exact public npm bytes, never path/rule-wide exemptions."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tarfile
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_image_lock import digest
from opencode_pipeline.v2_output_guard import MAX_ENTRIES, MAX_FILE
from scripts.v2_actions_node_deps import MAX_TARBALL, MAX_TOTAL, packages

REGISTRY = Path(__file__).resolve().parents[1] / 'config/v2-direct/public-content-review.json'
PIN_REGISTRY = REGISTRY.with_name('public-fingerprint-review.json')
FIELDS = frozenset({'path', 'rule', 'line', 'file_sha256', 'value_sha256', 'package_integrity',
                    'reviewer', 'date', 'reason', 'reference'})
HEX = re.compile(r'[a-f0-9]{64}')


def load_reviews(path: Path = REGISTRY) -> list[dict[str, Any]]:
    row = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(row, dict) or set(row) != {'schema', 'entries'} or row['schema'] != 'v2-public-npm-review/1' or not isinstance(row['entries'], list):
        raise ValueError('public-review-schema')
    entries = row['entries']
    unique = set()
    for e in entries:
        if (not isinstance(e, dict) or set(e) != FIELDS
                or not all(isinstance(e[k], str) and e[k].strip() for k in FIELDS - {'line'})
                or not e['path'].startswith('node_modules/') or '..' in e['path'].split('/')
                or e['rule'] != 'generic-api-key' or type(e['line']) is not int or e['line'] < 1
                or not HEX.fullmatch(e['file_sha256']) or not HEX.fullmatch(e['value_sha256'])
                or not re.fullmatch(r'sha512-[A-Za-z0-9+/]{86}==', e['package_integrity'])
                or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', e['date'])
                or not e['reference'].startswith('https://')):
            raise ValueError('public-review-entry')
        key = tuple(e[k] for k in ('path', 'rule', 'line', 'file_sha256', 'value_sha256', 'package_integrity'))
        if key in unique:
            raise ValueError('public-review-duplicate')
        unique.add(key)
    return entries


def package_content(context: Path, finding: dict[str, Any]) -> tuple[str, bytes, str] | None:
    """Prove the scanned file is byte-identical to a locked public archive member.

    No extraction, execution, network or credential access; unsupported or
    ambiguous package layouts remain unresolved.
    """
    if not (context / 'package-lock.json').is_file():
        return None
    package = json.loads((context / 'package.json').read_text())
    lock = json.loads((context / 'package-lock.json').read_text())
    refs = packages(package, lock)
    path = finding['path']
    roots = [r for r in lock['packages'] if r and path.startswith(r + '/')]
    if not roots:
        return None
    root = max(roots, key=len)
    item = lock['packages'][root]
    ref = (item['resolved'], item['integrity'])
    archive = context / 'tarballs' / f'{refs.index(ref):06d}.tgz'
    if not archive.is_file() or archive.is_symlink() or archive.stat().st_size > MAX_TARBALL:
        return None
    h = hashlib.sha512()
    with archive.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            h.update(chunk)
    if 'sha512-' + base64.b64encode(h.digest()).decode() != ref[1]:
        return None
    relative = path[len(root) + 1:]
    if not relative or any(part in ('', '.', '..') for part in relative.split('/')):
        return None
    total = count = matches = 0
    roots_seen: set[str] = set()
    content = None
    with tarfile.open(archive, 'r|gz') as stream:
        for m in stream:
            count += 1
            total += m.size
            if count > MAX_ENTRIES or total > MAX_TOTAL:
                return None
            # npm archives can use package/, node/ or another single root.
            # Ambiguous trees and traversal paths remain unproved.
            name = m.name.rstrip('/')
            parts = name.split('/')
            if any(part in ('', '.', '..') for part in parts) or '\\' in name:
                return None
            roots_seen.add(parts[0])
            if len(roots_seen) != 1:
                return None
            if '/'.join(parts[1:]) != relative:
                continue
            matches += 1
            if not m.isfile() or m.size > MAX_FILE or matches != 1:
                return None
            payload = stream.extractfile(m)
            if payload is None:
                return None
            raw = payload.read()
            if hashlib.sha256(raw).hexdigest() == finding['file_sha256']:
                content = raw
    return (ref[1], content, relative) if content is not None and matches == 1 else None


def package_file(context: Path, finding: dict[str, Any]) -> str | None:
    result = package_content(context, finding)
    return result[0] if result is not None else None


def fingerprint_enabled() -> bool:
    value = os.environ.get('V2_PUBLIC_FINGERPRINT_REVIEW', 'true')
    if value not in ('true', 'false'):
        raise ValueError('public-fingerprint-policy')
    return value == 'true'


def public_pin_review(content: bytes, finding: dict, registry: Path = PIN_REGISTRY) -> dict | None:
    # A base64 string or a public label alone is never a proof.
    if not fingerprint_enabled():
        return None
    lines = content.splitlines()
    line = finding['line']
    if not 1 <= line <= len(lines):
        return None
    matched = re.fullmatch(rb'\s*\*?\s*Public key pin(?:g)?-sha256:\s*([A-Za-z0-9+/]{43}=)\s*', lines[line - 1])
    if matched is None:
        return None
    pin = matched.group(1)
    try:
        decoded = base64.b64decode(pin, validate=True)
    except ValueError:
        return None
    if len(decoded) != 32 or base64.b64encode(decoded) != pin:
        return None
    full = hashlib.sha256(pin).hexdigest()
    stripped = hashlib.sha256(pin.rstrip(b'=')).hexdigest()
    if finding['value_sha256'] not in (full, stripped):
        return None
    catalogue = json.loads(registry.read_text(encoding='utf-8'))
    if catalogue.get('schema') != 'v2-public-fingerprint-review/1' or not isinstance(catalogue.get('entries'), list):
        raise ValueError('public-fingerprint-schema')
    hits = [e for e in catalogue['entries'] if e.get('value_sha256') == full]
    if len(hits) != 1:
        return None
    entry = hits[0]
    if not isinstance(entry.get('reference'), str) or not entry['reference'].startswith('https://') or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', entry.get('date', '')):
        raise ValueError('public-fingerprint-entry')
    return {'reviewer': 'published-public-fingerprint', 'date': entry['date'],
            'reason': 'Exact independently documented public SHA-256 key fingerprint, not an API credential',
            'reference': entry['reference']}


def review_locked_public(scan: dict, base: dict, resolution: dict, role: str,
                         context: Path, registry: Path = REGISTRY) -> tuple[list[dict], list[dict]]:
    reviews = load_reviews(registry)
    if role != 'test' or not context.is_dir():
        return [], []
    added = {r['diff_id'] for r in scan['layers']} - {r['diff_id'] for r in base['scan']['layers']}
    approvals, candidates = [], []
    for finding in resolution['remaining']:
        if (finding.get('kind') != 'finding' or finding.get('rule') != 'generic-api-key'
                or finding.get('layer') not in added or not finding.get('path', '').startswith('node_modules/')):
            continue
        try:
            proof = package_content(context, finding)
        except (OSError, ValueError, KeyError, TypeError, tarfile.TarError):
            continue
        if proof is None:
            continue
        integrity, content, _ = proof
        key = {k: finding[k] for k in ('path', 'rule', 'line', 'file_sha256', 'value_sha256')}
        key['package_integrity'] = integrity
        expected = {k: v for k, v in finding.items() if k != 'identity'}
        if digest(expected) != finding['identity']:
            continue
        candidates.append(key)
        hits = [r for r in reviews if all(r[k] == v for k, v in key.items())]
        review = ({k: hits[0][k] for k in ('reviewer', 'date', 'reason', 'reference')}
                  if len(hits) == 1 else public_pin_review(content, finding))
        if review is not None:
            approvals.append({'image': scan['image'], 'identity': finding['identity'], 'status': 'PUBLIC_VERIFIED', **review})
    return approvals, candidates
