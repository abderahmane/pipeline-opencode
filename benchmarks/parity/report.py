"""Reports accept independently evaluated run records, not fixture equality."""
from __future__ import annotations

from statistics import median

from benchmarks.parity.schema import CATEGORIES, validate_run
from benchmarks.parity.stats import describe


def _distributions(rows: list[dict]) -> dict:
    return {
        'T1': describe([r['T1_seconds'] for r in rows if r['T1_seconds'] is not None]),
        'T2': describe([]), 'T3': describe([]),
        'calls': describe([r['ai']['calls'] for r in rows]),
        'ai_seconds': describe([r['ai']['total_sec'] for r in rows]),
        'retries': describe([r['ai']['retries'] for r in rows]),
        'failed_calls': describe([r['ai']['failed'] for r in rows]),
        'timeouts': describe([r['ai']['timeouts'] for r in rows]),
    }


def report(manifest: dict, rows: list[dict]) -> dict:
    expected = {run['id'] for run in manifest['runs']}
    seen = set()
    for row in rows:
        validate_run(row, manifest)
        if row['id'] in seen:
            raise ValueError('duplicate run')
        seen.add(row['id'])
    if seen != expected:
        raise ValueError('incomplete campaign')
    cells = {}
    for task in manifest['corpus']['tasks']:
        for arm in manifest['arms']:
            selected = [r for r in rows if r['task'] == task['id'] and r['arm'] == arm]
            valid = [r for r in selected if r['status'] in ('ok', 'failed')]
            cells[f"{task['id']}:{arm}"] = {
                'category': task['category'], 'runs': len(selected), 'valid': len(valid),
                'successes': sum(r['status'] == 'ok' for r in valid),
                **_distributions(valid),
                'invalid': sum(r['status'] == 'invalid' for r in selected),
                'success_rate': sum(r['status'] == 'ok' for r in valid) / len(valid) if valid else None,
            }
    categories = {}
    for category in CATEGORIES:
        for arm in manifest['arms']:
            selected = [cells[f"{t['id']}:{arm}"] for t in manifest['corpus']['tasks']
                        if t['category'] == category]
            if selected:
                sufficient = all(c['valid'] >= 5 for c in selected)
                task_ids = {t['id'] for t in manifest['corpus']['tasks'] if t['category'] == category}
                category_rows = [r for r in rows if r['task'] in task_ids and r['arm'] == arm]
                valid_rows = [r for r in category_rows if r['status'] in ('ok', 'failed')]
                categories[f'{category}:{arm}'] = {
                    'tasks': len(selected), 'valid': sum(c['valid'] for c in selected),
                    'successes': sum(c['successes'] for c in selected),
                    'status': 'measured' if sufficient else 'insufficient',
                    'invalid': sum(r['status'] == 'invalid' for r in category_rows),
                    'median_task_success_rate': median([c['success_rate'] for c in selected]) if sufficient else None,
                    'distribution_basis': 'pooled-valid-runs',
                    'distributions': _distributions(valid_rows)}
    paired = {}
    if len(manifest['arms']) == 2:
        first, second = manifest['arms']
        by_id = {r['id']: r for r in rows}
        for task in manifest['corpus']['tasks']:
            deltas = []
            for repetition in range(1, manifest['repetitions'] + 1):
                left = by_id[f"{task['id']}:{repetition}:{first}"]
                right = by_id[f"{task['id']}:{repetition}:{second}"]
                if (left['status'] in ('ok', 'failed') and right['status'] in ('ok', 'failed')
                        and left['T1_seconds'] is not None and right['T1_seconds'] is not None):
                    deltas.append(right['T1_seconds'] - left['T1_seconds'])
            paired[task['id']] = describe(deltas)
    return {'schema': 'bench-report/v1', 'manifest_sha256': manifest['sha256'],
            'synthetic': manifest['corpus']['synthetic'], 'cells': cells, 'categories': categories,
            'paired_T1_delta': paired, 'quartiles': 'inclusive', 'approved_thresholds': None,
            'financial_conclusion': 'non-concluant', 'runtime_decision': 'not-evaluated',
            'invalid_runs': sum(r['status'] == 'invalid' for r in rows),
            'production_ready': False, 'security_stops': sum(r['status'] == 'security-stop' for r in rows),
            'non_observable': ['T2', 'T3', 'provider tokens', 'provider cost', 'internal fallbacks']}


def markdown(result: dict) -> str:
    lines = ['# V2-L10A — rapport de mesure', '', f"Synthétique : {result['synthetic']}",
             'Aucune autorisation de promotion. Seuils non approuvés.',
             'Résultat financier : non concluant.', '', '| Cellule | Valides | Succès | T1 médiane | IQR |',
             '|---|---:|---:|---:|---:|']
    for key, cell in result['cells'].items():
        lines.append(f"| {key} | {cell['valid']} | {cell['successes']} | "
                     f"{cell['T1']['median']} | {cell['T1']['iqr']} |")
    lines.extend(['', 'Distributions par catégorie : répétitions valides groupées.', '',
                  '| Catégorie / bras | Statut | Valides | Invalides | Médiane réussite par tâche | T1 médiane | T1 IQR |',
                  '|---|---|---:|---:|---:|---:|---:|'])
    for key, group in result['categories'].items():
        timing = group['distributions']['T1']
        lines.append(f"| {key} | {group['status']} | {group['valid']} | {group['invalid']} | "
                     f"{group['median_task_success_rate']} | {timing['median']} | {timing['iqr']} |")
    return '\n'.join(lines) + '\n'
