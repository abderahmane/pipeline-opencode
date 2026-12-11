"""Operator-selected local worktree staging check, never a runtime admission.

The exact scanned archive is discarded; only a digest and counts are written.
No repository code is executed and no production integration is performed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_staging import prepare_worktree
from scripts.v2_campaign_resume import write_json
from scripts.v2_offline_qualification import CREDENTIALS


def preflight(root: Path, scanner: Path, scanner_sha256: str) -> dict[str, Any]:
    archive, evidence = prepare_worktree(root, scanner, scanner_sha256)
    scan = evidence.get('content_scan', {})
    staging = evidence.get('staging', {})
    ready = (archive is not None and evidence.get('status') == 'PASS'
             and evidence.get('staging_ready') is True and scan.get('status') == 'PASS'
             and hashlib.sha256(archive).hexdigest() == scan.get('archive_sha256'))
    return {'schema': 'v2-selected-worktree-preflight/1',
            'status': 'PASS' if ready else 'VIOLATION' if evidence.get('status') == 'VIOLATION' else 'INCONCLUSIVE',
            'archive_sha256': scan.get('archive_sha256'), 'scanner_sha256': scanner_sha256,
            'submitted_files': scan.get('submitted_files'), 'excluded_count': staging.get('excluded_count'),
            'finding_count': scan.get('finding_count'), 'staging_ready': ready, 'archive_retained': False,
            'runtime_executed': False, 'admission_ok': False, 'qualified': False, 'production_ready': False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worktree', type=Path, required=True)
    parser.add_argument('--scanner', type=Path, required=True)
    parser.add_argument('--scanner-sha256', required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--authorize-local-scan', action='store_true')
    args = parser.parse_args()
    if not args.authorize_local_scan or any(os.getenv(k) for k in CREDENTIALS):
        parser.error('local scan authorization and credential-free environment required')
    root = args.worktree.absolute()
    out = args.out.resolve()
    if out == root or root in out.parents:
        parser.error('evidence must be outside selected worktree')
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    report = preflight(root, args.scanner, args.scanner_sha256)
    write_json(out/'report.json', report)
    print(json.dumps(report))
    return int(report['status'] != 'PASS')


if __name__ == '__main__':
    raise SystemExit(main())
