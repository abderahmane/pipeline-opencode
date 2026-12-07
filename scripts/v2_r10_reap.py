"""Explicit terminal retention cleanup. Never deletes a live run or unknown resource."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_docker import Docker
from opencode_pipeline.v2_run_state import RunJournal


def remove_terminal(docker: Docker, journal: RunJournal) -> None:
    state, rid = journal.row['state'], journal.run_id
    if state not in ('VERIFIED', 'ABORTED', 'FAILED_RETAINED', 'LOST'):
        raise ValueError('nonterminal-run')
    names = docker.command('ps', '-a', '--filter', 'label=pl2.run='+rid, '--format', '{{.Names}}').decode().splitlines()
    volumes = docker.command('volume', 'ls', '--filter', 'label=pl2.run='+rid, '--format', '{{.Name}}').decode().splitlines()
    nets = docker.command('network', 'ls', '--filter', 'label=pl2.run='+rid, '--format', '{{.Name}}').decode().splitlines()
    if any(v != 'pl2-'+rid for v in volumes) or any(n != 'pl2-'+rid+'-net' for n in nets):
        raise ValueError('unknown-resource')
    keeper = 'pl2-' + rid + '-keeper'
    for name in names:
        row = docker.inspect('inspect', name)
        if (row['Config'].get('Labels') or {}).get('pl2.run') != rid or not name.startswith('pl2-' + rid + '-'):
            raise ValueError('resource-label-mismatch')
        if name != keeper and row['State']['Running']:
            raise ValueError('nonkeeper-still-running')
    for volume in volumes:
        if (docker.inspect('volume', 'inspect', volume).get('Labels') or {}).get('pl2.run') != rid:
            raise ValueError('volume-label')
    for network in nets:
        row = docker.inspect('network', 'inspect', network)
        if (row.get('Labels') or {}).get('pl2.run') != rid or any(v.get('Name') not in names for v in (row.get('Containers') or {}).values()):
            raise ValueError('network-membership')
    for name in names:
        docker.remove(name)
    for volume in volumes:
        docker.command('volume', 'rm', volume)
    for network in nets:
        docker.command('network', 'rm', network)
    if state == 'VERIFIED':
        journal.transition('REMOVED')


def reap(root: Path, *, ttl_days: int = 7) -> dict[str, Any]:
    if root.is_symlink() or not root.is_dir() or not 1 <= ttl_days <= 90:
        raise ValueError('retention-input')
    docker = Docker()
    rows = []
    for path in sorted(root.rglob('run-state.json')):
        rid = path.parent.name
        try:
            with RunJournal(path.parent, rid, resume=True) as journal:
                state = journal.row['state']
                if state not in ('VERIFIED', 'ABORTED', 'FAILED_RETAINED', 'LOST'):
                    continue
                if state != 'VERIFIED' and time.time() - float(journal.row.get('updated_at', time.time())) < ttl_days*86400:
                    continue
                remove_terminal(docker, journal)
                rows.append({'run_id': rid, 'status': 'REMOVED', 'prior_state': state})
        except (OSError, RuntimeError, ValueError, KeyError):
            rows.append({'run_id': rid, 'status': 'REFUSED'})
    return {'status': 'PASS' if all(r['status'] == 'REMOVED' for r in rows) else 'FAIL', 'runs': rows, 'qualified': False}
