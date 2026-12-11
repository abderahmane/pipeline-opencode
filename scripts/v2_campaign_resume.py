"""Local, content-bound checkpoints for preliminary V2 qualification.

Receipts detect accidental corruption, not malicious modification by the host.
A different source, daemon or profile requires a new campaign. No promotion.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, cast

from benchmarks.qualification_readiness import content_manifest

LABEL = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9-]{0,95}\Z')
STATUSES = {'PASS', 'VIOLATION', 'INCONCLUSIVE'}


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def campaign_identity(root: Path, image: str, seccomp: str, daemon: dict[str, Any]) -> dict[str, str]:
    fields = ('ID', 'ServerVersion', 'OSType', 'Architecture', 'KernelVersion', 'CgroupVersion', 'OperatingSystem')
    if any(not isinstance(daemon.get(k), str) or not daemon[k] for k in fields):
        raise ValueError('daemon-identity-unavailable')
    return {'source_sha256': content_manifest(root), 'image': image,
            'seccomp_sha256': seccomp, 'daemon_sha256': digest({k: daemon[k] for k in fields})}


def write_json(path: Path, value: Any) -> None:
    """Atomic file replacement in a private, host-controlled directory."""
    temp = path.with_name(path.name + '.tmp')
    if temp.is_symlink() or path.is_symlink():
        raise ValueError('checkpoint-link')
    with temp.open('w', encoding='utf-8') as stream:
        json.dump(value, stream, sort_keys=True, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)


def inventory(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for p in sorted(root.rglob('*')):
        info = p.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('checkpoint-special-file')
        if p == root / 'receipt.json':
            continue
        with p.open('rb') as stream:
            files[p.relative_to(root).as_posix()] = hashlib.file_digest(stream, 'sha256').hexdigest()
    return files


class Checkpoints:
    """One writer per campaign. Preserve every failed/interrupted attempt."""

    def __init__(self, root: Path, identity: dict[str, str], *, resume: bool):
        self.root, self.identity = root, identity
        if root.is_symlink() or not root.is_dir() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
            raise ValueError('campaign-directory-not-private')
        lock = root / '.campaign.lock'
        if lock.is_symlink():
            raise ValueError('campaign-lock-link')
        self.lock = lock.open('a+')
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path = root / 'identity.json'
            if resume:
                if path.is_symlink() or json.loads(path.read_text()) != identity:
                    raise ValueError('campaign-identity-changed')
            else:
                if path.exists():
                    raise ValueError('campaign-already-exists')
                write_json(path, identity)
            self.steps = root / 'steps'
            self.steps.mkdir(mode=0o700, exist_ok=resume)
            if self.steps.is_symlink():
                raise ValueError('campaign-steps-link')
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self.lock.close()

    def __enter__(self) -> Checkpoints:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def attempts(self, label: str) -> list[Path]:
        if not LABEL.fullmatch(label):
            raise ValueError('invalid-step-label')
        folder = self.steps / label
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink():
            raise ValueError('step-link')
        items = sorted(folder.iterdir())
        if any(p.is_symlink() or not p.is_dir() or p.name != f'{i:06d}' for i, p in enumerate(items, 1)):
            raise ValueError('attempt-inventory')
        return items

    def read(self, label: str, attempt: Path) -> dict[str, Any] | None:
        path = attempt / 'receipt.json'
        if not path.exists() and not path.is_symlink():
            return None
        if path.is_symlink():
            raise ValueError('receipt-link')
        data = json.loads(path.read_text())
        if (not isinstance(data, dict) or set(data) != {'key', 'files', 'result', 'payload_sha256'}
                or data.get('payload_sha256') != digest({k: v for k, v in data.items() if k != 'payload_sha256'})
                or data.get('key') != digest([self.identity, label])
                or data.get('files') != inventory(attempt) or not isinstance(data.get('result'), dict)
                or data['result'].get('status') not in STATUSES):
            raise ValueError('checkpoint-invalid')
        return cast(dict[str, Any], data['result'])

    def select(self, label: str) -> tuple[dict[str, Any] | None, Path | None]:
        attempts = self.attempts(label)
        records = [self.read(label, attempt) for attempt in attempts]
        for attempt, record in zip(attempts, records, strict=True):
            if record is None:
                # An interrupted execution may have written its final report
                # before the receipt. Do not bury a recorded violation.
                for path in attempt.rglob('report.json'):
                    if path.is_symlink():
                        raise ValueError('interrupted-report-link')
                    try:
                        value = json.loads(path.read_text())
                    except (ValueError, OSError):
                        continue
                    cases = value.get('cases', []) if isinstance(value, dict) else []
                    if isinstance(value, dict) and (value.get('status') == 'VIOLATION'
                            or (isinstance(cases, list) and any(isinstance(r, dict) and r.get('status') == 'VIOLATION'
                                                               for r in cases))):
                        raise ValueError('interrupted-violation-review-required')
        # Never silently retry a demonstrated violation. A corrected campaign
        # needs a new source identity and evidence directory.
        for record in records:
            if record is not None and record['status'] == 'VIOLATION':
                return record, None
        for record in records:
            if record is not None and record['status'] == 'PASS':
                return record, None
        new = self.steps / label / f'{len(attempts)+1:06d}'
        new.mkdir(mode=0o700)
        return None, new

    def commit(self, label: str, attempt: Path, result: dict[str, Any]) -> None:
        if result.get('status') not in STATUSES or attempt.parent != self.steps / label:
            raise ValueError('invalid-step-result')
        if (attempt / 'receipt.json').exists():
            raise ValueError('receipt-already-exists')
        payload = {'key': digest([self.identity, label]), 'files': inventory(attempt), 'result': result}
        write_json(attempt / 'receipt.json', {**payload, 'payload_sha256': digest(payload)})
