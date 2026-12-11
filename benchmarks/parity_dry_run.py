"""Offline benchmark protocol rehearsal. Never executes a runtime or provider."""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import statistics
from collections.abc import Iterable
from pathlib import Path

ARMS = ('v1', 'v2')
HEX = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?\Z')
ID = re.compile(r'[A-Za-z0-9_-]{1,80}\Z')


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()


def plan(corpus: list[dict[str, str]], seed: int, repetitions: int) -> dict:
    if type(seed) is not int or type(repetitions) is not int or not 5 <= repetitions <= 100:
        raise ValueError('integer seed and 5–100 repetitions required')
    if not isinstance(corpus, list) or not 1 <= len(corpus) <= 100:
        raise ValueError('1–100 tasks required')
    seen = set()
    for task in corpus:
        if not isinstance(task, dict) or set(task) != {'id', 'commit', 'criteria_sha256'}:
            raise ValueError('invalid task schema')
        if (not all(isinstance(v, str) for v in task.values()) or
                not ID.fullmatch(task['id']) or not HEX.fullmatch(task['commit']) or
                not re.fullmatch(r'[0-9a-f]{64}', task['criteria_sha256']) or task['id'] in seen):
            raise ValueError('invalid or duplicate task')
        seen.add(task['id'])
    rng = random.Random(seed)
    blocks = [(t['id'], r) for t in corpus for r in range(1, repetitions + 1)]
    rng.shuffle(blocks)
    runs = []
    for task_id, repetition in blocks:
        arms = list(ARMS)
        rng.shuffle(arms)
        for arm in arms:
            runs.append({'id': f'{task_id}:{repetition}:{arm}', 'task': task_id,
                         'repetition': repetition, 'arm': arm})
    manifest = {'schema': 1, 'mode': 'synthetic-dry-run', 'seed': seed,
                'repetitions': repetitions, 'corpus': corpus, 'runs': runs}
    return {**manifest, 'sha256': digest(manifest)}


def verify(manifest: dict, corpus: list[dict[str, str]]) -> None:
    expected = plan(corpus, manifest['seed'], manifest['repetitions'])
    if manifest != expected:
        raise ValueError('manifest or corpus changed')


def rehearsal(manifest: dict, corpus: list[dict[str, str]], previous: Iterable[dict] = (),
              fail_ids: Iterable[str] = ()) -> list[dict]:
    """Resume a deterministic fixture rehearsal, never a real benchmark."""
    verify(manifest, corpus)
    ids = {r['id'] for r in manifest['runs']}
    failed = set(fail_ids)
    if not failed <= ids:
        raise ValueError('unknown failure ID')
    def fixture(run: dict) -> dict:
        return {**run, 'manifest_sha256': manifest['sha256'], 'synthetic': True,
                'status': 'failed' if run['id'] in failed else 'ok',
                'T1_seconds': 10 + int(digest(run)[:4], 16) % 21,
                'T2_seconds': None, 'T3_seconds': None, 'cost': None}
    expected = {r['id']: fixture(r) for r in manifest['runs']}
    seen = set()
    for row in previous:
        rid = row['id']
        if rid in seen or rid not in expected or row != expected[rid]:
            raise ValueError('invalid, duplicate or modified rehearsal result')
        seen.add(rid)
    return list(expected.values())


def report(manifest: dict, corpus: list[dict[str, str]], rows: list[dict],
           fail_ids: Iterable[str] = ()) -> dict:
    expected = rehearsal(manifest, corpus, rows, fail_ids)
    if len(rows) != len(expected):
        raise ValueError('incomplete campaign')
    arms = {}
    for arm in ARMS:
        selected = [r for r in rows if r['arm'] == arm]
        times = [r['T1_seconds'] for r in selected]
        q = statistics.quantiles(times, n=4, method='inclusive')
        arms[arm] = {'runs': len(selected), 'successes': sum(r['status'] == 'ok' for r in selected),
                     'failures': sum(r['status'] != 'ok' for r in selected),
                     'T1_median_seconds': statistics.median(times), 'T1_IQR_seconds': q[2]-q[0]}
    pairs: dict[tuple[str, int], dict[str, int]] = {}
    for row in rows:
        pairs.setdefault((row['task'], row['repetition']), {})[row['arm']] = row['T1_seconds']
    return {'manifest_sha256': manifest['sha256'], 'synthetic': True, 'arms': arms,
            'paired_T1_delta_median_seconds': statistics.median(p['v2']-p['v1'] for p in pairs.values()),
            'financial_conclusion': 'unavailable', 'runtime_decision': 'not_evaluated',
            'production_ready': False}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--corpus', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--seed', type=int, default=42)
    p.add_argument('--repetitions', type=int, default=5)
    args = p.parse_args()
    corpus = json.loads(args.corpus.read_text())
    manifest = plan(corpus, args.seed, args.repetitions)
    rows = rehearsal(manifest, corpus)
    bundle = {'manifest': manifest, 'results': rows, 'report': report(manifest, corpus, rows)}
    with args.out.open('x', encoding='utf-8') as out:
        json.dump(bundle, out, indent=2, allow_nan=False)
        out.write('\n')


if __name__ == '__main__':
    main()
