"""Conservative whole-gate reuse for a trusted operator, not an attestation.

A changed source, environment, scanner or image input invalidates the cache.
Never reuse a failed/incomplete gate or a receipt with changed evidence.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from .v2_image_lock import sha


def read_prior(root: Path) -> dict[str, Any]:
    if root.resolve() != root or not root.is_dir():
        raise ValueError('cache-root')
    evidence = json.loads((root / 'SHA256SUMS.json').read_text())
    if not isinstance(evidence, dict) or 'validation.json' not in evidence:
        raise ValueError('cache-evidence-inventory')
    for name, expected in evidence.items():
        p = root / name
        if Path(name).is_absolute() or '..' in Path(name).parts or p.resolve() != p or sha(p) != expected:
            raise ValueError('cache-evidence-changed')
    report = json.loads((root / 'validation.json').read_text())
    if (report.get('schema') != 'r10-validation/1' or report.get('source_unchanged') is not True
            or report.get('qualified') is not False or report.get('production_ready') is not False):
        raise ValueError('cache-report')
    return dict(report)


def reusable(prior: dict[str, Any], gate: str, key: str) -> dict[str, Any] | None:
    row = prior.get('gates', {}).get(gate)
    if not isinstance(row, dict) or row.get('status') != 'PASS' or row.get('cache_key') != key:
        return None
    return dict(row) | {'cached': True}


def copy_lock(prior: Path, target: Path) -> None:
    for name in ('agent-image.lock.json', 'agent-image.json', 'helper-image.json', 'test-image.json', 'gateway-image.json'):
        src = prior / name
        sha(src)
        if (target / name).exists():
            raise ValueError('cache-destination-exists')
        shutil.copyfile(src, target / name)
