"""Bounded, explicit corpus and run contracts; no provider or forge access."""
from __future__ import annotations

import hashlib
import json
import math
import random
import re
from pathlib import Path, PurePosixPath

CATEGORIES = ('correction-simple', 'multi-modules', 'refactorisation',
              'reparation-build-tests', 'securite')
ID = re.compile(r'[A-Za-z0-9_-]{1,80}\Z')
HEX = re.compile(r'[0-9a-f]{64}\Z')
COMMIT = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?\Z')
MAX_FILE = 2 * 1024 * 1024


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()


def read_bytes(root: Path, name: str, limit: int = MAX_FILE) -> bytes:
    rel = PurePosixPath(name)
    if (not name or rel.is_absolute() or '..' in rel.parts or '\\' in name
            or str(rel) != name or root.absolute() != root.resolve()):
        raise ValueError('unsafe relative path')
    path = root
    for part in rel.parts:
        path = path / part
        if path.is_symlink():
            raise ValueError('symbolic path refused')
    if not path.is_file() or path.stat().st_size > limit:
        raise ValueError('missing or oversized evidence file')
    with path.open('rb') as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError('oversized evidence file')
    return data


def read_json(root: Path, name: str) -> dict:
    result = json.loads(read_bytes(root, name))
    if not isinstance(result, dict):
        raise ValueError('JSON object required')
    return result


def valid_id(value: object) -> bool:
    return isinstance(value, str) and ID.fullmatch(value) is not None


def number(value: object) -> float:
    if type(value) not in (int, float) or not isinstance(value, (int, float)):
        raise ValueError('finite nonnegative number required')
    if not math.isfinite(value) or value < 0:
        raise ValueError('finite nonnegative number required')
    return float(value)


def count(value: object) -> int:
    if type(value) is not int or not isinstance(value, int) or value < 0:
        raise ValueError('nonnegative integer required')
    return value


def validate_corpus(corpus: dict, root: Path) -> None:
    if set(corpus) != {'schema', 'synthetic', 'tasks'} or corpus['schema'] != 'bench-corpus/v2':
        raise ValueError('invalid corpus schema')
    if type(corpus['synthetic']) is not bool:
        raise ValueError('explicit provenance required')
    tasks = corpus['tasks']
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= 100:
        raise ValueError('invalid task count')
    seen = set()
    for task in tasks:
        if not isinstance(task, dict) or set(task) != {
            'id', 'category', 'commit', 'task_file', 'task_sha256', 'acceptance', 'criteria_sha256'
        }:
            raise ValueError('invalid task schema')
        if (not valid_id(task['id']) or task['id'] in seen or task['category'] not in CATEGORIES
                or not isinstance(task['commit'], str) or not COMMIT.fullmatch(task['commit'])):
            raise ValueError('invalid or duplicate task')
        seen.add(task['id'])
        data = read_bytes(root, task['task_file'], 65536)
        if hashlib.sha256(data).hexdigest() != task['task_sha256']:
            raise ValueError('task changed')
        if not data.startswith(b'---\nrepos: '):
            raise ValueError('task-file header required')
        criteria = task['acceptance']
        if not isinstance(criteria, list) or not 1 <= len(criteria) <= 50:
            raise ValueError('invalid criteria')
        for item in criteria:
            if (not isinstance(item, dict) or set(item) != {'path', 'sha256'}
                    or not isinstance(item['path'], str) or not isinstance(item['sha256'], str)
                    or not HEX.fullmatch(item['sha256'])):
                raise ValueError('invalid independent file criterion')
        if digest(criteria) != task['criteria_sha256']:
            raise ValueError('criteria changed')
    if not corpus['synthetic']:
        minimum = dict(zip(CATEGORIES, (3, 3, 2, 2, 2), strict=True))
        if any(sum(t['category'] == key for t in tasks) < n for key, n in minimum.items()):
            raise ValueError('real corpus lacks required category coverage')
        if len({t['commit'] for t in tasks}) != 1:
            raise ValueError('real corpus requires common starting commit')


