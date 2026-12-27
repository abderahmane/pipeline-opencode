"""Offline, read-only V2 performance reporting; no provider or runner calls."""
from __future__ import annotations

import argparse
import html
import json
import math
import os
import re
import stat
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from opencode_pipeline.operational_limits import setting

MAX_BYTES = setting('v2_ext_performance.max_bytes', 8 * 1024 * 1024)
MAX_EVENTS = setting('v2_ext_performance.max_events', 20_000)
MIN_SAMPLE = setting('v2_ext_performance.min_sample', 20)
DAY = 86_400
MODELS = ('groq/openai/gpt-oss-20b', 'groq/openai/gpt-oss-120b', 'opencode/big-pickle')
SOURCES = {'local_observed': 'Observé localement',
           'operator_declared': 'Déclaré par l’opérateur', 'synthetic': 'Synthétique'}
OUTCOMES = ('success', 'failure', 'timeout', 'cancelled')
FIELDS = {'event_sha256', 'evidence_sha256', 'model', 'source', 'observed_at',
          'outcome', 'duration_ms', 'cost_usd_micros'}
SHA = re.compile(r'[a-f0-9]{64}\Z')


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError('duplicate JSON key')
        obj[key] = value
    return obj


def _reject_constant(_: str) -> Any:
    raise ValueError('nonfinite JSON')


def _float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError('nonfinite JSON')
    return value


def parse_input(raw: bytes, *, max_bytes: int = MAX_BYTES) -> Any:
    if not _bounded(max_bytes, 1, MAX_BYTES) or len(raw) > max_bytes:
        raise ValueError('input too large')
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs,
                          parse_constant=_reject_constant, parse_float=_float)
    except (UnicodeError, RecursionError) as exc:
        raise ValueError('invalid JSON') from exc


def _bounded(value: Any, lo: int, hi: int) -> bool:
    return type(value) is int and lo <= value <= hi


def _pin(value: Any) -> bool:
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def _validate(row: Any, now: int, models: tuple[str, ...] = MODELS) -> None:
    if not isinstance(row, dict) or set(row) != FIELDS:
        raise ValueError('invalid event fields')
    if (not _pin(row['event_sha256']) or not _pin(row['evidence_sha256'])
            or row['model'] not in models or not isinstance(row['source'], str)
            or row['source'] not in SOURCES or row['outcome'] not in OUTCOMES
            or not _bounded(row['observed_at'], 1, now)):
        raise ValueError('invalid event identity')
    duration, cost = row['duration_ms'], row['cost_usd_micros']
    if not (_bounded(duration, 0, 7 * DAY * 1000)
            or (duration is None and row['outcome'] == 'cancelled')):
        raise ValueError('invalid event duration')
    if cost is not None and not _bounded(cost, 0, 10**12):
        raise ValueError('invalid event cost')


