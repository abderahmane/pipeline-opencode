"""Trusted-host GitLab intake for the bounded FreeLLMAPI issue candidate.

The exact remote issue, target commit, edit scope and external-processing
consent are bound before any model request. No publication or admission grant.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from opencode_pipeline.v2_confinement import classify_name
from opencode_pipeline.v2_external_gateway import ProbeQuota, Transport
from opencode_pipeline.v2_new_files import seeded_archive
from opencode_pipeline.v2_output_guard import file_modes, manifest, validate_archive
from opencode_pipeline.v2_r13_issue_gateway import MAX_ISSUE_PATHS, MAX_PATH_ENUM_BYTES
from opencode_pipeline.v2_real_flow import review_bundle
from opencode_pipeline.v2_real_git import OID, git, inventory
from opencode_pipeline.v2_real_publish import (
    GitLab,
    branch_commit,
    issue_snapshot,
    project_path,
    publish_checked,
)
from opencode_pipeline.v2_recovery import durable
from opencode_pipeline.v2_tdd import observed_failure, test_only
from opencode_pipeline.v2_test_sandbox import valid_test_timeout
from opencode_pipeline.v2_worktree_guard import pack_tree
from scripts import v2_actions as actions
from scripts import v2_qualified_runtime as qualified
from scripts import v2_r13_issue_controller as controller
from scripts import v2_r13_private_transport as private_transport
from scripts.v2_freellmapi_bootstrap import Admin
from scripts.v2_issue_lifecycle import history, provenance


def encoded(row: dict[str, Any]) -> bytes:
    return json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()


def fingerprint(row: dict[str, Any]) -> str:
    return hashlib.sha256(encoded(row)).hexdigest()


if TYPE_CHECKING:
    class _PreviewArguments(TypedDict):
        qualification: qualified.Qualification
        calls: int
        test_timeout: int


def preview(api: GitLab, env: dict[str, str], iid: int, *,
            qualification: qualified.Qualification, calls: int = 12,
            test_timeout: int = 120) -> dict[str, Any]:
    """Read-only admission, without a provider key or a checkout."""
    if (os.getenv('GITHUB_ACTIONS') == 'true' or type(iid) is not int or iid <= 0
            or type(calls) is not int or not 4 <= calls <= 25
            or not valid_test_timeout(test_timeout)
            or not re.fullmatch(r'[a-f0-9]{64}', qualification.summary_sha256)):
        raise ValueError('gitlab-candidate-parameters')
    cfg = actions.settings(env)
    if api.base != cfg['base']:
        raise ValueError('gitlab-candidate-base')
    issue = issue_snapshot(api, cfg['tasks'], iid, cfg['authors'])
    row = api.request(project_path(cfg['tasks']) + '/issues/' + str(iid))
    if (not isinstance(row, dict) or any(row.get(k) != issue[k] for k in ('iid', 'title', 'updated_at'))
            or (row.get('description') or '') != issue['description']
            or (row.get('author') or {}).get('username') != issue['author']):
        raise ValueError('gitlab-candidate-issue-changed')
    name, project, target = actions.select_issue(row, cfg, iid)
    # A candidate must never weaken the configured production provenance guard.
    cfg['provenance'] = True
    provenance(api, cfg, iid, actions.paged_rows, history(api, cfg, iid, actions.paged_rows))
    paths = actions.allowed_paths(env, name)
    profile = actions.test_profile(env, cfg['repos'][name])
    new_tests = actions.new_paths(env, name)
    controller.tdd_scope(new_tests, profile)
    if new_tests and calls * 4 > private_transport.CALL_CAP:
        raise ValueError('gitlab-candidate-tdd-budget')
    if (not paths or profile not in ('python-unittest', 'node')
            or any(classify_name(path) != 'keep' for path in paths)):
        raise ValueError('gitlab-candidate-explicit-scope')
    commit = branch_commit(api, project, target)
    # The consent explicitly covers the entire pinned inventory, not just edits.
    return {'schema': 'v2-gitlab-candidate-admission/1', 'base': cfg['base'],
            'issue': issue, 'project': project, 'target': target, 'commit': commit,
            'authors': list(cfg['authors']), 'allowed': list(paths), 'profile': profile, 'new_tests': list(new_tests),
            'qualification_sha256': qualification.summary_sha256, 'calls_per_phase': calls,
            'test_timeout': test_timeout, 'external_scope': 'entire-pinned-tree-and-issue',
            'provider': 'freellmapi/groq', 'production_ready': False}


def run(api: GitLab, env: dict[str, str], iid: int, out: Path, *, token: str,
        qualification: qualified.Qualification, key: str, send: Transport,
        quota: ProbeQuota, approved_sha256: str, authorized: bool, confirm_free_only: bool,
        calls: int = 12, test_timeout: int = 120) -> dict[str, Any]:
    """Re-read admission, clone pinned target, run locally, recheck remote.

    The explicit trusted transport must be provisioned separately. The caller's
    free-only confirmation is not evidence of actual upstream billing.
    """
    if (authorized is not True or confirm_free_only is not True or not token or not key
            or token == key or not callable(send) or out.exists() or out.is_symlink() or out.resolve() != out
            or os.getenv('GITHUB_ACTIONS') == 'true'):
        raise ValueError('gitlab-candidate-authorization')
    qualified.private_directory(out.parent)
    args: _PreviewArguments = dict(qualification=qualification, calls=calls, test_timeout=test_timeout)
    admission = preview(api, env, iid, **args)
    if fingerprint(admission) != approved_sha256:
        raise ValueError('gitlab-candidate-consent-mismatch')
    with tempfile.TemporaryDirectory(prefix='v2-gitlab-intake-', dir=out.parent) as tmp:
        temp = Path(tmp)
        source = temp / 'target.git'
        actions.clone_pinned(source, temp, {'base': admission['base']}, admission['project'],
                             admission['target'], token, admission['commit'])
        files = inventory(source, admission['commit'])
        allowed = tuple(admission['allowed'])
        new_tests = tuple(admission['new_tests'])
        actions.check_inventory(files, allowed, admission['profile'], new_tests)
        if len(files) > MAX_ISSUE_PATHS or sum(len(p.encode()) + 6 for p in files) > MAX_PATH_ENUM_BYTES:
            raise ValueError('gitlab-candidate-inventory-budget')
        if preview(api, env, iid, **args) != admission:
            raise ValueError('gitlab-candidate-remote-moved-before-model')
        result = controller.run(source, admission['commit'], out, issue=admission['issue'],
            allowed=allowed, qualification=qualification, key=key, send=send, quota=quota,
            authorized=True, profile=admission['profile'], calls=calls, test_timeout=test_timeout, new_tests=new_tests)
    durable(out / 'gitlab-admission.json', encoded(admission))
    try:
        remote_current = preview(api, env, iid, **args) == admission
    except (ValueError, OSError):
        remote_current = False
    bundle = None
    if remote_current and result['status'] == 'PASS':
        bundle = review_bundle(out, result['qualification']).name
    receipt = {'schema': 'v2-gitlab-bounded-candidate/1',
               'status': 'PASS' if bundle else 'BLOCKED', 'admission_sha256': approved_sha256,
               'remote_current': remote_current, 'commit_before': admission['commit'],
               'commit_after': result['commit_after'], 'review_bundle': bundle,
               'local_candidate': result, 'pilot_only': True, 'published': False,
               'production_ready': False, 'live_admission': False, 'free_proven': False,
               'gitlab_issue_qualified': False, 'tdd_cycle_qualified': False}
    durable(out / 'gitlab-candidate.json', encoded(receipt))
    return receipt


def run_private_live(api: GitLab, env: dict[str, str], iid: int, out: Path, *, token: str,
                     qualification: qualified.Qualification, admin: Admin, quota: ProbeQuota,
                     approved_sha256: str, authorized: bool, confirm_free_only: bool,
                     exclusive_gateway: bool, calls: int = 12, test_timeout: int = 120) -> dict[str, Any]:
    """Opt-in real loopback transport; never implicitly configure or publish.

    This bounded candidate uses the existing issue consent and sandbox. A
    successful run is still not independent billing or production evidence.
    """
    if (authorized is not True or confirm_free_only is not True or exclusive_gateway is not True
            or not token or os.getenv('GITHUB_ACTIONS') == 'true' or out.exists() or out.is_symlink()
            or out.resolve() != out):
        raise ValueError('gitlab-private-live-authorization')
    qualified.private_directory(out.parent)
    admission = preview(api, env, iid, qualification=qualification, calls=calls, test_timeout=test_timeout)
    if fingerprint(admission) != approved_sha256:
        raise ValueError('gitlab-candidate-consent-mismatch')
    transport = private_transport.PrivateTransport(admin, exclusive=exclusive_gateway,
                                                   confirm_free_only=confirm_free_only)
    return run(api, env, iid, out, token=token, qualification=qualification, key=transport.key,
               send=transport, quota=quota, approved_sha256=approved_sha256, authorized=authorized,
               confirm_free_only=confirm_free_only, calls=calls, test_timeout=test_timeout)


def verify_tdd(out: Path, admission: dict[str, Any], result: dict[str, Any],
               report: dict[str, Any]) -> dict[str, Any]:
    """Re-read private artifacts; don't turn a status string into admission."""
    try:
        paths = tuple(admission['new_tests'])
        controller.tdd_scope(paths, admission['profile'])
        tdd = result['tdd']
        author: dict[str, Any]
        dev: dict[str, Any]
        refactor: dict[str, Any]
        author, dev, refactor = tdd['author'], result['development'], tdd['refactor']
        frozen = tdd['frozen_tests']
        red = qualified.obj(out / 'tdd-red-evidence.json')
        saved_admission = qualified.obj(out / 'admission.json')
        artifacts = {}
        for name in ('baseline', 'tdd-authored', 'tdd-green-candidate', 'tdd-refactor-candidate', 'verified-issue'):
            path = out / (name + '.tar')
            qualified.private_file(path)
            artifacts[name] = path.read_bytes()
        baseline = artifacts['baseline']
        authored = artifacts['tdd-authored']
        green, revised, final = (artifacts[k] for k in ('tdd-green-candidate', 'tdd-refactor-candidate', 'verified-issue'))
        if (not paths or tdd['status'] != 'RED_GREEN_REFACTOR_OBSERVED'
                or report['tdd_status'] != tdd['status'] or report['frozen_tests'] != frozen
                or set(frozen) != set(paths) or report['new_files'] != list(paths)
                or red != {'status': 'RED_OBSERVED', 'frozen_tests': frozen, 'author': author,
                           'test_reports': tdd['test_reports']}
                or [(r['kind'], r['exit']) for r in red['test_reports']] != [('tdd_baseline', 0), ('tdd_red', 1)]
                or not observed_failure(red['test_reports'][1]['text'], paths)
                or controller.sha(baseline) != saved_admission['archive_sha256']
                or test_only(authored, saved_admission['baseline'], admission['profile']) != frozen
                or author['baseline_sha256'] != controller.sha(seeded_archive(baseline, paths))
                or author['export_sha256'] != controller.sha(authored)
                or set(author['changed']) != set(paths)
                or dev['baseline_sha256'] != author['export_sha256']
                or dev['export_sha256'] != controller.sha(green)
                or refactor['baseline_sha256'] != dev['export_sha256']
                or refactor['export_sha256'] != controller.sha(revised)
                or not all(p['status'] == 'CANDIDATE_EVIDENCE_PASS' for p in (author, dev, refactor))):
            raise ValueError('gitlab-draft-tdd-proof')
        green_entries, revised_entries = validate_archive(green), validate_archive(revised)
        gm, rm = manifest(green_entries), manifest(revised_entries)
        changed = {p for p in rm if gm.get(p) != rm[p]}
        if (set(gm) != set(rm) or file_modes(green_entries) != file_modes(revised_entries)
                or changed != set(refactor['changed']) or not changed <= set(admission['allowed'])
                or not set(dev['changed']) <= set(refactor['read_paths'])
                or not set(dev['changed']) <= set(admission['allowed'])
                or any(m.get(p) != value for m in (gm, rm) for p, value in frozen.items())
                or (not changed and refactor['child_result_sha256'] != controller.digest('REFACTOR: NO_CHANGE'))):
            raise ValueError('gitlab-draft-tdd-proof')
        expected = [controller.sha(green)] + ([controller.sha(revised)] if changed else [])
        if ([(r['exit'], r['export_sha256']) for r in report['attempts']] != [(0, h) for h in expected]
                or report.get('prior_suite_exits') != [0] * len(expected)
                or report['tested_candidate_sha256'] != expected[-1] or controller.sha(final) != expected[-1]):
            raise ValueError('gitlab-draft-tdd-proof')
        return refactor if changed else dev
    except (KeyError, TypeError, IndexError, AttributeError, OSError, ValueError) as exc:
        raise ValueError('gitlab-draft-tdd-proof') from exc