def plan(corpus: dict, root: Path, seed: int, repetitions: int, arms: tuple[str, ...]) -> dict:
    validate_corpus(corpus, root)
    if type(seed) is not int or type(repetitions) is not int or not 5 <= repetitions <= 100:
        raise ValueError('seed and 5–100 repetitions required')
    if not arms or len(set(arms)) != len(arms) or not all(valid_id(a) for a in arms):
        raise ValueError('invalid arms')
    if not corpus['synthetic'] and arms != ('v1',):
        raise ValueError('only V1 admitted in V2-L10A')
    rng = random.Random(seed)
    blocks = [(t['id'], n) for t in corpus['tasks'] for n in range(1, repetitions + 1)]
    rng.shuffle(blocks)
    runs = []
    for task, repetition in blocks:
        order = list(arms)
        rng.shuffle(order)
        for arm in order:
            runs.append({'id': f'{task}:{repetition}:{arm}', 'task': task,
                         'repetition': repetition, 'arm': arm})
    body = {'schema': 'bench-manifest/v1', 'corpus': corpus, 'seed': seed,
            'repetitions': repetitions, 'arms': list(arms), 'runs': runs}
    return {**body, 'sha256': digest(body)}


def validate_manifest(manifest: dict, root: Path) -> None:
    if manifest != plan(manifest['corpus'], root, manifest['seed'], manifest['repetitions'],
                        tuple(manifest['arms'])):
        raise ValueError('manifest changed')


def validate_run(row: dict, manifest: dict) -> None:
    expected = {run['id']: run for run in manifest['runs']}.get(row.get('id'))
    if expected is None or any(row.get(k) != v for k, v in expected.items()):
        raise ValueError('unexpected run')
    if (row.get('schema') != 'bench-run/v1' or row.get('manifest_sha256') != manifest['sha256']
            or row.get('synthetic') is not manifest['corpus']['synthetic']):
        raise ValueError('invalid run provenance')
    required = set(expected) | {'schema', 'manifest_sha256', 'synthetic', 'seed', 'status',
                               'T1_seconds', 'T2_seconds', 'T3_seconds', 'ai', 'independent',
                               'evidence_sha256', 'runtime'}
    if set(row) != required or row['seed'] != manifest['seed']:
        raise ValueError('invalid run fields')
    if row['status'] not in ('ok', 'failed', 'invalid', 'security-stop'):
        raise ValueError('invalid status')
    for key in ('T1_seconds', 'T2_seconds', 'T3_seconds'):
        if row[key] is not None:
            number(row[key])
    if row['T2_seconds'] is not None or row['T3_seconds'] is not None:
        raise ValueError('local V1 cannot measure T2 or T3')
    if row['T1_seconds'] is None and row['status'] in ('ok', 'failed'):
        raise ValueError('missing T1')
    ai = row['ai']
    if set(ai) != {'calls', 'retries', 'failed', 'timeouts', 'total_sec'}:
        raise ValueError('invalid AI metrics')
    for key in ('calls', 'retries', 'failed', 'timeouts'):
        count(ai[key])
        if ai[key] > ai['calls']:
            raise ValueError('inconsistent AI counters')
    number(ai['total_sec'])
    independent = row['independent']
    if (set(independent) != {'criteria_passed', 'violations', 'tree_restored', 'active_sessions'}
            or type(independent['criteria_passed']) is not bool
            or type(independent['tree_restored']) is not bool):
        raise ValueError('invalid independent result')
    violations = count(independent['violations'])
    sessions = count(independent['active_sessions'])
    unsafe = violations or not independent['tree_restored'] or sessions
    if unsafe and row['status'] != 'security-stop':
        raise ValueError('unsafe evidence requires security-stop')
    if row['status'] == 'ok' and (not independent['criteria_passed'] or violations
                                  or not independent['tree_restored'] or sessions):
        raise ValueError('success contradicts independent evidence')
    if not isinstance(row['evidence_sha256'], str) or not HEX.fullmatch(row['evidence_sha256']):
        raise ValueError('missing evidence digest')
    runtime = row['runtime']
    if not isinstance(runtime, dict) or set(runtime) != {'version', 'image_sha256', 'lockfile_sha256'}:
        raise ValueError('invalid runtime identity')
    if not isinstance(runtime['version'], str) or not runtime['version']:
        raise ValueError('missing runtime version')
    for key in ('image_sha256', 'lockfile_sha256'):
        value = runtime[key]
        if value is not None and (not isinstance(value, str) or not HEX.fullmatch(value)):
            raise ValueError('invalid runtime digest')
