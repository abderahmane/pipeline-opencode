"""Bounded differential evidence for a read-only scope review.

A model verdict is a supplementary review, not a proof of semantic equivalence.
The host binds it to complete changed-file bytes and refuses incomplete evidence.
"""
from __future__ import annotations

import hashlib
import json
import re

from .v2_output_guard import validate_archive
from .v2_new_files import is_test_addition

MAX_SCOPE_BYTES = 24000

PRESERVE_BEHAVIOR = (
    'Preserve existing externally observable behavior unless the issue explicitly authorizes changing it. '
    'This includes HTTP status/body, accepted and rejected inputs, side effects, errors and public APIs. '
    'A shared helper, refactor, or an advisory finding does not authorize changing an unrelated operation. '
    'Do not silently tighten or relax validation on an existing endpoint. Preserve frozen tests. '
    'When a requirement conflicts with this boundary, report the conflict rather than expanding scope.'
)


def file_inventory(baseline: dict, final: dict) -> dict:
    """Derive paths from checked manifests, not a plan or model narrative."""
    before, after = baseline['manifest'], final['manifest']
    old_modes, new_modes = baseline['modes'], final['modes']
    if set(before) != set(old_modes) or set(after) != set(new_modes):
        raise ValueError('scope-inventory-modes')
    added = sorted(set(after) - set(before))
    modified = sorted(p for p in set(before) & set(after)
                      if before[p] != after[p] or old_modes[p] != new_modes[p])
    return {'added': added, 'modified': modified, 'removed': sorted(set(before)-set(after)),
            'added_tests': [p for p in added if is_test_addition(p)]}


def differential(baseline: bytes, candidate: bytes, task: str, criteria: list[str]) -> tuple[str, dict]:
    """No truncated diff or binary change can produce a positive scope gate.

    Full changed files (including new tests) are supplied with original bytes
    and candidate bytes; unchanged files remain readable in the candidate.
    JSON escaping preserves exact line endings, even without a final newline.
    """
    old = {e.name: e for e in validate_archive(baseline) if e.data is not None}
    new = {e.name: e for e in validate_archive(candidate) if e.data is not None}
    paths = sorted(p for p in set(old) | set(new) if old.get(p) != new.get(p))
    if not paths or set(old)-set(new):
        raise ValueError('scope-evidence-unavailable')
    changes = []
    for path in paths:
        a, b = old.get(path), new[path]
        before = a.data if a else b''
        after = b.data
        if b'\0' in before or b'\0' in after or len(before)+len(after)>MAX_SCOPE_BYTES:
            raise ValueError('scope-evidence-unavailable')
        try:
            left, right = before.decode('utf-8'), after.decode('utf-8')
        except UnicodeError as exc:
            raise ValueError('scope-evidence-unavailable') from exc
        # Full changed files are intentional; a truncated or partial hunk can
        # conceal changes to a public contract or to a shared helper.
        changes.append({'path':path,'before':left if a else None,'after':right,
                        'before_mode':a.mode if a else None,'after_mode':b.mode})
    evidence = json.dumps({'task':task,'criteria':criteria,'changed_files':changes},ensure_ascii=False)
    if len(evidence.encode())>MAX_SCOPE_BYTES:
        raise ValueError('scope-evidence-unavailable')
    binding = {'baseline_sha256':hashlib.sha256(baseline).hexdigest(),
               'candidate_sha256':hashlib.sha256(candidate).hexdigest(),
               'scope_evidence_sha256':hashlib.sha256(evidence.encode()).hexdigest()}
    return evidence, binding


def verdict(text: str) -> tuple[str,str]:
    # A missing, contradictory or malformed verdict is not a PASS. No model
    # prose can bypass the host decision. Evidence must be a separate line.
    verdict_lines = [line.strip() for line in text.splitlines()
                     if re.match(r'(?i)^\s*(?:\*\*)?SCOPE_VERDICT\b',line)]
    proof_lines = [line.strip() for line in text.splitlines()
                   if re.match(r'(?i)^\s*(?:\*\*)?SCOPE_EVIDENCE\b',line)]
    if len(verdict_lines)!=1 or len(proof_lines)!=1:
        return 'UNVERIFIABLE',''
    match = re.fullmatch(r'(?i)(?:\*\*)?SCOPE_VERDICT[ \t]*:[ \t]*(PASS|FAIL|UNVERIFIABLE)(?:\*\*)?',verdict_lines[0])
    proof = re.fullmatch(r'(?i)(?:\*\*)?SCOPE_EVIDENCE[ \t]*:[ \t]*(.+)',proof_lines[0])
    if not match or not proof or not 12<=len(proof[1].strip())<=2000:
        return 'UNVERIFIABLE',''
    value=match[1].upper()
    # The native ECC code-review command may also emit its ordinary verdict.
    ordinary=re.findall(r'(?im)^[ \t]*(?:\*\*)?VERDICT[ \t]*:[ \t]*(PASS|FAIL)[ \t]*(?:\*\*)?[ \t]*$',text)
    if ordinary and (len(set(x.upper() for x in ordinary))!=1 or (value=='PASS' and ordinary[0].upper()!='PASS')):
        return 'UNVERIFIABLE',''
    return value,proof[1].strip()
