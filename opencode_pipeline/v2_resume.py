"""Resume remote work on exact Git objects, without another model call."""
from __future__ import annotations

import hashlib
import json
import secrets
from pathlib import Path
from typing import Any

from .v2_docker import Docker
from .v2_image_lock import load_lock, load_runtime_manifest
from .v2_progress import ProgressCallback, emit
from .v2_real_git import git, inventory, prepare
from .v2_recovery import durable
from .v2_run_state import RunJournal
from .v2_test_sandbox import run_tests_v2, valid_test_timeout
from .v2_worktree_guard import pack_tree


def integrate(source: Path, head: str, target: str, *, resolution: str | None = None) -> str:
    """Integrate the exact two heads, with an optional operator-approved resolution.

    Git handles ordinary divergence automatically. For content conflicts only,
    a trusted operator may supply an exact two-parent resolution commit. The
    automatic merge tree remains authoritative outside the conflicted paths.
    No arbitrary conflict choice, destructive rebase or model call is made.
    """
    from .v2_output_guard import MAX_ARCHIVE
    from .v2_real_git import OID, git_status
    from .v2_test_profiles import protected_edit
    if not OID.fullmatch(head) or not OID.fullmatch(target) or (resolution is not None and not OID.fullmatch(resolution)):
        raise ValueError('resume-merge-identity')
    if git(source, 'merge-base', head, target).decode().strip() == target:
        if resolution is not None:
            raise ValueError('resume-resolution-not-needed')
        return head
    code, raw = git_status(source, 'merge-tree', '--write-tree', '-z', head, target, limit=MAX_ARCHIVE)
    fields = raw.split(b'\0')
    tree = fields[0].decode('ascii', 'strict')
    if code not in (0, 1) or not OID.fullmatch(tree):
        raise ValueError('resume-merge-tree-invalid')
    if code == 0:
        if resolution is not None:
            raise ValueError('resume-resolution-not-needed')
        merged = git(source, 'commit-tree', tree, '-p', head, '-p', target, '-m', 'OpenCode V2: integrate updated target').decode().strip()
    else:
        if resolution is None:
            raise ValueError('resume-merge-conflict')
        stages: dict[str, dict[bytes, bytes]] = {}
        # NUL-delimited stage records precede the informational messages.
        for field in fields[1:]:
            if not field:
                break
            meta, path = field.split(b'\t', 1)
            mode, blob, stage = meta.split()
            name = path.decode('utf-8', 'strict')
            if (mode not in (b'100644', b'100755') or not OID.fullmatch(blob.decode('ascii'))
                    or stage not in (b'1', b'2', b'3') or protected_edit(name)
                    or stage in stages.get(name, {})):
                raise ValueError('resume-resolution-conflict-type')
            stages.setdefault(name, {})[stage] = mode
        if not stages or any(set(s) != {b'1', b'2', b'3'} or len(set(s.values())) != 1 for s in stages.values()):
            raise ValueError('resume-resolution-conflict-type')
        if git(source, 'rev-list', '--parents', '-n', '1', resolution).decode().split() != [resolution, head, target]:
            raise ValueError('resume-resolution-parents')
        resolved = inventory(source, resolution)
        for name, modes in stages.items():
            if resolved.get(name) != int(modes[b'1'][-3:], 8):
                raise ValueError('resume-resolution-mode-or-delete')
            blob = git(source, 'show', resolution + ':' + name, limit=MAX_ARCHIVE)
            if any(line.startswith((b'<<<<<<< ', b'||||||| ', b'=======', b'>>>>>>> ')) for line in blob.splitlines()):
                raise ValueError('resume-resolution-markers')
        changed = {p.decode('utf-8', 'strict') for p in git(source, 'diff', '--no-ext-diff', '--no-renames', '--name-only', '-z', tree, resolution, limit=MAX_ARCHIVE).split(b'\0') if p}
        if not changed <= set(stages):
            raise ValueError('resume-resolution-outside-conflicts')
        merged = resolution
    inventory(source, merged)
    # The synthetic object must be reachable for the local explicit fetch.
    git(source, 'update-ref', 'refs/heads/v2-local-integration', merged)
    return merged


def retest(source: Path, commit: str, out: Path, lock: Path, seccomp: Path, scanner: Path, scanner_sha: str, *, target_commit: str, test_profile: str, timeout: int, runtime_unqualified: bool, progress: ProgressCallback | None) -> dict[str, Any]:
    """Recheck an interrupted push on the exact current tree. No inference."""
    if not valid_test_timeout(timeout):
        raise ValueError('invalid-test-timeout')
    emit(progress, 'ADMISSION')
    prepare(source, commit, out, scanner, scanner_sha)
    images = (load_runtime_manifest(lock, seccomp, scanner, scanner_sha)
              if runtime_unqualified else load_lock(lock, seccomp, scanner, scanner_sha))['images']
    docker = Docker()
    for image in images.values():
        docker.image(image['image_id'])
    repo = out / 'candidate'
    raw, baseline = pack_tree(repo, exclude_generated=True)
    emit(progress, 'TESTS')
    rid = secrets.token_hex(12)
    with RunJournal(out / rid, rid) as journal:
        result = run_tests_v2(repo, test_profile, timeout, docker=docker, images=images, seccomp=seccomp, scanner=scanner, scanner_sha=scanner_sha, journal=journal)
    if pack_tree(repo, exclude_generated=True)[1] != baseline or git(repo, 'rev-parse', 'HEAD').decode().strip() != commit or git(repo, 'status', '--porcelain', '-z'):
        raise ValueError('resume-tested-tree-changed')
    report = dict(status='PASS' if result.exit_code == 0 else 'FAIL', test_exit=result.exit_code,
                  commit_before=target_commit, commit_after=commit, production_ready=False, published=False,
                  provider_called=False, resumed_publication=True, final_tree_sha256=hashlib.sha256(raw).hexdigest(),
                  test_reports=[{'kind':'tests','status':'PASS' if result.exit_code == 0 else 'FAIL',
                                 'exit':result.exit_code,'text':result.stdout+'\n'+result.stderr}])
    durable(out/'resume-tests.json', json.dumps(report,sort_keys=True).encode())
    return report
