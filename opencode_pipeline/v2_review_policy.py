"""Host policy for native V2 reviews; never treat model prose as authority.

Severity, disposition and change scope are separate. Unclassified medium
findings stay visible but do not grant permission to modify the baseline.
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass

from . import acceptance, ecc
from .v2_new_files import is_test_addition
from .v2_output_guard import validate_archive
from .v2_test_profiles import protected_edit


REVIEW_PROTOCOL = (
    '\nFor each actual finding use a separate header: [CRITICAL|HIGH|MEDIUM|LOW] '
    '[IN_SCOPE|OUT_OF_SCOPE] [BLOCKING|ADVISORY] followed by path and title. '
    'IN_SCOPE means introduced by the requested change AND correctable within its existing diff; '
    'OUT_OF_SCOPE includes baseline debt, unrelated endpoints, frozen tests and changes requiring '
    'new permissions or dependencies. Describe evidence and proposed fix. Do not mark HIGH or CRITICAL '
    'advisory to bypass the gate. MEDIUM may be advisory. An explicitly blocking MEDIUM must yield FAIL. '
    'Keep the final VERDICT line exactly as requested; do not invent a finding or a test result.'
)

_HEADER = re.compile(r'(?im)^\s*(?:[-*#>]+\s*)*\[(CRITICAL|HIGH|MEDIUM|LOW|BLOCKER|BLOQUANT|ÉLEVÉ|MOYEN)\]\s*\**\s*([^\n]*)')
_HARD = frozenset({'CRITICAL','HIGH','BLOCKER','BLOQUANT','ÉLEVÉ'})


@dataclass(frozen=True)
class ReviewPolicy:
    blocking: bool
    fixable: tuple[str, ...]
    advisory: int
    medium: int
    hard: int


def classify(text: str, kind: str) -> ReviewPolicy:
    verdict = ecc._parse_verdict(text)
    headings = list(_HEADER.finditer(text))
    fixes = []
    hard = medium = advisory = 0
    explicit_blocking = False
    for i, match in enumerate(headings):
        level, header = match.group(1).upper(), match.group(2).upper()
        end = headings[i+1].start() if i+1 < len(headings) else len(text)
        block = text[match.start():end].split('\nVERDICT:',1)[0][:4000]
        scoped = '[IN_SCOPE]' in header and '[OUT_OF_SCOPE]' not in header
        if level in _HARD:
            hard += 1
            if scoped:
                fixes.append(block)
        elif level in ('MEDIUM','MOYEN'):
            medium += 1
            required = '[BLOCKING]' in header
            explicit_blocking |= required
            if scoped and (required or (kind == 'review' and '[ADVISORY]' in header)):
                fixes.append(block)
            if not required:
                advisory += 1
        else:
            advisory += 1
    # A PASS cannot override an explicit nonzero high/critical summary count.
    counts = re.findall(r'(?im)^\s*[-*# ]*(?:CRITICAL|HIGH|CRITIQUES?|ÉLEVÉS?)(?:\s+ISSUES?)?\**\s*:\s*\**\s*(\d+)\b',text)
    hard = max(hard, sum(int(n) for n in counts))
    return ReviewPolicy(verdict == 'FAIL' or bool(hard) or explicit_blocking,
                        tuple(fixes), advisory, medium, hard)


def _files(raw: bytes):
    return {e.name:e for e in validate_archive(raw) if e.data is not None}


def _opcodes(a: list[bytes], b: list[bytes]):
    # Fail closed rather than run an unbounded quadratic diff on huge/repeated files.
    if len(a)*len(b) > 4_000_000:
        raise ValueError('review-correction-scope-too-large')
    return difflib.SequenceMatcher(None,a,b,autojunk=False).get_opcodes()


def check_correction_scope(baseline: bytes, current: bytes, revised: bytes) -> None:
    """Only change existing candidate hunks or add standalone tests.

    This is a conservative line-level boundary, not a proof of semantic
    equivalence. It intentionally refuses an automatic widening of the diff.
    The normal archive, test, secret and frozen-test guards still run afterwards.
    """
    base, old, new = _files(baseline), _files(current), _files(revised)
    if set(old)-set(new):
        raise ValueError('review-correction-out-of-scope')
    for path, entry in new.items():
        before = old.get(path)
        if before == entry:
            continue
        if before is None:
            if not is_test_addition(path) or entry.mode != 0o644:
                raise ValueError('review-correction-out-of-scope')
            continue
        if before.mode != entry.mode or protected_edit(path) or is_test_addition(path):
            raise ValueError('review-correction-out-of-scope')
        original = base.get(path)
        if original is None:
            # New implementation file already admitted by the GREEN candidate.
            continue
        if original.data == before.data or b'\0' in (original.data+before.data+entry.data):
            raise ValueError('review-correction-out-of-scope')
        lines = before.data.splitlines(keepends=True)
        zones = [(j,k) for tag,_,__,j,k in _opcodes(original.data.splitlines(keepends=True),lines) if tag != 'equal']
        for tag,i,j,_,__ in _opcodes(lines,entry.data.splitlines(keepends=True)):
            if tag != 'equal' and not any(lo <= i <= j <= hi for lo,hi in zones):
                raise ValueError('review-correction-out-of-scope')


def normalize(text: str) -> str:
    return ' '.join(''.join(c for c in unicodedata.normalize('NFKD',text.casefold()) if not unicodedata.combining(c)).strip().rstrip('.').split())


def controller_criterion(criterion: acceptance.Criterion, report: dict, rows: list[dict]) -> acceptance.Judgement | None:
    """Only recognize narrow, complete process criteria; other criteria go to ECC."""
    text = normalize(criterion.text)
    if re.fullmatch(r'cycle tdd red\s*(?:→|->|-)\s*green\s*(?:→|->|-)\s*refactor (?:demontre|valide|execute)',text):
        ok = report.get('tdd_status') == 'RED_GREEN_REFACTOR_OBSERVED'
        proof = 'Contrôleur : '+str(report.get('tdd_status','non observé'))
    elif text in ('tous les tests reussissent apres implementation','tous les tests reussissent','tous les tests passent'):
        tests = [r for r in report.get('test_reports',[]) if r.get('kind')=='tests']
        ok = report.get('test_exit')==0 and bool(tests) and tests[-1].get('exit')==0
        proof = 'Contrôleur : dernière suite complète, code de sortie '+str(tests[-1].get('exit') if tests else 'absent')
    elif text in ('revues ecc et agentshield executes','revues ecc et agentshield executees','revues ecc et agentshield avant publication'):
        latest = {r['kind']:r for r in rows if r.get('kind') in ('review','security','shield')}
        ok = all(latest.get(k,{}).get('status')=='COMPLETED' for k in ('review','security','shield'))
        proof = 'Contrôleur : '+', '.join(k+'='+str(latest.get(k,{}).get('status','ABSENT')) for k in ('review','security','shield'))
    else:
        return None
    return acceptance.Judgement(criterion, acceptance.MET if ok else acceptance.UNMET, proof)
