"""Strict reconciliation of Q0 collection and per-phase Pytest event evidence."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any


def reconcile(path: Path, xml: dict[tuple[str, str], str]) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= 32 * 1024 * 1024:
        raise ValueError('junit-events-file')
    raw = path.read_bytes()
    report = json.loads(raw)
    if (not isinstance(report, dict) or report.get('schema') not in ('v2-pytest-events/1', 'v2-pytest-events/2')
            or report.get('collection_finished') is not True
            or any(type(report.get(k)) is not int or report[k] != 0 for k in ('collection_errors', 'deselected'))
            or type(report.get('exit')) is not int or report['exit'] not in (0, 1)):
        raise ValueError('junit-events-session')
    collection, events = report.get('collection'), report.get('events')
    if not isinstance(collection, list) or not collection or not isinstance(events, list):
        raise ValueError('junit-events-shape')
    nodes: dict[str, tuple[str, str]] = {}
    identities: set[tuple[str, str]] = set()
    for row in collection:
        if not isinstance(row, list) or len(row) != 3 or any(not isinstance(x, str) for x in row):
            raise ValueError('junit-events-collection')
        node, classname, name = row
        identity = (classname, name)
        if not node or not name or node in nodes or identity in identities:
            raise ValueError('junit-events-collection')
        nodes[node] = identity
        identities.add(identity)
    if identities != set(xml):
        raise ValueError('junit-events-identities')
    typed_subtests = report['schema'] == 'v2-pytest-events/2'
    allowed_phases = ('setup', 'call', 'teardown', 'subtest') if typed_subtests else ('setup', 'call', 'teardown')
    phases: dict[str, list[tuple[str, str]]] = {node: [] for node in nodes}
    for row in events:
        if not isinstance(row, list) or len(row) != 3 or any(not isinstance(x, str) for x in row):
            raise ValueError('junit-events-phase')
        node, phase, outcome = row
        if node not in phases or phase not in allowed_phases or outcome not in ('passed', 'failed', 'skipped'):
            raise ValueError('junit-events-phase')
        phases[node].append((phase, outcome))
    subtest_count = 0
    for node, observed in phases.items():
        # A subtest report is not a second execution of the parent test. It
        # must occur inside the parent's call, before its ordinary call report.
        nested = [i for i, (phase, _) in enumerate(observed) if phase == 'subtest']
        if nested:
            if (observed[0] != ('setup', 'passed')
                    or [phase for phase, _ in observed[nested[-1] + 1:]] != ['call', 'teardown']
                    or nested != list(range(1, len(nested) + 1))):
                raise ValueError('junit-events-subtest-order')
            if any(observed[i][1] != 'passed' for i in nested):
                raise ValueError('junit-events-subtest-outcome')
            subtest_count += len(nested)
            observed = [row for row in observed if row[0] != 'subtest']
        if [phase for phase, _ in observed] not in (['setup', 'call', 'teardown'], ['setup', 'teardown']):
            raise ValueError('junit-events-incomplete')
        setup, teardown = observed[0][1], observed[-1][1]
        if (setup == 'passed') != (len(observed) == 3):
            raise ValueError('junit-events-incomplete')
        call = observed[1][1] if len(observed) == 3 else None
        # Ambiguous multi-failures remain non-qualifying, just like strict XML.
        if teardown != 'passed':
            raise ValueError('junit-events-teardown')
        status = ('errors' if setup == 'failed' else 'skipped' if setup == 'skipped'
                  else 'failed' if call == 'failed' else 'skipped' if call == 'skipped' else 'passed')
        if xml[nodes[node]] != status:
            raise ValueError('junit-events-outcome')
    expected_exit = int(any(status in ('failed', 'errors') for status in xml.values()))
    if report['exit'] != expected_exit:
        raise ValueError('junit-events-exit')
    result = {'event_sha256': hashlib.sha256(raw).hexdigest(), 'event_exit': report['exit'],
              'event_total': len(nodes), 'event_reconciled': True}
    if typed_subtests:
        result['event_subtests'] = subtest_count
    return result


def terminal_counts(path: Path, counts: dict[str, int], *, subtests: int | None = None) -> str:
    """Corroborate a discrepant XML aggregate with the actual terminal report."""
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= 32 * 1024 * 1024:
        raise ValueError('junit-terminal-file')
    raw = path.read_bytes()
    lines = raw.decode('utf-8', errors='replace').splitlines()
    collected = [int(match[1]) for line in lines
                 if (match := re.fullmatch(r'collected (\d+) items?', line.strip()))]
    if collected != [sum(counts.values())]:
        raise ValueError('junit-terminal-collection')
    last = next((line.strip() for line in reversed(lines) if line.strip()), '')
    summary = re.fullmatch(r'=+\s*(.+?)\s+in [0-9.]+s(?: \([^)]*\))?\s*=+', last)
    if summary is None:
        raise ValueError('junit-terminal-summary')
    observed = dict.fromkeys(counts, 0)
    seen: set[str] = set()
    for field in summary[1].split(', '):
        match = re.fullmatch(r'(\d+) (passed|failed|errors?|skipped|warnings?|subtests? passed)', field)
        if match is None:
            raise ValueError('junit-terminal-summary')
        key = 'errors' if match[2] == 'error' else match[2]
        if key in ('warning', 'warnings'):
            continue
        if key in ('subtest passed', 'subtests passed'):
            if subtests is None or int(match[1]) != subtests or 'subtests' in seen:
                raise ValueError('junit-terminal-subtests')
            seen.add('subtests')
            continue
        if key in seen:
            raise ValueError('junit-terminal-summary')
        seen.add(key)
        observed[key] = int(match[1])
    if observed != counts:
        raise ValueError('junit-terminal-counts')
    return hashlib.sha256(raw).hexdigest()
