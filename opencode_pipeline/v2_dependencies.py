"""Offline, explicitly approved dependency bundles. No installer or network."""
from __future__ import annotations

import hashlib
from pathlib import Path

from .v2_confinement import classify_name
from .v2_docker import Docker, WorkVolume
from .v2_run_state import RunJournal
from .v2_staging import scan_archive
from .v2_worktree_guard import pack_tree


def bundle(repo: Path, lockfile: str, prepared: Path, lock_sha: str, bundle_sha: str,
           *, authorized: bool) -> bytes:
    if not authorized or classify_name(lockfile) != 'keep' or repo.resolve() != repo or prepared.resolve() != prepared:
        raise ValueError('dependency-authorization-or-path')
    _, source = pack_tree(repo, exclude_generated=True)
    if source['manifest'].get(lockfile) != lock_sha:
        raise ValueError('dependency-lock-mismatch')
    raw, _ = pack_tree(prepared)
    if hashlib.sha256(raw).hexdigest() != bundle_sha:
        raise ValueError('dependency-bundle-mismatch')
    return raw


def load_bundle(raw: bytes, docker: Docker, journal: RunJournal, helper: str, seccomp: Path,
                scanner: Path, scanner_sha: str) -> WorkVolume:
    if scan_archive(raw, scanner, scanner_sha)['status'] != 'PASS':
        raise ValueError('dependency-secret-scan')
    return WorkVolume(docker, journal, helper, seccomp, raw)


def discard_bundle(volume: WorkVolume, expected: bytes, scanner: Path, scanner_sha: str) -> None:
    from .v2_output_guard import file_modes, manifest, validate_archive
    journal = volume.journal
    journal.transition('RUNNING')
    journal.transition('EXITED')
    journal.transition('EXPORTING')
    raw = volume.export()
    a, b = validate_archive(expected), validate_archive(raw)
    if manifest(a) != manifest(b) or file_modes(a) != file_modes(b) or scan_archive(raw, scanner, scanner_sha)['status'] != 'PASS':
        journal.transition('FAILED_RETAINED')
        raise ValueError('dependency-content-changed')
    journal.transition('VERIFIED', evidence_sha256=hashlib.sha256(raw).hexdigest())
    volume.remove_verified()
