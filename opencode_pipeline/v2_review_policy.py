"""Host policy for native V2 reviews; never treat model prose as authority.

Severity, disposition and change scope are separate. Unclassified medium
findings stay visible but do not grant permission to modify the baseline.
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import cast

from . import acceptance, ecc
from .v2_new_files import is_test_addition
from .v2_output_guard import Entry, validate_archive
from .v2_test_profiles import protected_edit

REVIEW_PROTOCOL = (
    '\nFor each actual finding use a separate header: [CRITICAL|HIGH|MEDIUM|LOW] '
    '[IN_SCOPE|OUT_OF_SCOPE] [BLOCKING|ADVISORY] followed by path and title. '
    'IN_SCOPE means introduced by the requested change AND correctable within its existing diff; '
    'OUT_OF_SCOPE includes baseline debt, unrelated endpoints, frozen tests and changes requiring '
    'new permissions or dependencies. Describe evidence and proposed fix. Do not mark HIGH or CRITICAL '
    'advisory to bypass the gate. MEDIUM may be advisory. An explicitly blocking MEDIUM must yield FAIL. '
    'Keep the final VERDICT line exactly as requested; do not invent a finding or a test result. '
    'Distinguish pre-existing AGENTS.md deviations from new violations or risks introduced by the diff. '
    'Never request unrelated baseline repairs unless explicitly required by the issue.'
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
    from .v2_response_protocol import explicit_negative
    return ReviewPolicy(verdict == 'FAIL' or explicit_negative(text) or bool(hard) or explicit_blocking,
                        tuple(fixes), advisory, medium, hard)


def _files(raw: bytes) -> dict[str, Entry]:
    return {e.name:e for e in validate_archive(raw) if e.data is not None}


def _opcodes(a: list[bytes], b: list[bytes]) -> Sequence[tuple[str, int, int, int, int]]:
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
        # _files admits only entries whose data is not None.
        original_data = cast(bytes, original.data)
        before_data = cast(bytes, before.data)
        entry_data = cast(bytes, entry.data)
        if original_data == before_data or b'\0' in (original_data+before_data+entry_data):
            raise ValueError('review-correction-out-of-scope')
        lines = before_data.splitlines(keepends=True)
        zones = [(j,k) for tag,_,__,j,k in _opcodes(original_data.splitlines(keepends=True),lines) if tag != 'equal']
        for tag,i,j,_,__ in _opcodes(lines,entry_data.splitlines(keepends=True)):
            if tag != 'equal' and not any(lo <= i <= j <= hi for lo,hi in zones):
                raise ValueError('review-correction-out-of-scope')


def normalize(text: str) -> str:
    return ' '.join(''.join(c for c in unicodedata.normalize('NFKD',text.casefold()) if not unicodedata.combining(c)).strip().rstrip('.').split())


# Only generic wording is interpreted as task-scoped compliance. A criterion
# explicitly requesting a particular rule, file or remediation is not waived.
def agents_delta_criterion(criterion: acceptance.Criterion) -> bool:
    text = normalize(criterion.text).replace('’', "'").replace('`','')
    return text in {"respect des instructions d'agents.md", "respecter les instructions d'agents.md",
                    "respect d'agents.md", "respecter agents.md", "conformite a agents.md",
                    "follow agents.md", "follow the instructions in agents.md"}


AGENTS_DELTA_PROTOCOL = (
    "\nPour le critère général de respect d'AGENTS.md, compare les instructions applicables à la tâche "
    "avec l'état de référence et le diff réel. Une dette préexistante, non aggravée par le candidat "
    "et non visée explicitement par l'issue, est une observation hors périmètre, pas un critère unmet. "
    "Donne la preuve de référence et la preuve du diff. N'ignore jamais une nouvelle violation, "
    "un risque aggravé, une exigence explicite de la tâche ou une règle applicable aux nouveaux fichiers. "
    "Si les éléments ne permettent pas de distinguer ces situations, réponds unmet; ne devine pas. "
    "N'exige pas de modification de configuration, de sécurité ou d'un autre endpoint pour une dette hors tâche."
)


def summary_criterion(criterion: acceptance.Criterion) -> bool:
    return normalize(criterion.text) in ('resume des resultats en francais',
        'fournir un resume des resultats en francais', 'produire un resume des resultats en francais',
        'resumer les resultats en francais')


def build_summary_fr(report: dict, rows: list[dict]) -> str:
    """French report from host observations, never from a model's claims."""
    tdd = report.get('tdd_status')
    lines = ['Résumé des résultats en français — OpenCode V2']
    if tdd == 'RED_GREEN_REFACTOR_OBSERVED':
        lines.append('TDD : RED et GREEN revérifiés ; REFACTOR antérieur lié au candidat exact.' if report.get('resumed_candidate') else 'TDD : RED, GREEN et REFACTOR observés par le contrôleur.')
    elif tdd == 'CHARACTERIZATION_GREEN':
        lines.append('Caractérisation : suite verte ; aucun RED revendiqué.')
    else:
        lines.append('TDD : cycle complet non démontré.')
    tests = [r for r in report.get('test_reports',[]) if r.get('kind')=='tests']
    if report.get('test_exit') == 0 and tests and tests[-1].get('exit') == 0:
        lines.append('Tests : dernière suite complète réussie (code de sortie 0).')
    else:
        lines.append('Tests : réussite de la suite complète non démontrée.')
    latest = {r.get('kind'):r for r in rows if r.get('kind') in ('review','security','shield')}
    for kind,label in (('review','Relecture ECC'),('security','Sécurité ECC'),('shield','AgentShield')):
        row = latest.get(kind,{})
        if row.get('status') == 'COMPLETED' and row.get('verdict') == 'PASS' and not row.get('policy',{}).get('blocking'):
            detail = 'PASS'
        elif row.get('status') == 'DISABLED':
            detail = 'désactivé'
        else:
            detail = 'non validé ou indisponible'
        lines.append(f'{label} : {detail}.')
    lines.append('Publication : décision finale distincte, non présumée par ce résumé.')
    return '\n'.join(lines)


