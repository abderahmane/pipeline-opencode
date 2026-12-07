"""Recover verified private synthetic worktrees without rerunning the agent.

A checkpoint is written only after independent session and gateway evidence and
before applying any output. Unproved runs are aborted, never promoted or replayed
silently. The trusted operator owns the private evidence directory.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .v2_apply import apply_verified
from .v2_docker import Docker, DockerError, WorkVolume
from .v2_image_lock import load_lock, sha
from .v2_output_guard import MAX_ARCHIVE, inspect_export, validate_archive
from .v2_run_state import RunJournal
from .v2_staging import scan_archive
from .v2_worktree_guard import pack_tree


def durable(path: Path, raw: bytes) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'wb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def checkpoint(journal: RunJournal, baseline: dict[str, Any], evidence: dict[str, Any],
               exported: bytes, lock_key: str) -> str:
    if journal.row['state'] != 'EXPORTING' or len(exported) > MAX_ARCHIVE:
        raise ValueError('checkpoint-state-or-size')
    # This checkpoint is specifically the synthetic fixture. Never save a raw
    # gateway token or an unreviewed export in the report directory.
    rows = {e.name: e.data for e in validate_archive(exported) if e.data is not None}
    if set(rows) != {'canary.txt'} or rows['canary.txt'] not in (b'amber', b'green'):
        raise ValueError('checkpoint-fixture')
    if evidence.get('session', {}).get('status') != 'PASS' or evidence.get('guard', {}).get('ok') is not True:
        raise ValueError('checkpoint-proof')
    from .v2_gateway_run import verify_ledger
    verify_ledger(evidence['ledger'])
    durable(journal.root / 'verified-export.tar', exported)
    durable(journal.root / 'evidence.json', json.dumps(evidence, sort_keys=True).encode())
    row = {'schema': 'r10-recovery/1', 'run_id': journal.run_id, 'lock_key': lock_key,
           'baseline': baseline, 'export_sha256': sha(journal.root / 'verified-export.tar'),
           'evidence_sha256': sha(journal.root / 'evidence.json')}
    if evidence.get('export_sha256') != row['export_sha256']:
        raise ValueError('checkpoint-export-digest')
    path = journal.root / 'checkpoint.json'
    durable(path, json.dumps(row, sort_keys=True).encode())
    journal.record(checkpoint_sha256=sha(path))
    return sha(journal.root / 'evidence.json')


def read_checkpoint(journal: RunJournal, lock_key: str) -> tuple[dict[str, Any], bytes]:
    path = journal.root / 'checkpoint.json'
    if sha(path) != journal.row.get('checkpoint_sha256'):
        raise ValueError('checkpoint-digest')
    row = json.loads(path.read_text())
    archive = journal.root / 'verified-export.tar'
    if (row.get('schema') != 'r10-recovery/1' or row.get('run_id') != journal.run_id
            or row.get('lock_key') != lock_key or archive.stat().st_size > MAX_ARCHIVE
            or sha(archive) != row.get('export_sha256')
            or sha(journal.root / 'evidence.json') != row.get('evidence_sha256')):
        raise ValueError('checkpoint-binding')
    return row, archive.read_bytes()


def complete(journal: RunJournal, worktree: Path, lock_key: str, scanner: Path, scanner_sha: str) -> None:
    row, raw = read_checkpoint(journal, lock_key)
    if scan_archive(raw, scanner, scanner_sha)['status'] != 'PASS':
        raise ValueError('recovery-secret-scan')
    baseline = row['baseline']
    guard = inspect_export(raw, baseline['manifest'], baseline_modes=baseline['modes'])
    if guard.get('ok') is not True or guard.get('changed') != ['canary.txt'] or guard.get('removed'):
        raise ValueError('recovery-guard')
    _, current = pack_tree(worktree, exclude_generated=True)
    # Either the edit was not applied, or it was fully applied before crash.
    # An unexpected/intermediate host state never gets overwritten.
    if all(current[k] == baseline[k] for k in ('manifest', 'modes')):
        apply_verified(worktree, raw, baseline)
    elif any(current[k] != guard[k] for k in ('manifest', 'modes')):
        raise ValueError('recovery-worktree-diverged')
    journal.transition('VERIFIED', evidence_sha256=row['evidence_sha256'])


def recover(root: Path, lock_path: Path, seccomp: Path, scanner: Path, scanner_sha: str) -> dict[str, Any]:
    """Explicit recovery of one private pilot directory, no provider or Git calls."""
    lock = load_lock(lock_path, seccomp, scanner, scanner_sha)
    docker = Docker()
    worktree = root / 'synthetic-repo'
    if root.resolve() != root or not worktree.is_dir() or worktree.resolve() != worktree:
        raise ValueError('recovery-root')
    rows = []
    # Process descendants first. Independent readers have their own run IDs
    # and cannot have an applicable worktree checkpoint.
    for path in sorted(root.rglob('run-state.json'), key=lambda p: (-len(p.parts), str(p))):
        rid = path.parent.name
        try:
            with RunJournal(path.parent, rid, resume=True) as journal:
                state = journal.row['state']
                if state in ('REMOVED', 'ABORTED', 'FAILED_RETAINED', 'LOST'):
                    continue
                # Only stop resources with exact run identity; keep the keeper mounted.
                names = docker.command('ps', '-a', '--filter', 'label=pl2.run='+rid, '--format', '{{.Names}}').decode().splitlines()
                for name in names:
                    item = docker.inspect('inspect', name)
                    if not name.startswith('pl2-'+rid+'-') or (item['Config'].get('Labels') or {}).get('pl2.run') != rid:
                        raise ValueError('recovery-resource-identity')
                for name in names:
                    if name != 'pl2-'+rid+'-keeper':
                        docker.remove(name)
                if state == 'VERIFIED':
                    # Normal reap handles already removed resources idempotently.
                    from scripts.v2_r10_reap import remove_terminal
                    remove_terminal(docker, journal)
                elif path.parent.parent == root and state == 'EXPORTING' and journal.row.get('checkpoint_sha256'):
                    try:
                        volume = WorkVolume.attach(docker, journal, lock['images']['helper']['image_id'], seccomp)
                    except (DockerError, OSError, ValueError, KeyError):
                        journal.transition('LOST')
                        rows.append({'run_id': rid, 'prior_state': state, 'state': 'LOST'})
                        continue
                    try:
                        _, expected = read_checkpoint(journal, lock['content_key'])
                        current = volume.export()
                        if current != expected:
                            # Tar metadata can differ: compare validated contents/modes.
                            from .v2_output_guard import file_modes, manifest
                            actual = validate_archive(current)
                            entries = validate_archive(expected)
                            if manifest(actual) != manifest(entries) or file_modes(actual) != file_modes(entries):
                                raise ValueError('recovery-volume-diverged')
                        complete(journal, worktree, lock['content_key'], scanner, scanner_sha)
                    except (OSError, RuntimeError, ValueError, KeyError):
                        # A corrupted/unavailable checkpoint cannot be applied or
                        # remain a nonterminal orphan. Retain it for the TTL.
                        if journal.row['state'] == 'EXPORTING':
                            journal.transition('FAILED_RETAINED')
                        rows.append({'run_id': rid, 'prior_state': state, 'state': journal.row['state']})
                        continue
                    from scripts.v2_r10_reap import remove_terminal
                    remove_terminal(docker, journal)
                else:
                    # No verified checkpoint: the session or export is unproved.
                    # Preserve evidence, require a new explicitly authorized run.
                    try:
                        WorkVolume.attach(docker, journal, lock['images']['helper']['image_id'], seccomp)
                    except (DockerError, OSError, ValueError, KeyError):
                        journal.transition('LOST')
                    else:
                        journal.transition('ABORTED')
                rows.append({'run_id': rid, 'prior_state': state, 'state': journal.row['state']})
        except (OSError, RuntimeError, ValueError, KeyError):
            rows.append({'run_id': rid, 'state': 'REFUSED'})
    return {'status': 'PASS' if all(r['state'] == 'REMOVED' for r in rows) else 'FAIL',
            'runs': rows, 'qualified': False, 'production_ready': False}
