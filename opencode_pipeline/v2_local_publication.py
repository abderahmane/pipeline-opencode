"""Operator-owned, local-only publication recovery. Never invokes a model.

A checkpoint is deliberately not uploaded by the hosted workflow: it refers to
private source objects. The caller must retain the private original run folder.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

from .v2_real_git import OID, git
from .v2_recovery import durable
from .v2_test_profiles import PROFILES

CHECKPOINT = 'publication-checkpoint.json'
FIELDS = ('scope', 'status', 'test_exit', 'commit_before', 'commit_after',
          'final_tree_sha256', 'changed', 'review_bundle')


def digest(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def save_checkpoint(out: Path, result: dict, base: str, project: str, target: str, issue: dict, branch: str, test_profile: str) -> None:
    if test_profile not in PROFILES:
        raise ValueError('local-publication-test-profile')
    row = {'schema': 'v2-local-publication/1', 'base': base, 'project': project,
           'target': target, 'issue_project': issue['project'], 'iid': issue['iid'],
           'issue_sha256': digest(issue), 'branch': branch, 'test_profile': test_profile,
           'runtime_unqualified': result.get('image_qualification') == 'NOT_PERFORMED',
           'result': {key: result[key] for key in FIELDS}}
    durable(out / CHECKPOINT, json.dumps(row, sort_keys=True).encode())


def private_directory(path: Path) -> None:
    info = path.lstat()
    if (path.resolve() != path or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError('local-publication-private-directory')


def read_checkpoint(root: Path) -> dict:
    private_directory(root)
    private_directory(root / 'candidate')
    with os.fdopen(os.open(root / CHECKPOINT, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
        info = os.fstat(f.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 1024 * 1024):
            raise ValueError('local-publication-checkpoint-permissions')
        row = json.loads(f.read(1024 * 1024 + 1))
    if not isinstance(row, dict) or row.get('schema') != 'v2-local-publication/1' or row.get('test_profile') not in PROFILES or type(row.get('runtime_unqualified')) is not bool:
        raise ValueError('local-publication-checkpoint-schema')
    return row


def recover(root: Path, out: Path, lock: Path, seccomp: Path, scanner: Path,
            scanner_sha: str, *, base: str, gitlab_key: Path, authors: tuple[str, ...],
            authorized: bool, timeout: int = 120, runtime_unqualified: bool = False) -> dict:
    from scripts.v2_actions import previous_work

    from . import v2_real_publish as pub
    from .v2_resume import retest
    if authorized is not True:
        raise ValueError('local-publication-authorization')
    if (root == out or root in out.parents or out in root.parents or out.exists()
            or root == gitlab_key or root in gitlab_key.parents or out == gitlab_key
            or out in gitlab_key.parents):
        raise ValueError('local-publication-path')
    row = read_checkpoint(root)
    from .gitlab_url import normalize_gitlab_url
    if normalize_gitlab_url(base) != row['base']:
        raise ValueError('local-publication-gitlab-url-mismatch')
    if runtime_unqualified and not row['runtime_unqualified']:
        raise ValueError('local-publication-qualification-downgrade')
    result = row['result']
    before, after = pub.verified_candidate(root, result)
    if not OID.fullmatch(before) or not OID.fullmatch(after):
        raise ValueError('local-publication-commit')
    branch = f'opencode-v2/issue-{row["iid"]}-{after[:16]}'
    if row['branch'] != branch or branch == row['target']:
        raise ValueError('local-publication-branch')
    pub.branch_path(row['project'], branch)
    pub.branch_path(row['project'], row['target'])
    token = pub.private_key(gitlab_key)
    api = pub.GitLab(base, token)
    issue = pub.issue_snapshot(api, row['issue_project'], row['iid'], authors)
    def check_remote() -> None:
        if (digest(pub.issue_snapshot(api, row['issue_project'], row['iid'], authors)) != row['issue_sha256']
                or pub.branch_commit(api, row['project'], row['target']) != before):
            raise ValueError('local-publication-issue-or-target-changed')
        if (previous_work(api, row['project'], row['iid'], row['target']) is not None
                or pub.branch_commit(api, row['project'], branch, missing=True) is not None):
            raise ValueError('local-publication-use-remote-recovery')
    check_remote()
    # No worktree from the previous run is executed directly. Stage its exact
    # committed object afresh, scan and test it in the existing sandbox.
    tested = retest(root / 'candidate', after, out, lock, seccomp, scanner, scanner_sha,
                    target_commit=before, test_profile=row['test_profile'], timeout=timeout,
                    runtime_unqualified=runtime_unqualified, progress=None)
    if tested['status'] != 'PASS':
        return tested
    if (tested['commit_after'] != after or tested['commit_before'] != before
            or tested['final_tree_sha256'] != result['final_tree_sha256']
            or git(out / 'candidate', 'rev-parse', 'HEAD').decode().strip() != after):
        raise ValueError('local-publication-retest-identity')
    check_remote()
    return pub.publish_checked(api, token, out, tested, row['project'], row['target'],
                               issue, authors, branch, before, after, before, None)