def controller_criterion(criterion: acceptance.Criterion, report: dict, rows: list[dict]) -> acceptance.Judgement | None:
    """Only recognize narrow, complete process criteria; other criteria go to ECC."""
    text = normalize(criterion.text)
    if re.fullmatch(r'cycle tdd red\s*(?:→|->|-)\s*green\s*(?:→|->|-)\s*refactor (?:demontre|valide|execute|(?:reellement )?observe)',text):
        ok = report.get('tdd_status') == 'RED_GREEN_REFACTOR_OBSERVED'
        proof = 'Contrôleur : '+str(report.get('tdd_status','non observé'))
    elif text in ('tous les tests reussissent apres implementation','tous les tests reussissent','tous les tests passent'):
        tests = [r for r in report.get('test_reports',[]) if r.get('kind')=='tests']
        ok = report.get('test_exit')==0 and bool(tests) and tests[-1].get('exit')==0
        proof = 'Contrôleur : dernière suite complète, code de sortie '+str(tests[-1].get('exit') if tests else 'absent')
    elif text in ('revues ecc et agentshield executes','revues ecc et agentshield executees','revues ecc et agentshield avant publication',
                  'executer les revues ecc et agentshield','executer les revues ecc et agentshield avant publication'):
        latest = {r['kind']:r for r in rows if r.get('kind') in ('review','security','shield')}
        ok = all(latest.get(k,{}).get('status')=='COMPLETED' for k in ('review','security','shield'))
        proof = 'Contrôleur : '+', '.join(k+'='+str(latest.get(k,{}).get('status','ABSENT')) for k in ('review','security','shield'))
    elif summary_criterion(criterion):
        expected = build_summary_fr(report, rows)
        # Require the actual controller-generated report, not merely a promise.
        summaries = [r for r in rows if r.get('kind') == 'summary_fr']
        ok = bool(summaries and summaries[-1].get('status') == 'COMPLETED' and summaries[-1].get('text') == expected)
        proof = expected if ok else 'Contrôleur : résumé français absent ou incohérent.'
    else:
        return None
    return acceptance.Judgement(criterion, acceptance.MET if ok else acceptance.UNMET, proof)
