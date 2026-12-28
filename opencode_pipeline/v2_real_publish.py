"""Explicit GitLab issue admission and create-only draft MR publication.

Host-only credentials; one pinned issue, project, target and verified commit.
Bounded retries for GET only; no automatic replay of writes or qualification claims.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal, TypedDict, overload
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from opencode_pipeline.operational_limits import setting

from .gitlab_url import normalize_gitlab_url, valid_web_url
from .v2_progress import ProgressCallback, emit
from .v2_real_flow import private_key as private_key
from .v2_real_flow import run
from .v2_real_git import OID, git
from .v2_recovery import durable
from .v2_test_sandbox import valid_test_timeout
from .v2_worktree_guard import pack_tree


class _RunOptions(TypedDict, total=False):
    runtime_unqualified: bool
    phase_options: dict[str, Any]
    ecc_source: Path | None
    issue: dict[str, Any]
    checkpoint_binding: dict[str, Any]
    resume_candidate: Path


class _DraftOptions(TypedDict, total=False):
    resume_work: dict[str, Any]
    test_profile: str


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class GitLab:
    def __init__(self, base: str, token: str):
        self.base = normalize_gitlab_url(base)
        self._token = token
        self._opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, path: str, body: dict | None = None, *, missing: bool = False,
                method: str | None = None) -> Any:
        method = method or ('GET' if body is None else 'POST')
        if method not in ('GET', 'POST', 'PUT') or (method == 'GET') != (body is None):
            raise ValueError('real-gitlab-method')
        req = Request(self.base + '/api/v4/' + path,
                      data=None if body is None else json.dumps(body).encode(),
                      headers={'PRIVATE-TOKEN': self._token, 'Content-Type': 'application/json'},
                      method=method)

        attempts = (
            setting('v2_real_publish.http_attempts', 3)
            if method == 'GET' else 1
        )
        delay = setting('v2_real_publish.retry_delay', 5)

        for attempt in range(1, attempts + 1):
            wait: float = delay * attempt
            try:
                with self._opener.open(
                    req,
                    timeout=setting(
                        'v2_real_publish.http_timeout', 25
                    ),
                ) as response:
                    raw = response.read(1024 * 1024 + 1)
                    if len(raw) > 1024 * 1024:
                        raise ValueError(
                            'real-gitlab-response-size'
                        )
                    return json.loads(raw)

            except HTTPError as exc:
                if missing and exc.code == 404:
                    return None

                if (
                    exc.code not in (408, 429, 500, 502, 503, 504)
                    or attempt == attempts
                ):
                    raise ValueError(
                        'real-gitlab-http-' + str(exc.code)
                    ) from None

                reason = f'HTTP-{exc.code}'
                retry_after = exc.headers.get('Retry-After') if exc.headers else None
                if retry_after:
                    try:
                        asked = (int(retry_after) if retry_after.isdecimal()
                                 else (parsedate_to_datetime(retry_after).astimezone(UTC) - datetime.now(UTC)).total_seconds())
                    except (ValueError, TypeError, OverflowError, AttributeError):
                        asked = 0
                    if asked > setting('v2_real_publish.retry_after_max_sec', 60):
                        # Fail rather than violate the server's minimum delay.
                        raise ValueError('real-gitlab-http-' + str(exc.code)) from None
                    wait = max(wait, asked)

            except (URLError, OSError, http.client.IncompleteRead) as exc:
                cause = exc.reason if isinstance(exc, URLError) else exc
                if attempt == attempts or isinstance(cause, ssl.SSLCertVerificationError):
                    raise ValueError(
                        'real-gitlab-transport'
                    ) from None

                reason = type(exc).__name__

            print(
                f'V2 | GitLab retry | '
                f'attempt={attempt}/{attempts} | '
                f'reason={reason}',
                file=sys.stderr,
                flush=True,
            )
            time.sleep(wait)

        raise RuntimeError('real-gitlab-retry-unreachable')


def project_path(project: str) -> str:
    if not re.fullmatch(r'[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*(?:/[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)+', project):
        raise ValueError('real-publish-project')
    return 'projects/' + quote(project, safe='')


def branch_path(project: str, branch: str) -> str:
    if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./-]{0,127}', branch)
            or '..' in branch or '//' in branch or branch.endswith(('/', '.', '.lock'))
            or any(s.startswith('.') or s.endswith('.lock') for s in branch.split('/'))):
        raise ValueError('real-publish-branch')
    return project_path(project) + '/repository/branches/' + quote(branch, safe='')


@overload
def branch_commit(api: GitLab, project: str, branch: str, *, missing: Literal[False] = False) -> str: ...


@overload
def branch_commit(api: GitLab, project: str, branch: str, *, missing: bool) -> str | None: ...


def branch_commit(api: GitLab, project: str, branch: str, *, missing: bool = False) -> str | None:
    row = api.request(branch_path(project, branch), missing=missing)
    if row is None and missing:
        return None
    if not isinstance(row, dict) or row.get('name') != branch:
        raise ValueError('real-publish-branch-identity')
    oid = row.get('commit', {}).get('id')
    if not isinstance(oid, str) or not OID.fullmatch(oid):
        raise ValueError('real-publish-branch-commit')
    return oid


def issue_snapshot(api: GitLab, project: str, iid: int, authors: tuple[str, ...]) -> dict[str, Any]:
    if type(iid) is not int or iid <= 0 or not authors or any(not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', a) for a in authors):
        raise ValueError('real-issue-parameters')
    row = api.request(project_path(project) + '/issues/' + str(iid))
    if not isinstance(row, dict) or row.get('iid') != iid or row.get('state') != 'opened':
        raise ValueError('real-issue-state')
    author = row.get('author', {}).get('username')
    if not isinstance(author, str) or author not in authors:
        raise ValueError('real-issue-author')
    title, description, updated = row.get('title'), row.get('description') or '', row.get('updated_at')
    if (not isinstance(title, str) or not isinstance(description, str) or not isinstance(updated, str) or not title.strip()
            or len(title.encode()) + len(description.encode()) > setting("v2_real_publish.max_issue_bytes", 24000)):
        raise ValueError('real-issue-content')
    return dict(project=project, iid=iid, author=author, title=title, description=description, updated_at=updated)


def push_new(repo: Path, base: str, project: str, branch: str, commit: str, token: str, *, expected: str | None = None) -> None:
    """Only create the nominated branch, with an empty expected remote ref.

    Token is passed to a private askpass subprocess, never URL or arguments.
    The private repo has no remotes. No configured credential helpers or hooks.
    """
    project_path(project)
    branch_path(project, branch)
    if not OID.fullmatch(commit) or (expected is not None and not OID.fullmatch(expected)):
        raise ValueError('real-publish-commit')
    url = normalize_gitlab_url(base) + '/' + project + '.git'
    with tempfile.TemporaryDirectory(prefix='pl2-push-') as tmp:
        helper = Path(tmp) / 'askpass'
        helper.write_text('#!/bin/sh\nprintf "%s\\n" "$PL2_GIT_TOKEN"\n')
        helper.chmod(0o700)
        # Do not inherit proxy, Git trace, credential or configuration variables.
        env = {'PATH': os.defpath, 'HOME': tmp, 'LC_ALL': 'C', 'GIT_CONFIG_NOSYSTEM': '1',
               'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_SYSTEM': '/dev/null',
               'GIT_TERMINAL_PROMPT': '0', 'GIT_ASKPASS': str(helper), 'PL2_GIT_TOKEN': token}
        ref = 'refs/heads/' + branch
        args = ['git', '-C', str(repo), '-c', 'credential.helper=', '-c', 'credential.username=oauth2',
                '-c', 'core.hooksPath=/dev/null', '-c', 'http.followRedirects=false', '-c', 'http.sslVerify=true',
                '-c', 'protocol.allow=never', '-c', 'protocol.https.allow=always', '-c', 'push.gpgSign=false',
                'push', '--no-verify', '--no-follow-tags', '--recurse-submodules=no', '--force-with-lease=' + ref + ':' + (expected or ''), url, commit + ':' + ref]
        try:
            result = subprocess.run(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=90, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError('real-publish-push-uncertain') from None
        if result.returncode:
            raise ValueError('real-publish-push-refused-or-uncertain')


def verified_candidate(out: Path, report: dict[str, Any]) -> tuple[str, str]:
    repo = out / 'candidate'
    qualified = json.loads((out / 'qualification.json').read_text())
    before, after = report.get('commit_before'), report.get('commit_after')
    if (report.get('scope') != 'REAL_EDIT_ONLY_PILOT' or report.get('status') != 'PASS'
            or report.get('test_exit') != 0 or report.get('review_bundle') != 'review.bundle'
            or not isinstance(before, str) or not isinstance(after, str)
            or not OID.fullmatch(before) or not OID.fullmatch(after) or before == after
            or any(report.get(k) != qualified.get(k) for k in ('status', 'test_exit', 'commit_before', 'commit_after', 'final_tree_sha256', 'changed'))
            or git(repo, 'rev-parse', 'HEAD').decode().strip() != after
            or git(repo, 'rev-list', '--parents', '-n', '1', after).decode().split() != [after, before]
            or git(repo, 'status', '--porcelain', '-z') or git(repo, 'remote')):
        raise ValueError('real-publish-unqualified')
    raw, _ = pack_tree(repo, exclude_generated=True)
    if hashlib.sha256(raw).hexdigest() != report.get('final_tree_sha256'):
        raise ValueError('real-publish-tree')
    git(repo, 'bundle', 'verify', str(out / 'review.bundle'))
    return before, after


def issue_run(source: Path, commit: str, out: Path, allowed: tuple[str, ...], lock: Path,
              seccomp: Path, scanner: Path, scanner_sha: str, *, base: str, project: str,
              target: str, issue_project: str, iid: int, authors: tuple[str, ...], gitlab_key: Path,
              publish: bool, authorized: bool, key_file: Path, model: str, egress: str,
              max_calls: int = 12, seconds: int = 180, test_timeout: int = 120,
              ecc_guidance: dict[str, str] | None = None,
              progress: ProgressCallback | None = None,
              ecc_native_proof: Path | None = None, provider_config: Path | None = None,
              test_profile: str = 'python-unittest', new_files: tuple[str, ...] = (),
              max_corrections: int = 1, runtime_unqualified: bool = False,
              review_options: dict | None = None, ecc_source: Path | None = None,
              resume_work: dict | None = None, expected_issue_sha256: str | None = None,
              resume_candidate: Path | None = None) -> dict[str, Any]:
    if authorized is not True or type(publish) is not bool or not OID.fullmatch(commit):
        raise ValueError('real-issue-authorization')
    if not valid_test_timeout(test_timeout):
        raise ValueError('invalid-test-timeout')
    if out.exists() or out.resolve() != out or source.resolve() != source or source in out.parents:
        raise ValueError('real-issue-path')
    if gitlab_key == key_file:
        raise ValueError('real-issue-separate-keys')
    for path in (gitlab_key, key_file):
        if path == source or source in path.parents or path == out or out in path.parents:
            raise ValueError('real-issue-key-location')
    emit(progress, 'ISSUE_ADMISSION')
    project_path(project)
    branch_path(project, target)
    token = private_key(gitlab_key)
    api = GitLab(base, token)
    issue = issue_snapshot(api, issue_project, iid, authors)
    if expected_issue_sha256 is not None and hashlib.sha256(json.dumps(issue,sort_keys=True).encode()).hexdigest()!=expected_issue_sha256:
        raise ValueError('issue-changed-before-agent')
    target_base = resume_work['target_commit'] if resume_work else commit
    if branch_commit(api, project, target) != target_base:
        raise ValueError('real-publish-target-moved')
    if resume_work:
        verify_resume(api, project, target, iid, resume_work, resume_work['head'])
        if resume_work.get('local_commit', commit) != commit or git(source,'merge-base',resume_work['head'],commit).decode().strip()!=resume_work['head']:
            raise ValueError('resume-local-commit-mismatch')
        if git(source,'merge-base',target_base,commit).decode().strip()!=target_base:
            raise ValueError('resume-target-diverged')
    if resume_candidate is not None:
        if resume_work or not runtime_unqualified:
            raise ValueError('acceptance-resume-incompatible-mode')
        from scripts.v2_actions import previous_work
        if previous_work(api, project, iid, target) is not None:
            raise ValueError('acceptance-resume-remote-work-exists')
        if any(resume_candidate == p or resume_candidate in p.parents or p in resume_candidate.parents for p in (out,source,key_file,gitlab_key)):
            raise ValueError('acceptance-resume-path')
    if resume_work and (resume_work.get('mr_iid') is None or resume_work.get('recover_publication') is True):
        from .v2_resume import retest
        result = retest(source,commit,out,lock,seccomp,scanner,scanner_sha,target_commit=target_base,
                        test_profile=test_profile,timeout=test_timeout,runtime_unqualified=runtime_unqualified,progress=progress)
        if result['status'] == 'PASS' and publish:
            emit(progress,'DRAFT_PUBLICATION')
            return publish_recovered(api,token,out,result,project,target,issue,authors,resume_work)
        return result
    task_data: dict[str, Any] = {'issue': issue, 'instruction': 'Implement the requested change within the explicitly admitted files.'}
    phase_options = dict(review_options) if review_options is not None else None
    phase_issue = dict(issue) | {'project':project}
    if phase_options is not None:
        from .v2_issue_criteria import criteria
        phase_issue['criteria'] = criteria(issue['description'])
        if phase_issue['criteria']:
            task_data['acceptance_criteria'] = phase_issue['criteria']
    if ecc_guidance is not None and (phase_options is None or (phase_options.get('ecc_enabled',True) and phase_options.get('tdd',True))):
        task_data['ecc_guidance'] = ecc_guidance
    task = json.dumps(task_data, ensure_ascii=False)
    if token in task:
        raise ValueError('real-issue-credential-in-task')
    from .v2_acceptance_resume import identity
    binding = identity(api.base,project,target,issue,commit,test_profile,allowed,new_files)
    run_options: _RunOptions = {}
    if runtime_unqualified:
        run_options['runtime_unqualified'] = True
    if phase_options is not None:
        run_options['phase_options'] = phase_options
        run_options['ecc_source'] = ecc_source
        run_options['issue'] = phase_issue
        if runtime_unqualified:
            run_options['checkpoint_binding'] = binding
    if resume_candidate is not None:
        run_options['resume_candidate'] = resume_candidate
    result = run(source, commit, out, task, allowed, lock, seccomp, scanner, scanner_sha,
                 key_file=key_file, model=model, egress=egress, authorized=authorized,
                 max_calls=max_calls, seconds=seconds, test_timeout=test_timeout, progress=progress,
                 ecc_native_proof=ecc_native_proof, provider_config=provider_config, test_profile=test_profile, new_files=new_files, max_corrections=max_corrections,
                 **run_options)
    if result.get('status') == 'PASS' and runtime_unqualified and review_options is not None and ecc_source is not None and 'review_reports' not in result:
        from .v2_review_reports import reviews
        try:
            result['review_reports'] = reviews(source, out, result, lock, seccomp, scanner, scanner_sha,
                provider_config=provider_config, ecc_source=ecc_source, model=model, egress=egress,
                key=private_key(key_file), gitlab_token=token, options=review_options, progress=progress)
        except Exception as exc:
            result['review_reports'] = [{'kind':k,'status':'UNAVAILABLE','reason':type(exc).__name__} for k in ('review','security','shield')]
    if result.get('status') != 'PASS' or not publish:
        return result
    emit(progress, 'DRAFT_PUBLICATION')
    draft_options: _DraftOptions = {}
    if resume_work:
        draft_options['resume_work'] = resume_work
    if test_profile != 'python-unittest':
        draft_options['test_profile'] = test_profile
    return publish_draft(api, token, out, result, project, target, issue, authors, **draft_options)


def verify_resume(api: GitLab, project: str, target: str, iid: int,
                  work: dict[str, Any], commit: str) -> None:
    branch = work['branch']
    branch_path(project,branch)
    if not branch.startswith(f'opencode-v2/issue-{iid}-') or branch == target or work['head'] != commit or branch_commit(api,project,branch) != commit:
        raise ValueError('resume-branch-changed')
    mr_iid = work.get('mr_iid')
    if mr_iid is not None:
        if type(mr_iid) is not int or mr_iid <= 0:
            raise ValueError('resume-mr-identity')
        mr = api.request(project_path(project)+'/merge_requests/'+str(mr_iid))
        if (mr.get('iid')!=mr_iid or mr.get('source_branch')!=branch or mr.get('target_branch')!=target
                or mr.get('state')!='opened' or mr.get('sha')!=commit):
            raise ValueError('resume-mr-changed')


def publish_draft(api: GitLab, token: str, out: Path, result: dict[str, Any], project: str,
                  target: str, issue: dict[str, Any], authors: tuple[str, ...], *, resume_work: dict | None = None, test_profile: str = 'python-unittest') -> dict[str, Any]:
    before, after = verified_candidate(out, result)
    if issue_snapshot(api, issue['project'], issue['iid'], authors) != issue:
        raise ValueError('real-publish-issue-changed')
    target_base = resume_work['target_commit'] if resume_work else before
    if branch_commit(api, project, target) != target_base:
        raise ValueError('real-publish-target-moved')
    if resume_work:
        verify_resume(api,project,target,issue['iid'],resume_work,resume_work['head'])
        if resume_work.get('local_commit',resume_work['head']) != before:
            raise ValueError('resume-local-commit-mismatch')
        branch = resume_work['branch']
    else:
        branch = f'opencode-v2/issue-{issue["iid"]}-{after[:16]}'
        if branch == target or branch_commit(api, project, branch, missing=True) is not None:
            raise ValueError('real-publish-branch-exists')
        from .v2_local_publication import save_checkpoint
        save_checkpoint(out, result, api.base, project, target, issue, branch, test_profile)
    return publish_checked(api,token,out,result,project,target,issue,authors,branch,before,after,target_base,resume_work)


def publish_recovered(api: GitLab, token: str, out: Path, result: dict[str, Any],
                      project: str, target: str, issue: dict[str, Any],
                      authors: tuple[str, ...], work: dict[str, Any]) -> dict[str, Any]:
    from .v2_worktree_guard import pack_tree
    saved=json.loads((out/'resume-tests.json').read_text())
    after=result['commit_after']
    before=result['commit_before']
    repo=out/'candidate'
    if (saved != result or result['status']!='PASS' or result['test_exit']!=0 or
        git(repo,'rev-parse','HEAD').decode().strip()!=after or git(repo,'status','--porcelain','-z') or
        hashlib.sha256(pack_tree(repo,exclude_generated=True)[0]).hexdigest()!=result['final_tree_sha256']):
        raise ValueError('resume-publication-not-tested')
    if (work.get('mr_iid') is not None and work.get('recover_publication') is not True) or work.get('local_commit',work['head'])!=after:
        raise ValueError('resume-publication-identity')
    verify_resume(api,project,target,issue['iid'],work,work['head'])
    if issue_snapshot(api,issue['project'],issue['iid'],authors)!=issue or branch_commit(api,project,target)!=before:
        raise ValueError('resume-publication-changed')
    return publish_checked(api,token,out,result,project,target,issue,authors,work['branch'],before,after,before,work)


def publish_checked(api: GitLab, token: str, out: Path, result: dict[str, Any],
                    project: str, target: str, issue: dict[str, Any], authors: tuple[str, ...],
                    branch: str, before: str, after: str, target_base: str,
                    resume_work: dict[str, Any] | None) -> dict[str, Any]:
    if resume_work and git(out/'candidate', 'merge-base', resume_work['head'], after).decode().strip() != resume_work['head']:
        raise ValueError('resume-publication-non-fast-forward')
    intent = dict(project=project, target=target, branch=branch, before=before, after=after,
                  issue_project=issue['project'], iid=issue['iid'])
    # Durable intent forbids replay after a timeout/crash. Operator must inspect
    # the remote state before any new publication; never delete remote branches.
    durable(out / 'publication-intent.json', json.dumps(intent, sort_keys=True).encode())
    receipt: dict[str, Any] = dict(intent, status='FAIL', published=False, production_ready=False, stage='push')
    try:
        if not resume_work or resume_work['head'] != after:
            push_new(out / 'candidate', api.base, project, branch, after, token, **({'expected':resume_work['head']} if resume_work else {}))
        receipt['stage'] = 'verify-branch'
        if branch_commit(api, project, branch) != after or branch_commit(api, project, target) != target_base:
            raise ValueError('real-publish-branch-mismatch')
        if issue_snapshot(api, issue['project'], issue['iid'], authors) != issue:
            raise ValueError('real-publish-issue-changed')
        receipt['stage'] = 'create-draft'
        body = dict(source_branch=branch, target_branch=target, title=f'Draft: OpenCode V2 issue {issue["iid"]}',
                    description=(f'Pilot candidate. Tested commit: `{after}`. Human review required.\n\n'
                                 f'Closes {issue["project"]}#{issue["iid"]}'),
                    remove_source_branch=False, squash=False)
        if resume_work and resume_work.get('mr_iid') is not None:
            iid = resume_work['mr_iid']
        else:
            mr = api.request(project_path(project) + '/merge_requests', body)
            iid = mr.get('iid') if isinstance(mr, dict) else None
        if type(iid) is not int or iid <= 0:
            raise ValueError('real-publish-mr-identity')
        receipt.update(stage='verify-draft', mr_iid=iid)
        readback = api.request(project_path(project) + '/merge_requests/' + str(iid))
        if (not isinstance(readback, dict) or readback.get('iid') != iid or readback.get('source_branch') != branch
                or readback.get('target_branch') != target or readback.get('sha') != after
                or readback.get('state') != 'opened' or (not (resume_work and resume_work.get('mr_iid')) and readback.get('draft') is not True)
                or not valid_web_url(readback.get('web_url'), api.base)
                or branch_commit(api, project, branch) != after or branch_commit(api, project, target) != target_base):
            raise ValueError('real-publish-mr-mismatch')
        receipt.update(status='PASS', published=True, stage='verified', mr_url=readback['web_url'])
    except Exception as exc:
        receipt['error_type'] = type(exc).__name__
    finally:
        durable(out / 'publication.json', json.dumps(receipt, sort_keys=True).encode())
    return dict(result, status=receipt['status'], published=receipt['published'], publication=receipt)
