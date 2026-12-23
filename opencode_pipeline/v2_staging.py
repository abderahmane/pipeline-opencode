"""Offline V2 admission preparation; no agent launch or Git integration.

Scan the exact packed bytes, not a second traversal of the worktree. The
scanner is a trusted host executable pinned by digest; scanner failure blocks.
A clean scan is evidence of coverage by that scanner, not proof of no secrets.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from opencode_pipeline.operational_limits import setting

from .v2_output_guard import validate_archive
from .v2_worktree_guard import pack_tree

MAX_SCAN_FILE = setting('v2_staging.max_scan_file', 8 * 1024 * 1024)


def scanner_identity(scanner: Path, expected: str) -> str:
    if not re.fullmatch(r'[a-f0-9]{64}', expected) or not scanner.is_absolute() or scanner.resolve() != scanner:
        raise ValueError('scanner-identity')
    info = scanner.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or not os.access(scanner, os.X_OK):
        raise ValueError('scanner-untrusted-mode')
    with scanner.open('rb') as stream:
        actual = hashlib.file_digest(stream, 'sha256').hexdigest()
    if actual != expected:
        raise ValueError('scanner-digest-mismatch')
    return actual


def scan_blobs(work: Path, blobs: Path, scanner: Path, expected_sha256: str, count: int, *,
               fingerprint: bool = False) -> dict[str, Any]:
    """Scan a host-owned neutral directory; never return finding contents."""
    scanner_identity(scanner, expected_sha256)
    config = work / 'gitleaks.toml'
    config.write_text('[extend]\nuseDefault = true\n')
    output = work / 'report.json'
    env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': str(work), 'LANG': 'C', 'LC_ALL': 'C'}
    command = [str(scanner), 'dir', '--no-banner', '--redact=0' if fingerprint else '--redact', '--log-level', 'error',
               '--config', str(config), '--ignore-gitleaks-allow', '--report-format', 'json',
               '--report-path', str(output), '--exit-code', '3', '--max-target-megabytes', '0', str(blobs)]
    result = subprocess.run(command, cwd=work, env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=120, check=False)
    scanner_identity(scanner, expected_sha256)
    try:
        if output.is_symlink() or not output.is_file() or output.stat().st_size > 8 * 1024 * 1024:
            raise ValueError('scanner-report-missing-or-invalid')
        findings = json.loads(output.read_text())
    finally:
        output.unlink(missing_ok=True)
    if not isinstance(findings, list) or not all(isinstance(f, dict) for f in findings):
        raise ValueError('scanner-report-shape')
    report: dict[str, Any] = {'scanner_sha256': expected_sha256, 'submitted_files': count, 'finding_count': len(findings)}
    if result.returncode == 0 and not findings:
        report['status'] = 'PASS'
    elif result.returncode == 3 and findings:
        report['status'] = 'VIOLATION'
    else:
        raise ValueError('scanner-verdict-mismatch')
    if fingerprint:
        rows = []
        for item in findings:
            blob, rule, secret, line = (item.get(k) for k in ('File', 'RuleID', 'Secret', 'StartLine'))
            if (not isinstance(blob, str) or not isinstance(rule, str) or not rule
                    or not isinstance(secret, str) or not secret or type(line) is not int or line < 1):
                raise ValueError('scanner-fingerprint-shape')
            file = Path(blob)
            if not file.is_absolute():
                # Gitleaks may report paths relative to source or cwd.
                if file.parent == Path('.'):
                    file = blobs / file
                else:
                    file = work / file
            if (file.resolve().parent != blobs.resolve() or file.is_symlink()
                    or not file.is_file() or not re.fullmatch(r'b[0-9]{6}|metadata', file.name)):
                raise ValueError('scanner-fingerprint-path')
            with file.open('rb') as stream:
                file_sha = hashlib.file_digest(stream, 'sha256').hexdigest()
            rows.append({'blob': file.name, 'rule': rule, 'line': line,
                         'file_sha256': file_sha, 'value_sha256': hashlib.sha256(secret.encode()).hexdigest()})
        report['fingerprints'] = rows
    return report


def scan_archive(raw: bytes, scanner: Path, expected_sha256: str) -> dict[str, Any]:
    """No report text, paths or secrets are returned. Scan neutral raw blobs."""
    report: dict[str, Any] = {'schema': 'v2-content-scan/1', 'status': 'INCONCLUSIVE',
                              'archive_sha256': hashlib.sha256(raw).hexdigest(),
                              'runtime_confinement_proved': False, 'admission_ok': False}
    try:
        scanner_identity(scanner, expected_sha256)
        entries = validate_archive(raw)
        files = [e.data for e in entries if e.data is not None]
        if any(len(data) > MAX_SCAN_FILE for data in files):
            raise ValueError('unscannable-file-size')
        with tempfile.TemporaryDirectory(prefix='v2-blob-scan-') as tmp:
            work = Path(tmp)
            blobs = work / 'blobs'
            blobs.mkdir(mode=0o700)
            for n, data in enumerate(files):
                (blobs / f'b{n:06d}').write_bytes(data)
            report.update(scan_blobs(work, blobs, scanner, expected_sha256, len(files)))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        report['error'] = type(exc).__name__
    return report


def prepare_worktree(root: Path, scanner: Path, expected_sha256: str) -> tuple[bytes | None, dict[str, Any]]:
    """Only return the exact archive scanned successfully. Never grant runtime admission."""
    report: dict[str, Any] = {'schema': 'v2-run-staging/1', 'status': 'INCONCLUSIVE',
                              'admission_ok': False, 'qualified': False,
                              'production_ready': False, 'runtime_confinement_proved': False}
    try:
        raw, staging = pack_tree(root)
        scan = scan_archive(raw, scanner, expected_sha256)
        report.update(staging=staging, content_scan=scan, status=scan['status'])
        if scan['status'] == 'PASS':
            report['staging_ready'] = True
            return raw, report
    except (ValueError, OSError, RuntimeError) as exc:
        report['error'] = type(exc).__name__
    report['staging_ready'] = False
    return None, report