def preview_publication(api: GitLab, env: dict[str, str], iid: int, out: Path, *,
                        qualification: qualified.Qualification) -> dict[str, Any]:
    """Bind explicit draft-only consent to a tested, privately held candidate.

    This is not production admission, and never upgrades synthetic evidence.
    The trusted host owns the evidence directory and credentials.
    """
    qualified.private_directory(out)
    if os.getenv('GITHUB_ACTIONS') == 'true' or any(
            p.exists() or p.is_symlink() for p in
            (out / 'publication-intent.json', out / 'publication.json')):
        raise ValueError('gitlab-draft-already-attempted-or-hosted')
    admission = qualified.obj(out / 'gitlab-admission.json')
    receipt = qualified.obj(out / 'gitlab-candidate.json')
    result = receipt['local_candidate']
    report = qualified.obj(out / 'qualification.json')
    before, after = receipt.get('commit_before'), receipt.get('commit_after')
    if (receipt.get('schema') != 'v2-gitlab-bounded-candidate/1'
            or receipt.get('status') != 'PASS' or receipt.get('remote_current') is not True
            or receipt.get('review_bundle') != 'review.bundle'
            or receipt.get('admission_sha256') != fingerprint(admission)
            or result.get('status') != 'PASS' or result.get('qualification') != report
            or not isinstance(before, str) or not OID.fullmatch(before)
            or not isinstance(after, str) or not OID.fullmatch(after) or before == after
            or before != admission.get('commit') or before != report.get('commit_before')
            or after != report.get('commit_after') or report.get('status') != 'PASS'
            or report.get('test_exit') != 0 or not report.get('changed')
            or not set(report['changed']) <= set(admission['allowed']) | set(admission.get('new_tests', []))):
        raise ValueError('gitlab-draft-unqualified')
    if preview(api, env, iid, qualification=qualification, calls=admission['calls_per_phase'],
               test_timeout=admission['test_timeout']) != admission:
        raise ValueError('gitlab-draft-remote-changed')
    raw = report.get('tested_candidate_sha256')
    dev = result['development']
    if admission.get('new_tests'):
        dev = verify_tdd(out, admission, result, report)
    reviews = report.get('review_reports', [])
    if (not isinstance(raw, str) or not re.fullmatch(r'[a-f0-9]{64}', raw)
            or dev.get('status') != 'CANDIDATE_EVIDENCE_PASS' or dev.get('export_sha256') != raw
            or len(reviews) != 1 or reviews[0].get('kind') != 'bounded-issue-review'
            or reviews[0].get('status') != 'CANDIDATE_PASS'):
        raise ValueError('gitlab-draft-review')
    proof = reviews[0]['proof']
    if (proof.get('status') != 'CANDIDATE_EVIDENCE_PASS' or proof.get('baseline_sha256') != raw
            or proof.get('changed') != [] or not set(report['changed']) <= set(proof.get('read_paths', []))
            or proof.get('child_result_sha256') != controller.digest('REVIEW: ACCEPTED ' + raw)):
        raise ValueError('gitlab-draft-review-binding')
    repo = out / 'candidate'
    qualified.private_file(out / 'verified-issue.tar')
    qualified.private_file(out / 'review.bundle')
    if (hashlib.sha256((out / 'verified-issue.tar').read_bytes()).hexdigest() != raw
            or git(repo, 'rev-parse', 'HEAD').decode().strip() != after
            or git(repo, 'rev-list', '--parents', '-n', '1', after).decode().split() != [after, before]
            or git(repo, 'status', '--porcelain', '-z') or git(repo, 'remote')
            or hashlib.sha256(pack_tree(repo, exclude_generated=True)[0]).hexdigest() != report.get('final_tree_sha256')):
        raise ValueError('gitlab-draft-tree')
    git(repo, 'bundle', 'verify', str(out / 'review.bundle'))
    branch = f'opencode-v2/issue-{iid}-{after[:16]}'
    if branch == admission['target'] or branch_commit(api, admission['project'], branch, missing=True) is not None:
        raise ValueError('gitlab-draft-branch-exists')
    return {'schema': 'v2-gitlab-draft-consent/1', 'admission_sha256': fingerprint(admission),
            'receipt_sha256': fingerprint(receipt), 'qualification_sha256': fingerprint(report),
            'bundle_sha256': hashlib.sha256((out / 'review.bundle').read_bytes()).hexdigest(),
            'project': admission['project'], 'target': admission['target'], 'branch': branch,
            'issue': admission['issue'], 'before': before, 'after': after,
            'action': 'create-only-draft', 'production_ready': False}


def publish(api: GitLab, env: dict[str, str], iid: int, out: Path, *,
            qualification: qualified.Qualification, token: str, authorized: bool,
            approved_sha256: str) -> dict[str, Any]:
    """One approved attempt, no retry, merge, issue update or production grant."""
    if authorized is not True or not token:
        raise ValueError('gitlab-draft-authorization')
    proposal = preview_publication(api, env, iid, out, qualification=qualification)
    if fingerprint(proposal) != approved_sha256:
        raise ValueError('gitlab-draft-consent-mismatch')
    admission = qualified.obj(out / 'gitlab-admission.json')
    receipt = qualified.obj(out / 'gitlab-candidate.json')
    # The existing publication boundary persists its exclusive intent before
    # push, uses a create-only lease and rechecks the target, issue and MR.
    # Do not promote bounded candidate flags even on successful draft creation.
    return publish_checked(api, token, out, receipt, proposal['project'], proposal['target'],
                           proposal['issue'], tuple(admission['authors']), proposal['branch'],
                           proposal['before'], proposal['after'], proposal['before'], None)