def _quantile(sorted_values: list[int], percent: int) -> int | None:
    if not sorted_values:
        return None
    return sorted_values[(len(sorted_values)*percent + 99)//100 - 1]


def _metrics(rows: list[dict[str, Any]], min_sample: int = MIN_SAMPLE) -> dict[str, Any]:
    counts = {outcome: sum(row['outcome'] == outcome for row in rows) for outcome in OUTCOMES}
    attempts = len(rows)
    evaluated = attempts - counts['cancelled']
    durations = sorted(row['duration_ms'] for row in rows if row['outcome'] == 'success')
    costs = [row['cost_usd_micros'] for row in rows if row['cost_usd_micros'] is not None]
    missing = attempts - len(costs)
    return {'attempts': attempts, **counts, 'evaluated': evaluated,
            'success_rate_bps': (counts['success']*10_000 + evaluated//2)//evaluated if evaluated else None,
            'successful_latency_p50_ms': _quantile(durations, 50),
            'successful_latency_p95_ms': _quantile(durations, 95),
            'cost_observations': len(costs), 'cost_missing': missing,
            'known_cost_usd_micros': sum(costs) if costs else None,
            'total_cost_usd_micros': sum(costs) if attempts and not missing else None,
            'low_sample': evaluated < min_sample,
            'low_latency_sample': len(durations) < min_sample}


def _delta(current: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, flag in [('success_rate_bps', 'low_sample'),
                      ('successful_latency_p50_ms', 'low_latency_sample'),
                      ('successful_latency_p95_ms', 'low_latency_sample')]:
        result[key] = (None if current[flag] or previous[flag]
                       else current[key] - previous[key])
    return result


def summarize(document: Any, *, now: int, days: int = 7,
              models: tuple[str, ...] = MODELS, min_sample: int = MIN_SAMPLE,
              max_events: int = MAX_EVENTS) -> dict[str, Any]:
    if (not isinstance(models, (tuple, list)) or not 1 <= len(models) <= 256
            or any(not isinstance(m, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}', m) for m in models)
            or len(set(models)) != len(models) or not _bounded(max_events, 1, MAX_EVENTS)
            or not _bounded(min_sample, 1, max_events)):
        raise ValueError('invalid performance configuration')
    if not _bounded(now, 1, 4_102_444_800) or not _bounded(days, 1, 90):
        raise ValueError('invalid report window')
    if (not isinstance(document, dict) or set(document) != {'schema', 'events'}
            or document['schema'] != 'v3-performance-events/1'
            or not isinstance(document['events'], list) or len(document['events']) > max_events):
        raise ValueError('invalid input schema')
    pivot = now - days * DAY
    start = pivot - days * DAY
    seen: set[str] = set()
    groups: dict[tuple[str, str], tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}
    outside = 0
    for row in document['events']:
        _validate(row, now, models)
        if row['event_sha256'] in seen:
            raise ValueError('duplicate event')
        seen.add(row['event_sha256'])
        if row['observed_at'] <= start:
            outside += 1
            continue
        key = (row['model'], row['source'])
        current, previous = groups.setdefault(key, ([], []))
        (current if row['observed_at'] > pivot else previous).append(row)
    entries = []
    for (model, source), (current, previous) in sorted(groups.items()):
        a, b = _metrics(current, min_sample), _metrics(previous, min_sample)
        entries.append({'model': model, 'source': source, 'current': a,
                        'previous': b, 'delta': _delta(a, b)})
    return {'schema': 'v3-performance-report/1', 'as_of': now, 'days': days,
            'previous_start_exclusive': start, 'current_start_exclusive': pivot,
            'input_events': len(seen), 'outside_window': outside, 'groups': entries,
            'min_sample': min_sample, 'provider_independently_verified': False,
            'billing_verified': False, 'launch_authorized': False,
            'production_ready': False}


def _fmt(value: int | None, unit: str = '') -> str:
    if value is None:
        return 'ND'
    if unit == '%':
        return f'{value/100:.2f} %'
    if unit == 'USD':
        whole, fractional = divmod(value, 1_000_000)
        return f'{whole}.{fractional:06d} USD'
    return f'{value}{unit}'


def render_html(report: dict[str, Any]) -> str:
    def esc(value: Any) -> str:
        return html.escape(str(value), quote=True)

    as_of = datetime.fromtimestamp(report['as_of'], UTC).isoformat()
    body = []
    for g in report['groups']:
        for period, label in [('current', 'Actuelle'), ('previous', 'Précédente')]:
            m = g[period]
            values = [g['model'], SOURCES[g['source']], label, m['attempts'],
                      m['success'], m['failure'], m['timeout'], m['cancelled'],
                      _fmt(m['success_rate_bps'], '%'),
                      _fmt(m['successful_latency_p50_ms'], ' ms'),
                      _fmt(m['successful_latency_p95_ms'], ' ms'),
                      _fmt(m['total_cost_usd_micros'], 'USD'),
                      _fmt(m['known_cost_usd_micros'], 'USD'), m['cost_missing'],
                      'Insuffisant' if m['low_sample'] else f'≥ {report["min_sample"]}',
                      'Insuffisant' if m['low_latency_sample'] else f'≥ {report["min_sample"]}']
            body.append('<tr>' + ''.join(f'<td>{esc(v)}</td>' for v in values) + '</tr>')
    trends = []
    for g in report['groups']:
        d = g['delta']
        values = [g['model'], SOURCES[g['source']],
                  _fmt(d['success_rate_bps'], ' pb'),
                  _fmt(d['successful_latency_p50_ms'], ' ms'),
                  _fmt(d['successful_latency_p95_ms'], ' ms')]
        trends.append('<tr>' + ''.join(f'<td>{esc(v)}</td>' for v in values) + '</tr>')
    headers = ['Modèle', 'Provenance', 'Période', 'Tentatives', 'Succès', 'Échecs', 'Timeouts',
               'Annulations', 'Réussite', 'P50', 'P95', 'Coût total', 'Coût connu', 'Coûts manquants',
               'Échantillon réussite', 'Échantillon latence']
    trend_headers = ['Modèle', 'Provenance', 'Δ réussite (points de base)', 'Δ P50', 'Δ P95']
    def table(head: list[str], rows: list[str]) -> str:
        return ('<div class="scroll"><table><thead><tr>' + ''.join(f'<th scope="col">{esc(v)}</th>' for v in head)
                + '</tr></thead><tbody>' + (''.join(rows) or f'<tr><td colspan="{len(head)}">Aucune donnée</td></tr>')
                + '</tbody></table></div>')
    return ('<!doctype html><html lang="fr"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'">'
            '<title>OpenCode V2 — Performances</title><style>'
            'body{font:15px system-ui,sans-serif;background:#f4f6f8;color:#172533;margin:0;padding:24px}'
            'main{max-width:1400px;margin:auto}h1{font-size:26px}h2{font-size:19px}'
            '.summary{padding:16px;background:white;border-left:4px solid #475569;margin:16px 0}'
            '.scroll{overflow-x:auto;background:white;border:1px solid #d5dce3}table{border-collapse:collapse;width:100%}'
            'th,td{padding:10px;text-align:left;border-bottom:1px solid #d5dce3;white-space:nowrap}'
            'th{background:#e8edf3}p{line-height:1.5}small{color:#475569}</style></head><body><main>'
            '<h1>OpenCode V2 — Performances</h1><div class="summary"><strong>Non vérifié indépendamment auprès des fournisseurs.</strong>'
            f'<p>{esc(report["input_events"])} événements reçus · {esc(report["outside_window"])} hors fenêtre · '
            f'fenêtres de {esc(report["days"])} jours · fin UTC : {esc(as_of)}</p></div>'
            '<p>Les sources restent séparées ; leur étiquette et leurs empreintes sont fournies par l’exporteur, non authentifiées ici. Aucun coût de facturation, modèle gagnant, lancement ou gratuité n’est certifié. '
            'ND = non disponible. Réussite = succès / (succès + échecs + timeouts). P50/P95 sur succès uniquement.</p>'
            '<h2>Comparaison par modèle et provenance</h2>' + table(headers, body) +
            '<h2>Évolution : période actuelle moins période précédente</h2>' + table(trend_headers, trends) +
            f'<p>Les écarts sont masqués si une période compte moins de {esc(report["min_sample"])} observations pertinentes. '
            'Ce seuil descriptif ne constitue pas un test statistique. Les coûts connus ne sont pas des totaux si des coûts manquent.</p>'
            '</main></body></html>')


def _read(path: Path, max_bytes: int = MAX_BYTES) -> bytes:
    if not _bounded(max_bytes, 1, MAX_BYTES):
        raise ValueError('invalid byte limit')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            raise ValueError('invalid input file')
        return f.read(max_bytes+1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--format', choices=('json', 'html'), default='html')
    parser.add_argument('--days', type=int, default=7)
    parser.add_argument('--model', action='append')
    parser.add_argument('--min-sample', type=int, default=MIN_SAMPLE)
    parser.add_argument('--max-events', type=int, default=MAX_EVENTS)
    parser.add_argument('--max-bytes', type=int, default=MAX_BYTES)
    args = parser.parse_args(argv)
    try:
        report = summarize(parse_input(_read(args.input, args.max_bytes), max_bytes=args.max_bytes), now=int(time.time()), days=args.days, models=tuple(args.model) if args.model is not None else MODELS, min_sample=args.min_sample, max_events=args.max_events)
        output = render_html(report) if args.format == 'html' else json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
        fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(output)
    except (OSError, ValueError):
        print('Rapport refusé ou non écrit ; vérifier les entrées et la destination.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
