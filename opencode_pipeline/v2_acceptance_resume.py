"""Private host checkpoint for a tested, unpublished candidate blocked at acceptance.

Never treat a checkpoint as a qualification or a publication authorization.
Only a trusted host may create/import one. Revalidate the exact task/base,
re-observe RED, and run the normal test and review gates on a fresh checkout.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, cast

from .v2_local_publication import private_directory
from .v2_new_files import archive_entries, native_candidate_changes
from .v2_output_guard import MAX_ARCHIVE, inspect_export, validate_archive
from .v2_recovery import durable

META = 'acceptance-checkpoint.json'
CANDIDATE = 'acceptance-candidate.tar'
MAX_META = 2 * 1024 * 1024
REASONS = frozenset({'acceptance-baseline-incomplete', 'acceptance-verdict-incomplete',
    'acceptance-process-not-proven', 'acceptance-scope-decision-required',
    'acceptance-findings-unresolved', 'ecc-review-correction-unavailable',
    'acceptance-resume-requires-correction', 'semantic-scope-inconclusive'})
TDD = 'RED_GREEN_REFACTOR_OBSERVED'


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def canonical(row: dict) -> bytes:
    return json.dumps(row, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


def identity(base: str, project: str, target: str, issue: dict[str, Any], commit: str,
             profile: str, allowed: tuple[str, ...], new_files: tuple[str, ...]) -> dict[str, Any]:
    # Status changes and comments modify updated_at; task title/description/author
    # and target identity must remain unchanged. Publication still verifies the
    # complete fresh snapshot, including updated_at, through the usual path.
    return {'gitlab':base, 'project':project, 'target':target,
            'issue_project':issue['project'], 'iid':issue['iid'],
            'task_sha256':sha(canonical({k:issue[k] for k in ('project','iid','author','title','description')})),
            'base_commit':commit,'profile':profile,
            'allowed':sorted(allowed),'new_files':sorted(new_files)}


def read_private(path: Path, limit: int) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or not 0 < info.st_size <= limit):
            raise ValueError('acceptance-checkpoint-file')
        raw = stream.read(limit+1)
        if len(raw) != info.st_size:
            raise ValueError('acceptance-checkpoint-file-size')
        return raw


def eligible(report: dict[str, Any]) -> bool:
    if (report.get('status') != 'BLOCKED' or report.get('reason') not in REASONS
            or report.get('test_exit') != 0 or report.get('tdd_status') != TDD
            or report.get('published') is not False or report.get('commit_after') is not None):
        return False
    if report.get('reason') == 'ecc-review-correction-unavailable':
        return any(r.get('kind')=='acceptance_controller' and r.get('status')=='FAIL'
                   for r in report.get('review_reports',[]))
    return True


def frozen_snapshot(baseline_raw: bytes, raw: bytes, frozen: object, profile: str) -> bytes:
    from .v2_output_guard import file_modes, manifest
    from .v2_tdd import test_only
    baseline = validate_archive(baseline_raw)
    entries = validate_archive(raw)
    original_manifest = manifest(baseline)
    original_modes = file_modes(baseline)
    original = {'manifest': original_manifest, 'modes': original_modes}
    guard = inspect_export(raw, original_manifest, baseline_modes=original_modes)
    native_candidate_changes(guard, original_manifest, original_modes, profile=profile)
    if (not isinstance(frozen,dict) or not frozen or any(
            not isinstance(k,str) or not isinstance(v,str) or not re.fullmatch(r'[a-f0-9]{64}',v)
            or cast(dict[str, str], guard['manifest']).get(k)!=v for k,v in frozen.items())):
        raise ValueError('acceptance-checkpoint-frozen-tests')
    snapshot = archive_entries(baseline + tuple(e for e in entries if e.name in frozen and e.data is not None))
    if test_only(snapshot, original, profile) != frozen:
        raise ValueError('acceptance-checkpoint-red-tree')
    return snapshot


def save(root: Path, report: dict[str, Any], binding: dict[str, Any], runtime_unqualified: bool) -> bool:
    if not eligible(report):
        return False
    private_directory(root)
    raw = read_private(root/CANDIDATE, MAX_ARCHIVE)
    baseline = read_private(root/'baseline.tar',MAX_ARCHIVE)
    # Bind the actual tested export, not a later attempted correction.
    attempts = report.get('attempts',[])
    if not attempts or attempts[-1].get('exit')!=0 or attempts[-1].get('export_sha256')!=sha(raw):
        raise ValueError('acceptance-checkpoint-tested-export')
    frozen = report.get('tdd_frozen_tests')
    frozen_snapshot(baseline,raw,frozen,binding['profile'])
    row = {'schema':'v2-acceptance-checkpoint/1','binding':binding,
           'baseline_sha256':sha(baseline),'candidate_sha256':sha(raw),
           'frozen':frozen,'tdd_status':TDD,'runtime_unqualified':runtime_unqualified,
           'reason':report['reason']}
    durable(root/META,canonical(row))
    return True


def load(root: Path, binding: dict[str, Any], baseline_raw: bytes, runtime_unqualified: bool) -> tuple[bytes, dict[str, str], bytes]:
    private_directory(root)
    row = json.loads(read_private(root/META,MAX_META))
    raw = read_private(root/CANDIDATE,MAX_ARCHIVE)
    if (not isinstance(row,dict) or row.get('schema')!='v2-acceptance-checkpoint/1'
            or row.get('binding')!=binding or row.get('reason') not in REASONS
            or row.get('tdd_status')!=TDD or type(row.get('runtime_unqualified')) is not bool
            or (runtime_unqualified and not row['runtime_unqualified'])
            or row.get('baseline_sha256')!=sha(baseline_raw)
            or row.get('candidate_sha256')!=sha(raw)):
        raise ValueError('acceptance-checkpoint-binding')
    frozen = row.get('frozen')
    red_snapshot = frozen_snapshot(baseline_raw,raw,frozen,binding['profile'])
    return raw, cast(dict[str, str], frozen), red_snapshot
