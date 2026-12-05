"""Read-only reconciliation of historical JSONL; never enroll a root from aggregates.

The legacy ledger loses event identity and correction classification. Its
rounded totals and retained rows are observations, not a recoverable budget.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .config import Config
from .gitlab_client import GitLabClient
from .origin_budget import (
    Origin,
    OriginError,
    Reader,
    Store,
    _count,
    _decode_unique,
    _identifier,
    resolve_origin,
)

_MAX_HISTORY_BYTES = 64 * 1024 * 1024
_MAX_LINE = 2 * 1024 * 1024
_MAX_ROWS = 100_000


def _read(path: Path) -> tuple[list[dict], str, int]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > _MAX_HISTORY_BYTES:
            raise OriginError('historique non régulier ou trop volumineux')
        raw = stream.read(_MAX_HISTORY_BYTES + 1)
        after = os.fstat(stream.fileno())
        if (len(raw) > _MAX_HISTORY_BYTES or before.st_size != len(raw)
                or before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size):
            raise OriginError('historique modifié pendant la lecture')
    if raw and not raw.endswith(b'\n'):
        raise OriginError('historique tronqué')
    records: list[dict] = []
    for line in raw.splitlines():
        if len(line) > _MAX_LINE or len(records) >= _MAX_ROWS:
            raise OriginError('limite historique atteinte')
        try:
            row = json.loads(line, object_pairs_hook=_decode_unique)
        except (ValueError, RecursionError) as exc:
            raise OriginError('ligne historique invalide') from exc
        if not isinstance(row, dict):
            raise OriginError('ligne historique invalide')
        records.append(row)
    return records, hashlib.sha256(raw).hexdigest(), len(raw)


def _scope(row: dict) -> set[int]:
    issues = row.get('issues', [])
    if not isinstance(issues, list):
        raise OriginError('identité historique invalide')
    ids = {_count(iid, positive=True) for iid in issues}
    if row.get('target_issue') is not None:
        ids.add(_count(row['target_issue'], positive=True))
    return ids


def _metrics(row: dict) -> tuple[int, int, Decimal]:
    ai = row.get('ai')
    if not isinstance(ai, dict) or ai.get('truncated') is True:
        raise OriginError('agrégat incomplet')
    calls = _count(ai.get('calls'))
    retries = _count(ai.get('retries'))
    raw = ai.get('total_sec')
    if type(raw) not in (int, float):
        raise OriginError('durée invalide')
    try:
        seconds = Decimal(str(raw))
    except InvalidOperation as exc:
        raise OriginError('durée invalide') from exc
    if not seconds.is_finite() or not 0 <= seconds <= 10**9 or retries > calls:
        raise OriginError('agrégat invalide')
    if calls == 0 and seconds != 0:
        raise OriginError('agrégat contradictoire')
    return calls, retries, seconds


def reconcile_history(reader: Reader, instance: str, project: str, root_iid: int,
                      members: Sequence[int], authors: tuple[str, ...],
                      sources: Sequence[Path], *, store: Store | None = None) -> dict:
    """Match explicitly enumerated, provenance-checked chains to archived runs.

    Scope of each exported history file is an operator assertion. A matching
    run is counted at most once, interrupted archives are not a second run.
    Even an empty or internally consistent report cannot establish zero usage.
    """
    if not sources or len(sources) > 32 or len(members) > 1000:
        raise OriginError('périmètre historique invalide')
    root = resolve_origin(reader, instance, project, root_iid, authors)
    if root.chain != (root_iid,):
        raise OriginError('racine attendue')
    origins: list[Origin] = [resolve_origin(reader, instance, project, iid, authors) for iid in set(members)]
    if any(origin.root != root.root for origin in origins):
        raise OriginError('membre hors racine')
    ids = {root_iid} | {iid for origin in origins for iid in origin.chain}
    groups: dict[str, list[dict]] = defaultdict(list)
    hashes = []
    gaps = {'couverture_historique_non_attestée', 'classification_corrections_indisponible',
            'durées_arrondies', 'périmètre_fichiers_déclaré_par_opérateur'}
    count = total_bytes = 0
    for path in sources:
        records, digest, size = _read(path)
        if digest in hashes:
            continue
        hashes.append(digest)
        count += len(records)
        total_bytes += size
        if count > _MAX_ROWS or total_bytes > _MAX_HISTORY_BYTES:
            raise OriginError('limite cumulée historique atteinte')
        for row in records:
            if row.get('outcome') == 'locked' or row.get('dry_run') is True:
                # If purportedly no-work records have actual consumption, don't silently discard it.
                if isinstance(row.get('ai'), dict) and row['ai'].get('calls') != 0:
                    gaps.add('consommation_sur_run_exclu')
                continue
            try:
                run_id = _identifier(row.get('run_id'))
                _scope(row)
            except OriginError:
                gaps.add('identité_run_invalide')
                continue
            groups[run_id].append(row)
    calls = retries = matched = interrupted = ambiguous = modern = 0
    matched_store = 0
    seen_observations: set[str] = set()
    seconds = Decimal(0)
    for rows in groups.values():
        scope = set().union(*(_scope(row) for row in rows))
        if not scope:
            gaps.add('runs_sans_issue_identifiée')
            continue
        if not scope & ids:
            continue
        if scope - ids or len(scope) != 1:
            ambiguous += 1
            gaps.add('run_multi_issues_non_attribué')
            continue
        # Only identical final records may be deduplicated. A recovery archive
        # can coexist with its final record, but proves no extra consumption.
        finals = {json.dumps(row, sort_keys=True, ensure_ascii=True): row
                  for row in rows if row.get('outcome') != 'interrupted' and 'interrupted' not in row}
        if any(row.get('outcome') == 'interrupted' or 'interrupted' in row for row in rows):
            interrupted += 1
            gaps.add('interruption_consommation_potentiellement_incomplète')
        if len(finals) != 1:
            gaps.add('run_sans_final_ou_finals_contradictoires')
            continue
        row = next(iter(finals.values()))
        if _scope(row) != scope:
            gaps.add('identité_finale_incomplète')
            continue
        observation = row.get('origin')
        if observation is not None:
            if not isinstance(observation, dict) or observation.get('root') != root.root.encoded():
                gaps.add('observation_racine_incohérente')
                continue
            try:
                observation_id = _identifier(observation.get('observation_id'))
            except OriginError:
                gaps.add('identité_observation_invalide')
                continue
            if observation_id in seen_observations:
                gaps.add('observation_dupliquée_entre_runs')
                continue
            seen_observations.add(observation_id)
            modern += 1
            if observation.get('complete') is not True:
                gaps.add('observation_moderne_incomplète')
            if store is None:
                gaps.add('observations_modernes_à_rapprocher_du_registre_sans_réimport')
            else:
                try:
                    usage = store.observation_usage(root.root, observation_id)
                    reserved = _count(observation.get('reserved'))
                    settled = _count(observation.get('settled'))
                    attempts = _count(observation.get('attempts'))
                    if (reserved, settled) != (usage.calls, usage.calls - usage.pending) or not (
                        0 <= settled <= reserved <= attempts
                    ):
                        raise OriginError('observation et registre divergents')
                    if observation.get('complete') is True and attempts != settled:
                        raise OriginError('observation complète contradictoire')
                    matched_store += 1
                except (OSError, OriginError):
                    gaps.add('observation_registre_divergente_ou_absente')
        try:
            run_calls, run_retries, run_seconds = _metrics(row)
        except OriginError:
            gaps.add('agrégat_ia_manquant_ou_incomplet')
            continue
        calls += run_calls
        retries += run_retries
        seconds += run_seconds
        matched += 1
    return {'schema': 'origin-history-reconciliation/v1', 'root': root.root.encoded(),
            'known_members': sorted(ids), 'source_sha256': sorted(hashes),
            'observed_runs': matched, 'interrupted_runs': interrupted, 'ambiguous_runs': ambiguous,
            'modern_runs': modern, 'modern_store_counts_matched': matched_store,
            'observed_calls': calls, 'observed_retries': retries,
            'observed_rounded_seconds': str(seconds), 'known_external_corrections': len(ids) - 1,
            'gaps': sorted(gaps), 'enrollment_allowed': False, 'decision': 'manual-reconciliation-required'}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--history', type=Path, action='append', required=True)
    parser.add_argument('--root', type=int, required=True)
    parser.add_argument('--member', type=int, action='append', default=[])
    parser.add_argument('--ledger', type=Path, help='registre existant, sans écriture de données')
    args = parser.parse_args()
    try:
        config = Config()
        if (config.issue_tracker != 'gitlab' or not config.issue_provenance_check
                or not config.allowed_authors or not config.gitlab_token):
            raise OriginError('configuration GitLab/provenance requise')
        reader = GitLabClient(config.gitlab_token, base_url=config.gitlab_base_url)
        report = reconcile_history(reader, config.gitlab_base_url, config.tasks_project, args.root,
                                   args.member, tuple(config.allowed_authors), args.history,
                                   store=Store(args.ledger) if args.ledger is not None else None)
    except Exception:
        # No remote body, credential or local path is printed on refusal.
        print(json.dumps({'decision': 'refused', 'enrollment_allowed': False,
                          'reason': 'historique_ou_provenance_non_vérifiable'}))
        return 2
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
