"""Explicit terminal retention cleanup. Never deletes a live run or an unknown resource."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_docker import Docker
from opencode_pipeline.v2_run_state import RunJournal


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
                # Restrict to resources with this exact run label. Never touch
                # a nonkeeper live container, even in a stale terminal journal.
                names = docker.command('ps', '-a', '--filter', 'label=pl2.run='+rid, '--format', '{{.Names}}').decode().splitlines()
                keeper = 'pl2-' + rid + '-keeper'
                for name in names:
                    row = docker.inspect('inspect', name)
                    if row['Config'].get('Labels', {}).get('pl2.run') != rid or not name.startswith('pl2-' + rid + '-'):
                        raise ValueError('resource-label-mismatch')
                    if name != keeper and row['State']['Running']:
                        raise ValueError('nonkeeper-still-running')
                for name in names:
                    docker.remove(name)
                volumes = docker.command('volume', 'ls', '--filter', 'label=pl2.run='+rid, '--format', '{{.Name}}').decode().splitlines()
                if any(v != 'pl2-'+rid for v in volumes):
                    raise ValueError('unknown-volume')
                for volume in volumes:
                    docker.command('volume', 'rm', volume)
                nets = docker.command('network', 'ls', '--filter', 'label=pl2.run='+rid, '--format', '{{.Name}}').decode().splitlines()
                if any(n != 'pl2-'+rid+'-net' for n in nets):
                    raise ValueError('unknown-network')
                for network in nets:
                    if docker.inspect('network', 'inspect', network).get('Containers'):
                        raise ValueError('network-not-empty')
                    docker.command('network', 'rm', network)
                if state == 'VERIFIED':
                    journal.transition('REMOVED')
                rows.append({'run_id': rid, 'status': 'REMOVED', 'prior_state': state})
        except (OSError, RuntimeError, ValueError, KeyError):
            rows.append({'run_id': rid, 'status': 'REFUSED'})
    return {'status': 'PASS' if all(r['status'] == 'REMOVED' for r in rows) else 'FAIL', 'runs': rows, 'qualified': False}
