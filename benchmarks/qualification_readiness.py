"""V2-L16 inventory only. No report produced here can authorize a release."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
from pathlib import Path

from benchmarks.integration_readiness import MAX_SOURCE, artifact
from opencode_pipeline.git_ops import UnsafeGitConfig
from scripts.safe_git import ArchiveWithoutGit, GitUnavailable, read_git

COMMON = ('pa-source', 'n8n-exports', 'contracts', 'policy', 'v1-image-identity',
          'v1-lockfile', 'full-suite', 'e2e-recipe', 'security-canaries',
          'budget-reconciliation', 'dependency-recipe', 'parallel-audit-benchmark',
          'inter-repo-isolation', 'rollback-rehearsal', 'human-decision')
V2 = ('v2-lockfile', 'v2-image-identity', 'v2-runtime-recipe', 'v2-event-fixtures',
      'v2-ecc-parity', 'v1-v2-benchmark', 'v2-confinement-attestation',
      'v2-campaign-manifest', 'v2-independent-session-audit', 'v2-cgroup-proof')


_IGNORED = frozenset({'.git', '__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache'})


def content_manifest(repo: Path) -> str:
    """Identity only, never provenance. Bound file count and total bytes."""
    records: list[tuple[str, str]] = []
    entries = 0
    total = 0
    if not repo.is_dir() or repo.absolute() != repo.resolve():
        raise ValueError('Expected a local archive directory without symbolic path components')
    pending = [repo]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as listing:
            for entry in listing:
                entries += 1
                if entries > 100000:
                    raise ValueError('Archive exceeds manifest entry limit')
                if entry.is_symlink():
                    raise ValueError('Symbolic links are not allowed in archive manifests')
                if entry.name in _IGNORED or entry.name.endswith('.pyc'):
                    continue
                path = Path(entry.path)
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError('Archive contains non-regular file')
                if total + info.st_size > MAX_SOURCE:
                    raise ValueError('Archive exceeds manifest byte limit')
                digest = hashlib.sha256()
                size = 0
                # Reject symlink substitution at the final path component.
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, 'rb') as stream:
                    current = os.fstat(stream.fileno())
                    if not stat.S_ISREG(current.st_mode) or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                        raise ValueError('Archive changed during manifest read')
                    while chunk := stream.read(65536):
                        size += len(chunk)
                        total += len(chunk)
                        if total > MAX_SOURCE or size > info.st_size:
                            raise ValueError('Archive grew beyond manifest limit')
                        digest.update(chunk)
                    final = os.fstat(stream.fileno())
                    if size != info.st_size or final.st_mtime_ns != info.st_mtime_ns:
                        raise ValueError('Archive changed during manifest read')
                records.append((path.relative_to(repo).as_posix(), digest.hexdigest()))
    manifest = hashlib.sha256()
    for name, file_hash in sorted(records):
        manifest.update(name.encode('utf-8') + b'\0' + file_hash.encode('ascii') + b'\0')
    return manifest.hexdigest()


def inventory(repo: Path, runtime: str, inputs: dict[str, Path]) -> dict:
    if runtime not in ('v1', 'v2'):
        raise ValueError('unknown candidate runtime')
    required = COMMON + (V2 if runtime == 'v2' else ())
    if not set(inputs) <= set(required):
        raise ValueError('unknown evidence category')
    revision: str | None
    clean: bool | None
    manifest: str | None = None
    reason = 'Evidence provenance, contents, acceptance and rollback require independent review.'
    try:
        revision = read_git(repo, 'rev-parse', '--verify', 'HEAD').strip()
        if not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', revision):
            raise GitUnavailable('Invalid Git revision')
        clean = not read_git(repo, 'status', '--porcelain', '--untracked-files=normal')
        identity = 'git-checkout'
    except ArchiveWithoutGit:
        revision, clean = None, None
        identity = 'archive-sans-git'
        manifest = content_manifest(repo)
        reason = 'Archive without .git: content identity only, provenance not verified; clone or initialize a reviewed checkout.'
    rows = []
    for kind in required:
        if kind not in inputs:
            rows.append({'kind': kind, 'state': 'missing'})
        else:
            rows.append({**artifact(inputs[kind], MAX_SOURCE, kind), 'state': 'unverified'})
    # A copied artifact or self-asserted report never satisfies a criterion.
    return {'schema': 1, 'mode': 'qualification-inventory-only', 'runtime': runtime,
            'revision': revision, 'clean_worktree': clean, 'evidence': rows,
            'identity': identity, 'content_manifest_sha256': manifest, 'provenance': 'non_verifiee',
            'missing': [row['kind'] for row in rows if row['state'] == 'missing'],
            'decision': 'no-go', 'production_ready': False,
            'reason': reason}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--runtime', choices=('v1', 'v2'), required=True)
    parser.add_argument('--evidence', nargs=2, action='append', default=[], metavar=('KIND', 'PATH'))
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    inputs = {kind: Path(path) for kind, path in args.evidence}
    if len(inputs) != len(args.evidence):
        parser.error('duplicate evidence category')
    try:
        report = inventory(args.repo, args.runtime, inputs)
        with args.out.open('x', encoding='utf-8') as stream:
            json.dump(report, stream, indent=2)
            stream.write('\n')
    except (GitUnavailable, UnsafeGitConfig, ValueError, OSError) as exc:
        parser.exit(1, f'Qualification refused: {exc}\n')


if __name__ == '__main__':
    main()
