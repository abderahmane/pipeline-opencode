"""GitHub Actions adapter for the existing real V2 pilot, never V1.

Only trusted operator configuration selects projects, paths, resources and models.
No qualification is manufactured here. No target code is executed on the host.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from opencode_pipeline import statuses
from opencode_pipeline.config import RepoConfig, _parse_repos
from opencode_pipeline.gitlab_client import issue_to_task
from opencode_pipeline.gitlab_url import normalize_gitlab_url, valid_web_url
from opencode_pipeline.operational_limits import ENV as LIMITS_ENV
from opencode_pipeline.operational_limits import setting
from opencode_pipeline.operational_limits import validate as validate_limits
from opencode_pipeline.v2_auto_scope import derive as derive_scope
from opencode_pipeline.v2_confinement import DIGEST, classify_name
from opencode_pipeline.v2_direct_provider import upstream_model, validate_config
from opencode_pipeline.v2_failure_detail import safe_diagnostics
from opencode_pipeline.v2_image_lock import load_lock, policy_key, sha
from opencode_pipeline.v2_legacy_names import POLICY_ENV as LEGACY_POLICY_ENV
from opencode_pipeline.v2_legacy_names import resolve as resolve_legacy
from opencode_pipeline.v2_new_files import validate_new_paths
from opencode_pipeline.v2_platform_policy import (
    EMULATION_ENV,
    VERSION_ENV,
    probe_cgroup_v1,
    require_daemon,
)
from opencode_pipeline.v2_progress import snapshot as progress_snapshot
from opencode_pipeline.v2_real_git import git, inventory
from opencode_pipeline.v2_real_publish import (
    GitLab,
    branch_commit,
    branch_path,
    issue_snapshot,
    project_path,
)
from opencode_pipeline.v2_test_profiles import (
    plan,
    protected_edit,
    select_profile,
    validate_profile_scope,
)
from opencode_pipeline.v2_test_sandbox import valid_test_timeout
from scripts.v2_issue_lifecycle import (
    RATE_MARKER,
    cooldown,
    history,
    provenance,
    recent_rate_limits,
    recover,
    token_user,
    transition,
)
from scripts.v2_issue_lifecycle import labels as status_labels

ROOT = Path(__file__).resolve().parents[1]
RESOURCES = ROOT / 'docs/v2/actions-qualified'
SCANNER_SHA = '88f91962aa2f93ac6ab281d553b9e125f5197bbbce38f9f2437f7299c32e5509'
PIN = re.compile(r'[^@\s]+@sha256:[a-f0-9]{64}\Z')
SEGMENT = re.compile(r'[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\Z')


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def flag(value: str) -> bool:
    require(value in ('true', 'false'), 'invalid-dispatch-boolean')
    return value == 'true'


def csv(value: str) -> tuple[str, ...]:
    return tuple(v.strip() for v in value.split(',') if v.strip())


def settings(env: dict[str, str]) -> dict:
    ns = env.get('GITLAB_NAMESPACE', '').strip()
    require(bool(ns) and all(SEGMENT.fullmatch(p) for p in ns.split('/')), 'missing-or-invalid-gitlab-namespace')
    tasks = env.get('GITLAB_TASKS_PROJECT', '').strip()
    require(bool(tasks), 'missing-gitlab-tasks-project')
    tasks = tasks if '/' in tasks else ns + '/' + tasks
    project_path(tasks)
    authors = csv(env.get('ALLOWED_AUTHORS', ''))
    require(bool(authors) and all(re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', a) for a in authors), 'missing-or-invalid-allowed-authors')
    repos_raw = env.get('REPOS', '').strip() or env.get('GITLAB_REPOS', '').strip()
    require(bool(repos_raw), 'missing-gitlab-repos')
    repos = _parse_repos(repos_raw)
    require(all(SEGMENT.fullmatch(r.name) for r in repos), 'invalid-configured-repo')
    return dict(base=normalize_gitlab_url(env.get('GITLAB_URL') or 'https://gitlab.com'), namespace=ns,
                tasks=tasks, authors=authors, repos={r.name: r for r in repos},
                branch=env.get('GIT_DEFAULT_BRANCH') or 'main', statuses=statuses.load(env),
                provenance=env.get('ISSUE_PROVENANCE_CHECK','true')!='false',
                backoff_seconds=max(0,int(env.get('TASK_RATE_LIMIT_BACKOFF_SEC') or '600')),
                requeue_max=max(0,int(env.get('TASK_RATE_LIMIT_REQUEUE_MAX') or '3')))


def select_issue(row: dict, cfg: dict, iid: int, *, resume: bool = False) -> tuple[str, str, str]:
    require(type(iid) is int and iid > 0 and row.get('iid') == iid and row.get('state') == 'opened', 'issue-not-open')
    require((row.get('author') or {}).get('username') in cfg['authors'], 'issue-author-not-allowed')
    st = status_labels(cfg)
    actual = [x for x in (row.get('labels') or []) if st.is_status(x)]
    permitted = (st.todo, st.error, st.in_progress) if resume else (st.todo,)
    require(len(actual) == 1 and actual[0] in permitted, 'issue-status-todo-required')
    task = issue_to_task(row | {'labels': [x for x in row['labels'] if not st.is_status(x)] + [statuses.TODO]})
    if task is None:
        raise ValueError('issue-status-todo-required')
    names = csv(task['Repo'])
    require(len(names) == 1 and names[0] in cfg['repos'], 'issue-single-configured-repo-required')
    repo = cfg['repos'][names[0]]
    select_profile(repo.type)
    branch = repo.branch or cfg['branch']
    # This pilot admits one explicitly configured target; never a branch from an issue.
    require(not task.get('StartBranch') or task['StartBranch'] == branch, 'issue-start-branch-not-authorized')
    project = cfg['namespace'] + '/' + repo.name
    branch_path(project, branch)
    return repo.name, project, branch


def allowed_paths(env: dict[str, str], name: str) -> tuple[str, ...]:
    if env.get('ALLOW_INPUT', '').strip():
        paths = csv(env['ALLOW_INPUT'])
    else:
        data = json.loads(env.get('V2_ALLOWED_PATHS') or '{}')
        require(isinstance(data, dict), 'invalid-v2-allowed-paths')
        row = data.get(name, [])
        require(isinstance(row, list) and all(isinstance(p, str) for p in row), 'invalid-v2-allowed-paths')
        paths = tuple(row)
    require(all(
        p and classify_name(p) == 'keep' and not protected_edit(p) for p in paths),
        'invalid-edit-paths')
    return tuple(dict.fromkeys(paths))


def test_profile(env: dict[str, str], repo: RepoConfig) -> str:
    overrides = json.loads(env.get('V2_TEST_PROFILES') or '{}')
    require(isinstance(overrides, dict) and all(isinstance(k, str) and isinstance(v, str)
                                                for k, v in overrides.items()), 'invalid-v2-test-profiles')
    return select_profile(repo.type, overrides.get(repo.name))


def new_paths(env: dict[str, str], name: str) -> tuple[str, ...]:
    if env.get('NEW_INPUT', '').strip():
        return csv(env['NEW_INPUT'])
    data = json.loads(env.get('V2_NEW_PATHS') or '{}')
    require(isinstance(data, dict), 'invalid-v2-new-paths')
    row = data.get(name, [])
    require(isinstance(row, list) and all(isinstance(p, str) for p in row), 'invalid-v2-new-paths')
    return tuple(row)


def check_inventory(files: dict, paths: tuple[str, ...], profile: str = 'python-unittest',
                    new: tuple[str, ...] = ()) -> None:
    require(set(paths) <= set(files), 'allowed-file-not-in-target-commit')
    validate_new_paths(new, set(files))
    validate_profile_scope(profile, (*paths, *new))
    require(bool(paths or new), 'explicit-edit-or-addition-scope-required')
    try:
        plan(profile, set(files) | set(new))
    except ValueError as exc:
        if profile == 'python-unittest':
            raise ValueError('target-has-no-python-unittest-files') from exc
        raise


def private_write(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(text)


def clean_env() -> dict[str, str]:
    return {k: os.environ[k] for k in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'OPENCODE_RUNTIME', LIMITS_ENV,
                                     VERSION_ENV, EMULATION_ENV, LEGACY_POLICY_ENV)
            if k in os.environ}


def command(args: list[str], *, timeout: int, env: dict | None = None, capture: bool = False) -> str:
    try:
        p = subprocess.run(args, env=clean_env() if env is None else env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('external-command-unavailable-or-timeout') from None
    require(p.returncode == 0, 'external-command-failed')
    return p.stdout.decode().strip() if capture else ''


def clone_pinned(source: Path, temp: Path, cfg: dict, project: str, target: str, token: str, commit: str) -> None:
    helper = temp / 'askpass'
    private_write(helper, '#!/bin/sh\nprintf "%s\\n" "$PL2_GIT_TOKEN"\n')
    helper.chmod(0o700)
    env = {'PATH': os.defpath, 'HOME': str(temp), 'LC_ALL': 'C', 'GIT_CONFIG_NOSYSTEM': '1',
           'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_SYSTEM': '/dev/null', 'GIT_TEMPLATE_DIR': '',
           'GIT_TERMINAL_PROMPT': '0', 'GIT_ASKPASS': str(helper), 'PL2_GIT_TOKEN': token}
    try:
        command(['git', '-c', 'credential.helper=', '-c', 'credential.username=oauth2',
                 '-c', 'http.followRedirects=false', '-c', 'http.sslVerify=true', '-c', 'protocol.allow=never',
                 '-c', 'protocol.https.allow=always', '-c', 'core.hooksPath=/dev/null',
                 'clone', '--bare', '--single-branch', '--branch', target, '--no-tags', '--no-recurse-submodules',
                 '--', cfg['base'] + '/' + project + '.git', str(source)], timeout=setting("v2_actions.clone_timeout", 180), env=env)
    finally:
        helper.unlink(missing_ok=True)
    require(git(source, 'rev-parse', 'HEAD').decode().strip() == commit, 'target-moved-during-clone')


def paged_rows(api: GitLab, path: str, params: dict) -> Iterator[dict[str, Any]]:
    """Traverse GitLab pages instead of rejecting an ordinary full page."""
    page = 1
    previous = None
    size = params.get('per_page',100)
    while True:
        rows = api.request(path + '?' + urlencode(params | {'per_page': size, 'page': page}))
        require(isinstance(rows, list) and len(rows) <= size and all(isinstance(r, dict) for r in rows),
                'gitlab-list-invalid')
        if rows and rows == previous:
            raise ValueError('gitlab-pagination-not-advancing')
        yield from rows
        if len(rows) < size:
            return
        previous = rows
        page += 1


def previous_work(api: GitLab, project: str, iid: int, target: str) -> dict | None:
    """Find resumable work, ignoring closed (unmerged) MRs and their branches.

    Never overwrite a branch with an unrelated MR or choose arbitrarily between
    multiple active branches. Exact source/target and SHA are checked again at push.
    """
    prefix = f'opencode-v2/issue-{iid}-'
    p = project_path(project)
    mrs = [r for r in paged_rows(api, p + '/merge_requests', {'scope':'all','state':'all','per_page':20}) if str(r.get('source_branch','')).startswith(prefix) and (r.get('source_project_id') is None or r.get('source_project_id') == r.get('target_project_id'))]
    branches = [r for r in paged_rows(api, p + '/repository/branches', {'search':'^'+prefix})
                if str(r.get('name','')).startswith(prefix)]
    closed = {r['source_branch'] for r in mrs if r.get('state') == 'closed'}
    active = [r for r in mrs if r.get('state') in ('opened','merged')]
    if len(active) > 1:
        raise ValueError('multiple-active-v2-publications')
    if active:
        mr = active[0]
        if mr.get('target_branch') != target:
            raise ValueError('prior-v2-target-changed')
        if mr['state'] == 'merged':
            return {'merged':True}
        branch = mr['source_branch']
        head = branch_commit(api, project, branch)
        require(mr.get('sha') == head and type(mr.get('iid')) is int, 'prior-v2-mr-identity')
        return {'branch':branch,'head':head,'mr_iid':mr['iid']}
    candidates = [r['name'] for r in branches if r['name'] not in closed]
    if len(candidates)>1:
        raise ValueError('multiple-v2-resume-branches')
    if candidates:
        branch = candidates[0]
        return {'branch':branch,'head':branch_commit(api, project, branch),'mr_iid':None}
    return None


def publication_recovery(work: dict | None, *, requested: str, rework: bool = False) -> bool:
    # Explicit issue numbers also resume safely by default. Rework is an
    # independent operator decision, never inferred from a retry.
    if rework and not requested:
        raise ValueError('v2-rework-requires-explicit-issue')
    return bool(work and (work.get('mr_iid') is None or not rework))


def prior_publication(api: GitLab, project: str, iid: int) -> bool:
    # Historical public helper, not a gate in the live runner.
    prefix = f'opencode-v2/issue-{iid}-'
    p = project_path(project)
    return any(str(r.get('name','')).startswith(prefix) for r in paged_rows(api,p+'/repository/branches',{'search':'^'+prefix})) or any(
        str(r.get('source_branch','')).startswith(prefix) and r.get('state') != 'closed' for r in
        paged_rows(api,p+'/merge_requests',{'scope':'all','state':'all','search':f'OpenCode V2 issue {iid}'}))


def admitted_resources(root: Path, *, local: bool = False) -> tuple[dict, Path, dict, dict]:
    # Fixed source-controlled directory; no arbitrary downloaded ZIP extraction.
    required = ('agent-image.lock.json', 'agent-image.json', 'helper-image.json', 'test-image.json',
                'gateway-image.json', 'seccomp.json', 'registry.json', 'provider.json', 'gitleaks',
                'ecc-source.zip', 'ecc-joint-evidence.zip')
    require(all((root / name).is_file() and not (root / name).is_symlink() for name in required), 'qualified-v2-resources-missing')
    require(root.resolve() == root, 'qualified-resource-path-invalid')
    lock_path = root / 'agent-image.lock.json'
    raw = json.loads(lock_path.read_text())
    require(raw.get('policy_key') == policy_key(), 'qualified-lock-stale-rebuild-required')
    # Git retains executable mode for the verified scanner binary.
    scanner = root / 'gitleaks'
    # load_lock also verifies the scanner identity; do not scan it twice here.
    lock = load_lock(lock_path, root / 'seccomp.json', scanner, SCANNER_SHA)
    refs = json.loads((root / 'registry.json').read_text())
    require(isinstance(refs, dict) and set(refs) == {'agent', 'helper', 'test', 'gateway', 'proxy'}
            and all(isinstance(v, str) and (DIGEST.fullmatch(v) if local else PIN.fullmatch(v)) for v in refs.values()), 'registry-digests-required')
    provider = validate_config(json.loads((root / 'provider.json').read_text()))
    if local:
        marker = json.loads((root / 'prepared.json').read_text())
        require(marker.get('status') == 'PASS' and marker.get('lock') == lock['content_key']
                and marker.get('production_ready') is False and marker.get('provider_called') is False,
                'prepared-resources-incomplete')
        require(refs == {r: v['image_id'] for r, v in lock['images'].items()} | {'proxy': provider['proxy_image']},
                'prepared-resource-image-identity-mismatch')
        require(marker.get('proxy_report_sha256') == sha(root / 'proxy-image.json')
                and marker.get('proxy_config_sha256') == {n: sha(root / 'build-contexts/proxy' / n)
                                                          for n in ('squid.conf', 'allowlist.txt')},
                'prepared-proxy-evidence-digest-mismatch')
        proof = json.loads((root / 'proxy-image.json').read_text())
        require(proof['image'] == provider['proxy_image'] and proof['review']['status'] == 'PASS'
                and proof['review']['unresolved'] == 0 and proof['smoke']['status'] == 'PASS',
                'prepared-proxy-evidence-invalid')
    return lock, scanner, refs, provider


def runtime_resources(root: Path) -> tuple[dict, Path, dict, dict]:
    from opencode_pipeline.v2_image_lock import load_runtime_manifest
    scanner = root / 'gitleaks'
    lock = load_runtime_manifest(root / 'agent-image.lock.json', root / 'seccomp.json', scanner, SCANNER_SHA)
    provider = validate_config(json.loads((root / 'provider.json').read_text()))
    refs = json.loads((root / 'registry.json').read_text())
    require(refs == {r: v['image_id'] for r, v in lock['images'].items()} | {'proxy': provider['proxy_image']},
            'runtime-image-identity-mismatch')
    return lock, scanner, refs, provider


def restore_images(lock: dict, refs: dict, provider: dict, *, local: bool = False) -> None:
    for role, ref in refs.items():
        if not local:
            command(['docker', 'pull', '--platform', 'linux/amd64', ref], timeout=setting("v2_actions.pull_timeout", 600))
        image = command(['docker', 'image', 'inspect', '--format', '{{.Id}}', ref], timeout=30, capture=True)
        expected = provider['proxy_image'] if role == 'proxy' else lock['images'][role]['image_id']
        require(image == expected, 'qualified-image-id-mismatch-' + role)
        if role == 'proxy':
            tag = 'opencode-v2-direct-proxy:prepared' if local else 'opencode-egress-proxy'
            command(['docker', 'tag', ref, tag], timeout=30)


def eligible_issues(api: GitLab, cfg: dict) -> list[int]:
    rows = paged_rows(api, project_path(cfg['tasks']) + '/issues',
                      {'state': 'opened', 'labels': status_labels(cfg).todo})
    eligible = []
    for row in rows:
        try:
            select_issue(row, cfg, row['iid'])
            notes=history(api,cfg,row['iid'],paged_rows)
            provenance(api,cfg,row['iid'],paged_rows,notes)
            if cooldown(api,cfg,notes):
                continue
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            print(f'INFO V2 | Issue #{row["iid"] if type(row.get("iid")) is int else "?"} ignorée | {reason_code(exc)}',flush=True)
            continue
        eligible.append(row['iid'])
    return sorted(set(eligible))


def published_feedback(api: GitLab, cfg: dict, iid: int, before: dict, url: str, *, source: str | None = None) -> str:
    path = project_path(cfg['tasks']) + '/issues/' + str(iid)
    st = status_labels(cfg)
    try:
        require(valid_web_url(url, cfg['base']), 'feedback-mr-url-invalid')
        if issue_snapshot(api, cfg['tasks'], iid, cfg['authors']) != before:
            return 'ISSUE_CHANGED'
        transition(api,cfg,iid,before,source or st.todo,st.to_test)
        api.request(path + '/notes', {'body':'OpenCode V2 : MR brouillon vérifiée, revue humaine requise. '+url})
        return 'PASS'
    except Exception:
        return 'FAILED_OR_UNCERTAIN'


def provider_api_key(env: dict[str, str], explicit: str, model: str) -> str:
    """Accept the dedicated key or V1's existing auth.json API credential.

    Only the selected provider's API entry is used; never forward an auth.json
    document, another provider's key, or an OAuth token as a bearer API key.
    """
    if explicit.strip():
        return explicit.strip()
    from opencode_pipeline.v2_native_provider import ROUTES
    route = ROUTES.get(model.partition('/')[0])
    if route and env.get(route[1], '').strip():
        return env[route[1]].strip()
    auth_json = env.get('OPENCODE_AUTH_JSON', '')
    if auth_json.strip():
        try:
            auth = json.loads(auth_json)
        except (ValueError, TypeError):
            raise ValueError('opencode-auth-json-invalid') from None
        provider = model.partition('/')[0]
        entry = auth.get(provider) if isinstance(auth, dict) else None
        if isinstance(entry, dict) and entry.get('type') == 'api':
            key = entry.get('key')
            if isinstance(key, str) and key.strip():
                return key.strip()
    # An authenticated HTTP transport cannot use an absent credential.
    # Do not start expensive preparation in that case.
    raise ValueError('selected-provider-api-credential-missing')


def review_options(env: dict, model: str) -> dict:
    resolve_legacy('V2_CENTRAL_CONFIG_JSON', env)
    # Reuse V1 variable names and their precedence. Explicit disable remains valid.
    enabled = env.get('ECC_ENABLED', 'true') != 'false'
    from opencode_pipeline.v2_ecc_commands import agent_models, names
    requested_commands = [s.strip() for s in env.get('ECC_NATIVE_COMMANDS','').split(',')]
    extras = (sorted(names()) if 'all' in requested_commands else list(dict.fromkeys(s for s in requested_commands if s in names()))) if enabled else []
    models = agent_models(env.get('ECC_AGENT_MODELS','')) if enabled else {}
    tdd = enabled and env.get('ECC_USE_TDD_WORKFLOW','true')!='false'
    tdd_mode = env.get('ECC_TDD_MODE') or 'red-green'
    if tdd_mode not in ('red-green','characterization'):
        raise ValueError('tdd-mode-invalid')
    from opencode_pipeline.v2_commit_policy import identity

    git_identity = identity(env.get('GIT_AUTHOR_NAME'), env.get('GIT_AUTHOR_EMAIL'))
    options = {'git_author_name':git_identity[0] if git_identity else None,
            'git_author_email':git_identity[1] if git_identity else None,
            'ecc_enabled':enabled, 'scope_review':enabled, 'agent_models':models, 'parallel_audits':enabled and env.get('ECC_PARALLEL_AUDITS','true')=='true',
            'hook_profile':(env.get('ECC_HOOK_PROFILE') or 'strict').lower(), 'disabled_hooks':env.get('ECC_DISABLED_HOOKS',''),
            'extra_commands':extras, 'command_model':env.get('ECC_MODEL_COMMAND') or env.get('ECC_MODEL') or model, 'tdd_refactor':env.get('ECC_TDD_REFACTOR','true')!='false', 'plan_skill':enabled and env.get('ECC_USE_PLAN_SKILL','true')!='false',
            'tdd':tdd, 'tdd_mode':tdd_mode,
            'tdd_required':tdd and (env.get('ECC_TDD_REQUIRED') or ('true' if env.get('V2_AUTO_PREPARE')=='true' else 'false'))=='true',
            'fix_model':env.get('MODEL_FIX') or model,
            'tdd_model':env.get('ECC_MODEL_TDD') or env.get('ECC_MODEL') or model,
            'plan_model':env.get('ECC_MODEL_PLAN') or env.get('ECC_MODEL') or model,
            'build_fix':enabled and env.get('ECC_BUILD_FIX_ENABLED','false')=='true',
            'build_model':env.get('ECC_MODEL_BUILD_FIX') or env.get('ECC_MODEL') or env.get('MODEL_FIX') or model,
            'commit_message':enabled and flag(env.get('ECC_COMMIT_MESSAGE_ENABLED') or 'false'),
            'commit_model':env.get('ECC_MODEL_COMMIT_MESSAGE') or env.get('ECC_MODEL') or model,
            'acceptance':env.get('ACCEPTANCE_ENABLED','true')!='false',
            'acceptance_model':env.get('ACCEPTANCE_MODEL') or model,
            'acceptance_fixes':env.get('ACCEPTANCE_FIX_MAX_ATTEMPTS') or '1',
            'acceptance_strict':env.get('ACCEPTANCE_STRICT','false')=='true',
            'review_fixes':env.get('ECC_REVIEW_FIX_MAX_ATTEMPTS') or '1',
            'review_gate':env.get('ECC_REVIEWS_FAIL_CLOSED','true')=='true',
            'design':env.get('DESIGN_REVIEW_ENABLED','false')=='true',
            'design_model':env.get('DESIGN_REVIEW_MODEL') or model,
            'design_design_model':env.get('DESIGN_REVIEW_MODEL_DESIGN') or '',
            'design_requirements_model':env.get('DESIGN_REVIEW_MODEL_REQUIREMENTS') or '',
            'design_security_model':env.get('DESIGN_REVIEW_MODEL_SECURITY') or '',
            'design_cycles':env.get('DESIGN_REVIEW_MAX_CYCLES') or '1',
            'design_mode':env.get('DESIGN_REVIEW_MODE') or 'strict',
            'design_format_retry':flag(env.get('DESIGN_REVIEW_FORMAT_RETRY') or 'true'),
            'review': enabled and env.get('ECC_CODE_REVIEW_ENABLED', 'true') != 'false',
            'security': enabled and env.get('ECC_SECURITY_REVIEW_ENABLED', 'true') != 'false',
            'shield': enabled and env.get('ECC_AGENTSHIELD_ENABLED', 'true') != 'false',
            'review_model': env.get('ECC_MODEL_REVIEW') or env.get('ECC_MODEL') or model,
            'security_model': env.get('ECC_MODEL_SECURITY') or env.get('ECC_MODEL') or model,
            'calls': env.get('V2_REVIEW_CALLS') or '20', 'seconds': env.get('V2_REVIEW_SECONDS') or '180'}
    from opencode_pipeline.v2_design_review import validate_options
    validate_options(options, model)
    return options


def run_with_progress(args: list, monitor: Path, timeout: int) -> subprocess.CompletedProcess[bytes]:
    # Poll the trusted, redacted phase journal while the child runs. Keep its
    # final stdout machine-readable; never forward arbitrary stderr.
    seen = 0
    def show() -> None:
        nonlocal seen
        try:
            state = progress_snapshot(monitor)
        except (OSError, ValueError, KeyError, TypeError):
            return
        for item in state['history'][seen:]:
            stamp = time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(item['at']))
            print(f'{stamp} INFO V2 | {item["phase"]}', flush=True)
        seen = len(state['history'])
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(subprocess.run, args, env=clean_env(), stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=False)
        while True:
            try:
                result = future.result(timeout=1)
            except FutureTimeout:
                show()
                continue
            finally:
                show()
            return result


def final_gate_statuses(rows: list[dict]) -> dict:
    """Summarize final gates without confusing scope policy with review policy.

    Scope uses an explicit textual policy; ordinary ECC findings use a mapping.
    This must not raise after a successful commit/publication.
    """
    result={}
    for entry in rows:
        kind=entry.get('kind')
        if kind not in ('review','security','shield','acceptance_controller','scope_review','commit_message_validation'):
            continue
        if kind in ('acceptance_controller','commit_message_validation'):
            ok=entry.get('status')=='PASS'
        else:
            ok=entry.get('status')=='COMPLETED' and entry.get('verdict')=='PASS'
            if kind!='scope_review':
                policy=entry.get('policy',{})
                ok=ok and isinstance(policy,dict) and not policy.get('blocking')
        result[kind]='PASS' if ok else 'NOT_PASS'
    return result


def operation_reports(result: dict, out: Path, scanner: Path, forbidden: tuple[bytes,...]) -> tuple[list[dict], list[str]]:
    from opencode_pipeline.v2_review_reports import TITLES, clean_text
    from opencode_pipeline.v2_test_sandbox import scan_output
    rows = []
    notes = []
    def safe(text: str) -> str:
        # Check original AND normalized bytes, before either output sink.
        cleaned = clean_text(text)
        try:
            for v in (text, cleaned):
                scan_output(v.encode(), scanner, SCANNER_SHA, forbidden=forbidden)
        except Exception:
            return '[contenu non publié : contrôle de confidentialité]'
        return cleaned
    def log(label: str, text: str) -> None:
        for line in text.splitlines():
            line = line.replace('##[', '＃＃[').replace('::', '∷')
            for offset in range(0,max(1,len(line)),900):
                print(f'V2 | {label} | {line[offset:offset+900]}', flush=True)
    from opencode_pipeline.v2_live_evidence import STAGES
    def stage_order(path: Path) -> tuple[int, str]:
        try:
            marker=path.parent/'stage.json'
            row=json.loads(marker.read_text()) if not marker.is_symlink() and marker.stat().st_size<=1024 else {}
            if row.get('stage') in STAGES and type(row.get('order')) is int:
                return row['order'], row['stage']
        except (OSError,ValueError,TypeError):
            pass
        return 10**9, 'stage-unavailable'
    for path in sorted(out.glob('*/agent-log.txt'),key=stage_order):
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= 8*1024**2:
            log('OpenCode — '+stage_order(path)[1], safe(path.read_text(errors='replace')))
    for item in [*result.get('test_reports', []), *result.get('review_reports', [])]:
        if not isinstance(item, dict) or item.get('kind') not in TITLES or item.get('status') not in ('PASS','FAIL','COMPLETED','UNAVAILABLE','DISABLED'):
            continue
        title = TITLES[item['kind']]
        meta = {k:item[k] for k in ('kind','status','exit','attempt','agent','model','requests','successful','preflight_attempts','reason','diagnostic','verdict','command','command_origin','audit_slot','started_ns','ended_ns','policy','critical','high','packet_sha256','scope_evidence_sha256','candidate_sha256','reviewer','design_cycle','design_mode','plan_sha256','blocking_open','advisory_count') if k in item}
        label = safe(json.dumps(meta, ensure_ascii=False))
        body = safe(item.get('text','')) if isinstance(item.get('text',''), str) else ''
        log(title, label+'\n'+body)
        summary = {'kind':item['kind'],'status':item['status']}
        diagnostic = safe_diagnostics(item.get('diagnostic'))
        if diagnostic:
            summary['diagnostic'] = diagnostic
        for key in ('requests', 'successful', 'preflight_attempts'):
            if type(item.get(key)) is int and 0 <= item[key] <= 100000:
                summary[key] = item[key]
        for field in ('design_cycle', 'blocking_open', 'advisory_count'):
            if type(item.get(field)) is int and 0 <= item[field] <= 100000:
                summary[field] = item[field]
        if item.get('reviewer') in ('design','requirements','functional','security'):
            summary['reviewer'] = item['reviewer']
        if item.get('design_mode') in ('strict','fast'):
            summary['design_mode'] = item['design_mode']
        rows.append(summary)
        # Use plain indented text so model-generated Markdown cannot create
        # GitLab quick actions, mentions or a fabricated status heading.
        raw = body.encode()[:45000].decode('utf-8','ignore')
        if raw != body:
            raw += '\n[Rapport tronqué ici ; voir le journal GitHub.]'
        note = f'**{title} — {item["status"]}** (OpenCode V2)\n\n' + '\n'.join('    '+line for line in (label+'\n'+raw).splitlines())
        notes.append(note)
    return rows, notes


def report_file_inventory(result: dict, report: dict, scanner: Path, forbidden: tuple[bytes,...]) -> None:
    # Keep the historical field as the requested/planned paths for backwards
    # compatibility. Publish the actual inventory only after a secret scan.
    report['planned_new_files']=list(report.get('new_files',[]))
    actual_inventory=result.get('file_inventory')
    report['file_inventory_status']='UNAVAILABLE'
    if isinstance(actual_inventory,dict):
        try:
            from opencode_pipeline.v2_confinement import classify_name
            from opencode_pipeline.v2_test_sandbox import scan_output
            keys=('added','modified','removed','added_tests')
            require(set(actual_inventory)==set(keys) and all(isinstance(actual_inventory[k],list) and all(
                isinstance(p,str) and classify_name(p)=='keep' for p in actual_inventory[k]) and
                actual_inventory[k]==sorted(set(actual_inventory[k])) for k in keys), 'file-inventory-invalid')
            from opencode_pipeline.v2_new_files import is_test_addition
            require(not set(actual_inventory['added'])&set(actual_inventory['modified']) and not actual_inventory['removed'] and
                    actual_inventory['added_tests']==[p for p in actual_inventory['added'] if is_test_addition(p)], 'file-inventory-invalid')
            scan_output(json.dumps(actual_inventory,ensure_ascii=False).encode(),scanner,SCANNER_SHA,
                forbidden=forbidden)
            report['actual_file_inventory']=actual_inventory
            report['actual_new_files']=actual_inventory['added']
            report['file_inventory_status']='VERIFIED_TESTED_CANDIDATE'
        except Exception:
            report['file_inventory_status']='UNAVAILABLE'


def send_report_notes(api: GitLab, path: str, notes: list[str]) -> dict:
    sent = 0
    for note in notes:
        try:
            api.request(path + '/notes', {'body':note})
            sent += 1
        except Exception:
            pass  # Never replay an uncertain write or invalidate an existing MR.
    return {'posted':sent, 'expected':len(notes)}


def preflight_limits(env: dict[str, str]) -> tuple[int, int, int, int]:
    from opencode_pipeline.v2_budget import Limits
    for name in ('V2_NPM_METADATA_QUARANTINE', 'V2_PUBLIC_FINGERPRINT_REVIEW'):
        flag(env.get(name, 'true'))
    validate_limits()
    from opencode_pipeline.v2_design_review import mode
    mode(env.get('DESIGN_REVIEW_MODE') or 'strict')
    flag(env.get('DESIGN_REVIEW_FORMAT_RETRY') or 'true')
    try:
        timeout = int(env.get('V2_TEST_TIMEOUT', '120'))
    except ValueError:
        raise ValueError('invalid-test-timeout') from None
    require(valid_test_timeout(timeout), 'invalid-test-timeout')
    try:
        calls, seconds, corrections = (int(env.get(k, d)) for k, d in
                                       (('V2_MAX_CALLS', '12'), ('V2_SECONDS', '180'), ('V2_MAX_CORRECTIONS', '1')))
        Limits(calls, seconds, 1)
        if not 0 <= corrections < calls:
            raise ValueError('correction-budget')
        for name, default in (('V2_REVIEW_CALLS', '20'), ('V2_REVIEW_SECONDS', '180')):
            value = int(env.get(name) or default)
            if value < 1:
                raise ValueError('review-budget')
        for name in ('ACCEPTANCE_FIX_MAX_ATTEMPTS', 'ECC_REVIEW_FIX_MAX_ATTEMPTS', 'DESIGN_REVIEW_MAX_CYCLES'):
            if int(env.get(name) or '1') < 0:
                raise ValueError('review-correction-budget')
    except (ValueError, TypeError):
        raise ValueError('invalid-live-budget') from None
    return calls, seconds, timeout, corrections


def run(env: dict[str, str], temp: Path, report: dict, token: str, key: str) -> None:
    cfg = settings(env)
    strict_dry = flag(env.get('V2_PREFLIGHT_LIVE_CONFIG', 'false')) and flag(env['DRY_RUN_INPUT']) and not flag(env.get('QUALIFY_ONLY_INPUT', 'false'))
    if not flag(env['SONDE_INPUT']) and (strict_dry or (not flag(env['DRY_RUN_INPUT']) and not flag(env.get('QUALIFY_ONLY_INPUT', 'false')))):
        preflight_limits(env)
    api = GitLab(cfg['base'], token)
    p = project_path(cfg['tasks'])
    checkpoint_requested = flag(env.get('CHECKPOINT_INPUT','false'))
    resume_run = env.get('RESUME_RUN_ID_INPUT','').strip()
    resume_checkpoint = None
    if checkpoint_requested or resume_run:
        from scripts.v2_checkpoint_transport import decrypt, keys
        keys(env.get('V2_CHECKPOINT_KEY',''))
        require(bool(env.get('ISSUE_INPUT','').strip()) and not flag(env['SONDE_INPUT']) and not flag(env['DRY_RUN_INPUT'])
                and not flag(env.get('QUALIFY_ONLY_INPUT','false')) and not flag(env.get('BATCH_INPUT','false'))
                and flag(env.get('V2_AUTO_PREPARE','false')), 'acceptance-checkpoint-explicit-live-issue-required')
        if resume_run:
            require(bool(re.fullmatch(r'[1-9][0-9]{0,19}',resume_run)), 'acceptance-checkpoint-run-id')
            resume_checkpoint = temp/'resume-checkpoint'
            decrypt(Path(env['RUNNER_TEMP'])/'v2-checkpoint-download'/'v2-acceptance-checkpoint.gpg',resume_checkpoint,env['V2_CHECKPOINT_KEY'])
    if flag(env['SONDE_INPUT']):
        report.update(status='PASS', mode='sonde', candidate_issues=eligible_issues(api, cfg))
        return
    requested = env.get('ISSUE_INPUT', '').strip()
    st = status_labels(cfg)
    publishing = flag(env['PUBLISH_INPUT']) and not flag(env['DRY_RUN_INPUT']) and not flag(env.get('QUALIFY_ONLY_INPUT','false'))
    if publishing and not requested:
        try:
            recovered = recover(api,cfg,paged_rows,select_issue,minutes=int(env.get('LOCK_STALE_MINUTES') or '120'))
            if recovered:
                report['recovered_issues'] = recovered
        except Exception as exc:
            report['recovery_warning'] = type(exc).__name__
    if requested:
        require(bool(re.fullmatch(r'[1-9][0-9]{0,9}', requested)), 'invalid-issue-number')
        iid = int(requested)
    else:
        candidates = eligible_issues(api, cfg)
        if not candidates:
            report.update(status='PASS', mode='no_work', provider_called=False, published=False)
            return
        # Match V1: the lowest admissible issue number is processed first.
        iid = min(candidates)
    row = api.request(p + '/issues/' + str(iid))
    name, project, target = select_issue(row, cfg, iid, resume=bool(requested))
    snapshot = issue_snapshot(api, cfg['tasks'], iid, cfg['authors'])
    initial_notes = history(api,cfg,iid,paged_rows)
    provenance(api,cfg,iid,paged_rows,initial_notes)
    require(snapshot['title'] == row.get('title') and snapshot['description'] == (row.get('description') or '')
            and snapshot['updated_at'] == row.get('updated_at'), 'issue-changed-during-selection')
    profile = test_profile(env, cfg['repos'][name])
    report.update(issue=iid, issue_project=cfg['tasks'], project=project, target=target,
                  repo_type=cfg['repos'][name].type, test_profile=profile)
    print(f'INFO V2 | Issue #{iid} | Dépôt {project} | Branche {target} | Tests {profile}', flush=True)
    new = new_paths(env, name)
    paths = allowed_paths(env, name)
    commit = branch_commit(api, project, target)
    report.update(issue=iid, issue_project=cfg['tasks'], project=project, target=target, base_commit=commit, test_profile=profile, new_files=list(new))
    work = previous_work(api,project,iid,target)
    if resume_checkpoint is not None:
        require(work is None and not flag(env.get('V2_REWORK_EXISTING') or 'false'), 'acceptance-resume-remote-work-exists')
    if work and work.get('merged'):
        report.update(status='PASS',mode='already_merged',provider_called=False)
        if publishing:
            transition(api,cfg,iid,snapshot,next(x for x in row['labels'] if st.is_status(x)),st.to_test)
        return
    # A retry must never launch another developer on an existing publication.
    # Deliberate rework remains available with an explicit operator switch.
    recovering = publication_recovery(work, requested=requested, rework=flag(env.get('V2_REWORK_EXISTING') or 'false'))
    resolution = env.get('V2_RESOLUTION_COMMIT', '').strip()
    if resolution:
        require(bool(requested) and bool(work) and recovering and bool(re.fullmatch(r'[a-f0-9]{40}', resolution)), 'resume-resolution-explicit-issue-required')
    target_commit = commit
    source = temp / 'target.git'
    if work:
        commit = work['head']
        clone_pinned(source,temp,cfg,project,work['branch'],token,commit)
        from opencode_pipeline.v2_resume import integrate
        target_source = temp / 'target-update.git'
        clone_pinned(target_source,temp,cfg,project,target,token,target_commit)
        git(source,'-c','protocol.file.allow=always','fetch','--no-tags',str(target_source),target_commit)
        if resolution:
            resolution_branch = f'opencode-v2-resolution/issue-{iid}'
            require(branch_commit(api, project, resolution_branch) == resolution, 'resume-resolution-remote-identity')
            resolution_source = temp / 'resolution.git'
            clone_pinned(resolution_source, temp, cfg, project, resolution_branch, token, resolution)
            git(source, '-c', 'protocol.file.allow=always', 'fetch', '--no-tags', str(resolution_source), resolution)
            commit = integrate(source, commit, target_commit, resolution=resolution)
            report['resume_resolution_commit'] = resolution
        else:
            commit = integrate(source,commit,target_commit)
        if commit != work['head']:
            report['resume_integrated_commit'] = commit
        report.update(resume_branch=work['branch'],resume_mr=work['mr_iid'],resume_commit=work['head'])
    else:
        clone_pinned(source, temp, cfg, project, target, token, commit)
    files = inventory(source, commit)
    # Explicit operator restrictions remain authoritative. In their absence,
    # derive exact editable paths from the pinned tree, never from a glob or
    # an issue-controlled permission list.
    if recovering:
        # A remote feature branch without a MR is a publication recovery.
        # Do not invent another test or development scope.
        paths, new = tuple(p for p in files if not protected_edit(p)), ()
        report['scope_mode'] = 'publication_recovery'
    elif not paths and not new:
        scope_task = issue_to_task(row | {'labels':[statuses.TODO]+[x for x in row['labels'] if not st.is_status(x)]})
        if scope_task is None:
            raise ValueError('issue-status-todo-required')
        paths, new = derive_scope(files, profile, iid, scope_task['Prompt'])
        report['scope_mode'] = 'automatic'
    else:
        report['scope_mode'] = 'explicit'
    report.update(editable_count=len(paths), new_files=list(new))
    if recovering:
        plan(profile,set(files))
    else:
        check_inventory(files, paths, profile, new)
    qualification_only = flag(env.get('QUALIFY_ONLY_INPUT', 'false'))
    if flag(env['DRY_RUN_INPUT']) and not qualification_only:
        if strict_dry and not recovering:
            model = env.get('MODEL_DEV') or 'opencode/big-pickle'
            review = review_options(env, model)
            from scripts.v2_ext_central_model_policy import preflight
            policy = preflight(resolve_legacy('V2_CENTRAL_CONFIG_JSON', env), model, review)
            if policy is not None:
                report['v2_model_policy'] = policy
            from opencode_pipeline.v2_external_gateway import external_model
            from opencode_pipeline.v2_native_provider import ROUTES
            strict_models = [model, *(v for k, v in review.items() if k.endswith('_model') and isinstance(v, str) and v),
                      *review['agent_models'].values()]
            require(not any(external_model(v) for v in strict_models), 'external-gateway-not-qualified')
            for selected in dict.fromkeys(strict_models):
                require('/' in selected, 'configured-model-provider-required')
                provider_api_key(env, key if selected.startswith('opencode/') or selected.partition('/')[0] not in ROUTES else '', selected)
            report['live_config_preflight'] = 'LOCAL_CHECKS_PASS'
        report.update(status='PASS', mode='dry_run', provider_called=False, published=False)
        return
    report['image_scan_policy'] = {
        'require_images': flag(env.get('V2_REQUIRE_QUALIFIED_IMAGES','false')),
        'npm_metadata_quarantine': flag(env.get('V2_NPM_METADATA_QUARANTINE','true')),
        'public_fingerprint_review': flag(env.get('V2_PUBLIC_FINGERPRINT_REVIEW','true')),
    }
    # From here on, explicit live dispatch. The trusted runner can prepare the
    # real resources itself; manual admitted-resource mode remains compatible.
    model = env.get('MODEL_DEV') or 'opencode/big-pickle'
    review = review_options(env, model)
    from scripts.v2_ext_central_model_policy import preflight
    policy = preflight(resolve_legacy('V2_CENTRAL_CONFIG_JSON', env), model, review)
    if policy is not None:
        report['v2_model_policy'] = policy
        review['v2_model_pin'] = policy['active_model']
    from opencode_pipeline.v2_external_gateway import external_model
    from opencode_pipeline.v2_native_provider import ROUTES
    chosen_models = [model, *(v for k, v in review.items() if k.endswith('_model') and isinstance(v, str)),
                     *review['agent_models'].values()]
    require(not any(external_model(chosen) for chosen in chosen_models), 'external-gateway-not-qualified')
    native_key_files = {}
    native_keys = []
    if not qualification_only and not recovering:
        key = provider_api_key(env, key if model.startswith('opencode/') or model.partition('/')[0] not in ROUTES else '', model)
        models = [v for k,v in review.items() if k.endswith('_model') and isinstance(v,str) and '/' in v]
        models.extend(review['agent_models'].values())
        for chosen in models:
            provider_name = chosen.partition('/')[0]
            if provider_name in native_key_files or provider_name not in ROUTES or provider_name == model.partition('/')[0]:
                continue
            try:
                credential = provider_api_key(env, env.get('OPENCODE_API_KEY','') if provider_name=='opencode' else '', chosen)
            except ValueError:
                continue  # unavailable secondary role is reported by the service
            path = temp / ('native-'+provider_name+'.key')
            private_write(path,credential)
            native_key_files[provider_name]=str(path)
            native_keys.append(credential.encode())
        review['native_key_files']=native_key_files
    keyfile, gitkey, providerfile = (temp / n for n in ('provider.key', 'gitlab.key', 'provider.json'))
    # Native file permission/format checks, not a provider-specific length
    # requirement. No separate provider call before resource preparation.
    automatic = flag(env.get('V2_AUTO_PREPARE', 'false'))
    resources = RESOURCES
    unqualified = automatic and not qualification_only
    if not qualification_only and not recovering:
        if policy is not None:
            require(unqualified and model.partition('/')[0] in ROUTES, 'v2-model-policy-native-only')
        if review['commit_message'] or review['git_author_name']:
            require(unqualified, 'v2-commit-policy-native-only')
    if review['agent_models'] and not (qualification_only or recovering):
        require(unqualified and model.partition('/')[0] in ROUTES, 'ecc-agent-model-map-native-only')
    if review['tdd_required'] and not (qualification_only or recovering):
        require(unqualified and review['tdd'] and (review['tdd_mode']=='characterization' or review['tdd_refactor']), 'tdd-required-native-cycle-unavailable')
    evidence_sha = env.get('V2_ECC_EVIDENCE_SHA256', '')
    compose_env = clean_env()
    if automatic:
        from opencode_pipeline.v2_real_flow import private_key
        from scripts.v2_actions_prepare import prepare as prepare_resources
        if not qualification_only:
            private_write(keyfile, key)
            private_write(gitkey, token)
            if not recovering:
                private_key(keyfile)
            private_key(gitkey)
        provider_name, sep, _ = model.partition('/')
        require(bool(sep), 'configured-model-provider-required')
        example = json.loads((ROOT / 'config/v2-direct/provider.example.json').read_text())
        url = env.get('V2_PROVIDER_BASE_URL') or (ROUTES[provider_name][0] if provider_name in ROUTES else (example['base_url'] if provider_name == example['provider'] else ''))
        require(bool(url), 'provider-base-url-required-for-selected-provider')
        resources = temp / 'resources'
        def stage(name: str) -> None:
            report['preparation_phase'] = name
            print(json.dumps({'v2_preparation_phase': name}), flush=True)
        prepared: dict[str, Any] | None
        if unqualified:
            scan_runtime = flag(env.get('V2_REQUIRE_QUALIFIED_IMAGES', 'false'))
            prepared = prepare_resources(resources, profile, provider_name, url, stage, source=source, commit=commit,
                                         files=files, qualification=False,
                                         scan_runtime=scan_runtime, native_providers=tuple(native_key_files))
            require(not scan_runtime or prepared.get('qualification') == 'IMAGES_ONLY', 'runtime-image-qualification-required')
            lock, scanner, refs, provider = runtime_resources(resources)
            require(prepared['lock'] == lock['content_key'], 'runtime-manifest-identity-mismatch')
            report['qualification'] = {'status': 'IMAGES_ONLY' if scan_runtime else 'NOT_PERFORMED', 'lock': lock['content_key']}
            if scan_runtime and type(prepared.get('metadata_quarantined')) is int:
                report['qualification']['metadata_quarantined'] = prepared['metadata_quarantined']
            compose_env |= {'V2_DIRECT_PROXY_IMAGE': 'opencode-v2-direct-proxy:prepared',
                            'V2_DIRECT_CONFIG_DIR': str(resources / 'build-contexts/proxy')}
            allowlist_path = resources / 'build-contexts/proxy/allowlist.txt'
        else:
            from scripts import v2_actions_cache as cache
            try:
                cache_dir = cache.cache_root(env)
                cache_id = cache.cache_key(profile, provider_name, url, source, commit, files) if cache_dir else None
            except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
                # The cache is optional and cannot prevent a normal preparation.
                cache_dir = cache_id = None
                print(json.dumps({'v2_qualification_cache': 'unavailable-rebuild'}), flush=True)
            prepared = cache.restore(cache_dir, cache_id, resources) if cache_dir and cache_id is not None else None
            cache_hit = prepared is not None
            if prepared is not None:
                stage('reuse-qualified-resources')
            else:
                prepared = prepare_resources(resources, profile, provider_name, url, stage, source=source, commit=commit, files=files)
            report['qualification_cache'] = 'hit' if cache_hit else 'prepared'
            evidence_sha = prepared['ecc_evidence_sha256']
            lock, scanner, refs, provider = admitted_resources(resources, local=True)
            require(prepared['lock'] == lock['content_key'], 'prepared-lock-identity-mismatch')
            compose_env |= {'V2_DIRECT_PROXY_IMAGE': 'opencode-v2-direct-proxy:prepared',
                            'V2_DIRECT_CONFIG_DIR': str(resources / 'build-contexts/proxy')}
            report['qualification'] = {'scope': 'local-image-admission-and-synthetic-ecc',
                                       'lock': lock['content_key'], 'ecc_evidence_sha256': evidence_sha}
            allowlist_path = resources / 'build-contexts/proxy/allowlist.txt'
    else:
        lock, scanner, refs, provider = admitted_resources(resources)
        allowlist_path = ROOT / 'config/v2-direct/allowlist.txt'
    upstream_model(provider, model)
    host = urlsplit(provider['base_url']).hostname
    require(host in allowlist_path.read_text().splitlines(), 'provider-host-not-in-operator-allowlist')
    cgroup = require_daemon(env, lambda fmt: command(['docker', 'info', '--format', fmt], timeout=30, capture=True))
    report['docker_cgroup_version'] = cgroup
    from scripts.ecc_v2_port.real_guidance import guidance
    from scripts.v2_ecc_evidence import import_proof
    guidance(resources / 'ecc-source.zip', 'tdd')
    print('INFO V2 | Hôte Docker compatible, catalogue ECC vérifié, fournisseur configuré', flush=True)
    if unqualified:
        restore_images(lock, refs, provider, local=True)
    else:
        evidence = resources / 'ecc-joint-evidence.zip'
        proof_dir = temp / 'ecc-proof'
        proof_dir.mkdir(mode=0o700)
        require(bool(re.fullmatch(r'[a-f0-9]{64}', evidence_sha)) and sha(evidence) == evidence_sha, 'ecc-evidence-operator-pin-required')
        import_proof(evidence, evidence_sha, lock, proof_dir)
        if automatic:
            restore_images(lock, refs, provider, local=True)
            if cache_dir and cache_id is not None and not cache_hit:
                # Only after the genuine lock, ECC evidence and image identities
                # have all been rechecked. Saving is optional, never an IA gate.
                try:
                    cache.save(cache_dir, cache_id, resources, refs)
                    if env.get('GITHUB_OUTPUT'):
                        with Path(env['GITHUB_OUTPUT']).open('a') as f:
                            f.write('qualified_cache_ready=true\n')
                except Exception as exc:
                    print(json.dumps({'v2_qualification_cache': 'save-unavailable', 'error_type': type(exc).__name__}), flush=True)
        else:
            restore_images(lock, refs, provider)
    if cgroup == 1:
        # Before any claim or model call: the v1 kernel must enforce the limits.
        probe_cgroup_v1(lambda argv: command(argv, timeout=setting("v2_actions.compose_timeout", 90), capture=True),
                        lock['images']['helper']['image_id'], resources / 'seccomp.json')
        report['cgroup_v1_enforcement'] = 'VERIFIED'
    if qualification_only:
        report.update(status='PASS', mode='qualification_only', provider_called=False, published=False)
        return
    if not automatic:
        private_write(keyfile, key)
        private_write(gitkey, token)
    private_write(providerfile, json.dumps(provider))
    limits = preflight_limits(env)
    compose = ['docker', 'compose', '-f', str(ROOT / 'docker-compose.v2-direct.yml')]
    out = temp / 'out'
    report.update(mode='live', model=model, published=False, status='FAIL')
    claimed = False
    notes: list[str] = []
    try:
        command(compose + ['up', '-d', '--no-build'], timeout=setting("v2_actions.compose_timeout", 90), env=compose_env)
        # Recheck the selected issue (including labels), before the real adapter's
        # own snapshot and before any model call.
        fresh = api.request(p + '/issues/' + str(iid))
        require(select_issue(fresh, cfg, iid, resume=bool(requested)) == (name, project, target) and fresh.get('updated_at') == snapshot['updated_at']
                and fresh.get('description') == row.get('description') and fresh.get('title') == row.get('title'), 'issue-changed-before-run')
        require(previous_work(api,project,iid,target) == work,'prior-v2-work-changed')
        provenance(api,cfg,iid,paged_rows,history(api,cfg,iid,paged_rows))
        if publishing:
            snapshot = transition(api,cfg,iid,snapshot,next(x for x in fresh['labels'] if st.is_status(x)),st.in_progress)
            claimed = True
            report['issue_claimed'] = True
        args = [sys.executable, '-m', 'scripts.v2_operator', 'issue-run' if unqualified else 'ecc-issue-run',
                '--source', str(source), '--commit', commit, '--out', str(out),
                '--scanner', str(scanner), '--scanner-sha256', SCANNER_SHA,
                '--lock', str(resources / 'agent-image.lock.json'), '--seccomp', str(resources / 'seccomp.json'),
                '--key-file', str(keyfile), '--gitlab-key-file', str(gitkey), '--model', model,
                '--provider-config', str(providerfile), '--egress-network', 'opencode-v2-direct-internal',
                '--gitlab-url', cfg['base'], '--project', project, '--target', target,
                '--issue-project', cfg['tasks'], '--issue', str(iid),
                '--ecc-source', str(resources / 'ecc-source.zip'), '--monitor-dir', str(temp / 'monitor'),
                '--test-profile', profile, '--max-calls', str(limits[0]), '--seconds', str(limits[1]), '--timeout', str(limits[2]),
                '--max-corrections', str(limits[3]), '--authorize-real-provider']
        if unqualified:
            args += ['--runtime-unqualified']
        else:
            args += ['--ecc-joint-evidence', str(evidence), '--ecc-evidence-sha256', evidence_sha]
        for allowed_path in (*paths, *new):
            args += ['--allow', allowed_path]
        for new_path in new:
            args += ['--new-file', new_path]
        for author in cfg['authors']:
            args += ['--allowed-author', author]
        args += ['--expected-issue-sha256',hashlib.sha256(json.dumps(snapshot,sort_keys=True).encode()).hexdigest()]
        if resume_checkpoint is not None:
            args += ['--resume-candidate',str(resume_checkpoint)]
        if work:
            args += ['--resume-work',json.dumps(work | {'target_commit':target_commit, 'local_commit':commit, 'recover_publication':recovering})]
        if flag(env['PUBLISH_INPUT']):
            args.append('--authorize-draft-publication')
        review['design'] = review['design'] and (env.get('DESIGN_REVIEW_REQUIRED')=='true' or (env.get('DESIGN_REVIEW_LABEL') or 'design::required') in fresh.get('labels',[]))
        if unqualified:
            args += ['--review-options', json.dumps(review)]
            print('INFO V2 | Revues consultatives : ' + json.dumps({k:review[k] for k in ('review','security','shield')}), flush=True)
        try:
            review_rounds = 1+max(0,int(review['review_fixes']))+max(0,int(review['acceptance_fixes']))
            from opencode_pipeline.v2_design_review import session_budget
            design_rounds = session_budget(review)
            from opencode_pipeline.v2_issue_criteria import criteria
            acceptance_batches = (len(criteria(snapshot['description']))+3)//4 if review['acceptance'] else 0
            # At most one extra baseline session for generic AGENTS compliance.
            acceptance_batches += int(bool(acceptance_batches))
            # Each acceptance batch can get one format-only retry. Scope has
            # bounded complete evidence packets, one synthesis and one retry.
            acceptance_batches *= 2
            from opencode_pipeline.v2_semantic_scope import MAX_SCOPE_SEGMENTS
            scope_sessions = MAX_SCOPE_SEGMENTS + 2 if review.get('scope_review') else 0
            review_time = max(0,int(review['seconds']))*((9+scope_sessions+len(review.get('extra_commands',[]))+acceptance_batches)*review_rounds+design_rounds+int(bool(review.get('tdd_refactor') and review.get('tdd')))) if unqualified else 0
        except ValueError:
            review_time = 0  # invalid review options are reported, not a development gate
        proc = run_with_progress(args, temp / 'monitor',
                         max(setting("v2_actions.supervisor_min_seconds", 900), (limits[3]+1)*(limits[1]+2*limits[2]+120)+180+review_time+(int(review['seconds'])+2*limits[2]+120 if unqualified and review['tdd'] else 0)))
        # Retain safe progress and exit status even when the child has no JSON.
        report['pipeline_exit'] = proc.returncode
        try:
            progress = progress_snapshot(temp / 'monitor')
            report['last_phase'] = progress['phase']
            report['phases'] = [r['phase'] for r in progress['history']]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        # Never upload raw CLI output, prompt, target source or run directory.
        try:
            result = json.loads(proc.stdout)
        except (ValueError, UnicodeError):
            raise ValueError('real-v2-no-json-result') from None
        require(isinstance(result, dict), 'real-v2-invalid-result')
        report['published'] = result.get('published') is True
        candidate_digest = result.get('acceptance_candidate_sha256')
        if isinstance(candidate_digest,str) and re.fullmatch(r'[a-f0-9]{64}',candidate_digest):
            report['acceptance_candidate_sha256']=candidate_digest
        final_gates = final_gate_statuses(result.get('review_reports',[]))
        if final_gates:
            report['final_gates']=final_gates
        if review.get('scope_review') and unqualified and not recovering:
            report['scope_review_required']=True
        scope=result.get('semantic_scope')
        if isinstance(scope,dict) and scope.get('status') in ('PASS','FAIL','UNVERIFIABLE') and all(
                isinstance(scope.get(k),str) and re.fullmatch(r'[a-f0-9]{64}',scope[k]) for k in
                ('baseline_sha256','candidate_sha256','scope_evidence_sha256')):
            report['semantic_scope']={k:scope[k] for k in ('status','baseline_sha256','candidate_sha256','scope_evidence_sha256')}
            if isinstance(scope.get('model'),str) and re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.:/-]+',scope['model']):
                report['semantic_scope']['model']=scope['model']
            for k in ('requests','successful'):
                if type(scope.get(k)) is int and scope[k]>=0:
                    report['semantic_scope'][k]=scope[k]
            from opencode_pipeline.v2_semantic_scope import (
                MAX_SCOPE_SEGMENTS,
                SCOPE_SCHEMA,
            )
            segments=scope.get('segment_sha256')
            if scope.get('schema')==SCOPE_SCHEMA:
                # Retain the version even if auxiliary proof is invalid, so
                # the verifier cannot mistake it for an older valid report.
                report['semantic_scope']['schema']=SCOPE_SCHEMA
            if (scope.get('schema')==SCOPE_SCHEMA and scope.get('policy') in ('DIFFERENTIAL','ADDITIVE_ONLY')
                    and all(isinstance(scope.get(k),str) and re.fullmatch(r'[a-f0-9]{64}',scope[k]) for k in ('objective_sha256','contract_sha256'))
                    and isinstance(segments,list) and 1<=len(segments)<=MAX_SCOPE_SEGMENTS
                    and all(isinstance(v,str) and re.fullmatch(r'[a-f0-9]{64}',v) for v in segments)
                    and len(set(segments))==len(segments)
                    and (scope.get('synthesis_sha256') is None or isinstance(scope['synthesis_sha256'],str) and re.fullmatch(r'[a-f0-9]{64}',scope['synthesis_sha256']))):
                report['semantic_scope'].update({k:scope.get(k) for k in ('schema','policy','objective_sha256','contract_sha256','segment_sha256','synthesis_sha256')})
        if isinstance(result.get('tested_candidate_sha256'),str) and re.fullmatch(r'[a-f0-9]{64}',result['tested_candidate_sha256']):
            report['tested_candidate_sha256']=result['tested_candidate_sha256']
        report_file_inventory(result,report,scanner,(token.encode(),key.encode(),*native_keys,env.get('V2_CHECKPOINT_KEY','').encode()))
        if result.get('resumed_candidate') is True:
            report['resumed_candidate'] = True
            report['development_called'] = False
        if result.get('acceptance_checkpoint_saved') is True and checkpoint_requested:
            from scripts.v2_checkpoint_transport import encrypt
            try:
                report['acceptance_checkpoint_sha256']=encrypt(out,Path(env['RUNNER_TEMP'])/'v2-acceptance-checkpoint.gpg',env['V2_CHECKPOINT_KEY'])
                report['acceptance_checkpoint_saved']=True
            except (OSError, ValueError):
                report['acceptance_checkpoint_saved']=False
                report['acceptance_checkpoint_error']='checkpoint-encryption-failed'
        if result.get('tdd_status') in ('BASELINE_NOT_GREEN','RED_NOT_OBSERVED','RED_OBSERVED','RED_GREEN_OBSERVED','RED_GREEN_REFACTOR_OBSERVED','CHARACTERIZATION_GREEN','CHARACTERIZATION_GREEN_OBSERVED','CHARACTERIZATION_FAILED','UNAVAILABLE'):
            report['tdd_status']=result['tdd_status']
        if result.get('tdd_mode') in ('red-green','characterization'):
            report['tdd_mode']=result['tdd_mode']
        if isinstance(result.get('native_generations'),list):
            # Host-generated counters, model identifiers and hashes only; no raw agent output.
            report['native_generations']=result['native_generations']
        from opencode_pipeline.v2_live_evidence import audit_summary
        report['native_audits']=audit_summary(result.get('review_reports',[]))
        frozen = result.get('tdd_frozen_tests')
        if isinstance(frozen,dict) and frozen and all(isinstance(k,str) and re.fullmatch(r'[a-f0-9]{64}',str(v)) for k,v in frozen.items()):
            report['tdd_frozen_count']=len(frozen)
            report['tdd_frozen_sha256']=hashlib.sha256(json.dumps(frozen,sort_keys=True).encode()).hexdigest()
        if result.get('resumed_publication') is True:
            report['resumed_publication'] = True
            report['provider_called'] = False
        report['native_ecc_hooks_requested'] = result.get('native_ecc_hooks_requested') is True
        if result.get('provider_transport') in ('native-opencode', 'gateway'):
            report['provider_transport'] = result['provider_transport']
        if type(result.get('test_exit')) is int:
            report['test_exit'] = result['test_exit']
        if type(result.get('prior_suite_required')) is bool:
            report['prior_suite_required'] = result['prior_suite_required']
        if isinstance(result.get('prior_suite_exits'), list) and all(type(x) is int for x in result['prior_suite_exits']):
            report['prior_suite_exits'] = result['prior_suite_exits']
        meta = result.get('commit_metadata')
        if (isinstance(meta,dict) and meta.get('source') in ('ecc','controller','deterministic-disabled')
                and re.fullmatch(r'[a-f0-9]{64}', str(meta.get('subject_sha256','')))
                and meta.get('identity') in ('operator','pilot-default')
                and type(meta.get('generation_required')) is bool):
            report['commit_metadata'] = {k:meta[k] for k in ('source','subject_sha256','identity','generation_required')}
        for field in ('commit_before', 'commit_after'):
            if re.fullmatch(r'[a-f0-9]{40}', str(result.get(field, ''))):
                report[field] = result[field]
        publication = result.get('publication') or {}
        if report['published'] and valid_web_url(publication.get('mr_url'), cfg['base']):
            report['mr_url'] = publication['mr_url']
        if isinstance(result.get('error_type'), str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', result['error_type']):
            report['pipeline_error_type'] = result['error_type']
        detail = safe_diagnostics(result.get('failure_detail'))
        if detail:
            report['pipeline_failure_detail'] = detail
        location = result.get('error_location')
        if isinstance(location, str) and re.fullmatch(r'(?:scripts|opencode_pipeline)/[A-Za-z0-9_/]+\.py:[1-9][0-9]{0,6}', location):
            report['pipeline_error_location'] = location
        # Reports are independent of the verified publication result. No issue
        # notes before publish_draft's strict snapshot checks or status feedback.
        notes = []
        try:
            rows, notes = operation_reports(result, out, scanner, (token.encode(), key.encode(), *native_keys, env.get('V2_CHECKPOINT_KEY','').encode()))
            if rows:
                report['operation_reports'] = rows
        except Exception as exc:
            report['operation_reports_error'] = type(exc).__name__
        if result.get('status') == 'BLOCKED' and isinstance(result.get('reason'), str) and re.fullmatch(r'[a-z][a-z0-9-]{2,100}', result['reason']):
            report.update(status='BLOCKED', reason=result['reason'])
            if result.get('provider_called') is False:
                report['provider_called'] = False
            return
        require(proc.returncode == 0 and result.get('status') == 'PASS', 'real-v2-run-failed')
        require(not flag(env['PUBLISH_INPUT']) or report['published'], 'draft-publication-not-verified')
        report['status'] = 'PASS'
        # Publication always advances the issue, regardless of the legacy feedback input.
        if report['published']:
            report['issue_feedback'] = (published_feedback(api, cfg, iid, snapshot, report['mr_url'], source=st.in_progress if claimed else st.todo)
                                        if 'mr_url' in report else 'FAILED_OR_UNCERTAIN')
            if report['issue_feedback'] == 'PASS' and notes:
                report['reports_feedback'] = send_report_notes(api, p + '/issues/' + str(iid), notes)
    finally:
        if claimed and not report.get('published'):
            try:
                # If publication may have succeeded remotely, do not label an
                # uncertain result as failed; next resume rechecks GitLab.
                current = previous_work(api,project,iid,target)
                if current != work:
                    report['issue_failure_feedback'] = 'PUBLICATION_UNCERTAIN'
                else:
                    detail = report.get('pipeline_failure_detail', {})
                    statuses_http = (detail.get('gateway') or {}).get('http_statuses',[])
                    limited = 429 in statuses_http
                    retry = limited and bool(token_user(api,cfg)) and len(recent_rate_limits(api,cfg,initial_notes)) < cfg['requeue_max']
                    destination = st.todo if retry else st.error
                    transition(api,cfg,iid,snapshot,st.in_progress,destination)
                    report['issue_failure_feedback'] = destination
                    if notes:
                        report['reports_feedback'] = send_report_notes(api,p+'/issues/'+str(iid),notes)
                    note = 'OpenCode V2 : exécution non publiée ; consulter le journal GitHub Actions. Statut : '+destination
                    if isinstance(report.get('reason'),str) and re.fullmatch(r'[a-z][a-z0-9-]{2,100}',report['reason']):
                        note += '\nMotif contrôleur : '+report['reason']
                    if retry:
                        note = RATE_MARKER+'\nLimite de débit HTTP 429. Nouvelle tentative automatique après '+str(cfg['backoff_seconds'])+' secondes.'
                    try:
                        api.request(p+'/issues/'+str(iid)+'/notes',{'body':note})
                    except Exception:
                        report['issue_failure_note'] = 'FAILED_OR_UNCERTAIN'
            except Exception:
                report['issue_failure_feedback'] = 'FAILED_OR_UNCERTAIN'
        # A GitHub-hosted runner is ephemeral. Do not delete target GitLab refs.
        subprocess.run(compose + ['down'], env=compose_env, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=setting("v2_actions.compose_timeout", 90), check=False)


def reason_code(exc: Exception) -> str:
    reason = str(exc)
    return reason if isinstance(exc, ValueError) and re.fullmatch(r'[a-z][a-z0-9-]{2,100}', reason) else type(exc).__name__


def dispatch(env: dict[str, str], temp: Path, report: dict, token: str, key: str) -> None:
    # Explicit, bounded batch: no implicit processing of all issues, no
    # reuse of an uncertain branch, no repeated task on failure.
    if not flag(env.get('BATCH_INPUT', 'false')):
        run(env, temp, report, token, key)
        return
    require(not flag(env.get('CHECKPOINT_INPUT','false')) and not env.get('RESUME_RUN_ID_INPUT','').strip(), 'batch-incompatible-checkpoint')
    require(not flag(env['SONDE_INPUT']) and not env.get('ISSUE_INPUT', '').strip() and not flag(env.get('V2_REWORK_EXISTING') or 'false') and not env.get('V2_RESOLUTION_COMMIT', '').strip(), 'batch-incompatible-inputs')
    require(not env.get('ALLOW_INPUT', '').strip() and not env.get('NEW_INPUT', '').strip(), 'batch-requires-per-project-allowlist')
    limit = env.get('BATCH_LIMIT_INPUT', '1')
    require(bool(re.fullmatch(r'[1-9][0-9]*', limit)), 'positive-batch-limit-required')
    cfg = settings(env)
    candidates = eligible_issues(GitLab(cfg['base'], token), cfg)
    chosen = candidates[:int(limit)]
    report.update(status='PASS', mode='batch', published=False, candidate_issues=candidates, selected_issues=chosen, results=[])
    for iid in chosen:
        child = temp / ('issue-' + str(iid))
        child.mkdir(mode=0o700)
        row = {'issue': iid, 'status': 'FAIL', 'published': False}
        try:
            run(env | {'ISSUE_INPUT': str(iid), 'BATCH_INPUT': 'false'}, child, row, token, key)
        except Exception as exc:
            row.update(status='FAIL' if row.get('mode') == 'live' else 'BLOCKED', reason=reason_code(exc))
        report['results'].append(row)
        report['published'] = report['published'] or row['published']
        if row['status'] != 'PASS' or row.get('issue_feedback') in ('FAILED_OR_UNCERTAIN', 'ISSUE_CHANGED'):
            report['status'] = row['status'] if row['status'] != 'PASS' else 'BLOCKED'
            report['remaining_issues'] = chosen[len(report['results']):]
            return


def main() -> int:
    token = os.environ.pop('GITLAB_TOKEN', '')
    key = os.environ.pop('OPENCODE_API_KEY', '')
    auth_json = os.environ.pop('OPENCODE_AUTH_JSON', '')
    openrouter_key = os.environ.pop('OPENROUTER_API_KEY', '')
    checkpoint_key = os.environ.pop('V2_CHECKPOINT_KEY','')
    env = dict(os.environ)
    env['V2_CHECKPOINT_KEY']=checkpoint_key
    env['OPENROUTER_API_KEY'] = openrouter_key
    env['OPENCODE_API_KEY'] = key
    env['OPENCODE_AUTH_JSON'] = auth_json
    report: dict = {'status': 'FAIL', 'production_ready': False, 'published': False}
    destination = Path(env['RUNNER_TEMP']) / 'pipeline-v2-summary.json'
    os.umask(0o077)
    try:
        require(bool(token), 'gitlab-token-required')
        require(env.get('OPENCODE_RUNTIME') == 'v2', 'v2-runtime-required')
        if env.get('GITHUB_SHA'):
            commit=git(ROOT,'rev-parse','HEAD').decode().strip()
            tree=git(ROOT,'rev-parse','HEAD^{tree}').decode().strip()
            require(commit==env['GITHUB_SHA'] and bool(re.fullmatch(r'[a-f0-9]{40}',tree))
                    and not git(ROOT,'status','--porcelain','--untracked-files=no'), 'v2-engine-checkout-mismatch')
            report.update(engine_commit=commit,engine_tree=tree)
        with tempfile.TemporaryDirectory(prefix='pipeline-v2-', dir=destination.parent) as folder:
            dispatch(env, Path(folder).resolve(), report, token, key)
    except Exception as exc:
        report['status'] = 'BLOCKED' if report.get('mode') != 'live' else 'FAIL'
        report['reason'] = reason_code(exc)
    try:
        selected_model = env.get('MODEL_DEV') or 'opencode/big-pickle'
        selected_key = provider_api_key(env, '' if selected_model.startswith('openrouter/') else key, selected_model)
    except ValueError:
        selected_key = ''
    if any(s and s in str(report) for s in (token, key, selected_key, auth_json, openrouter_key, checkpoint_key)):
        report = {'status': 'FAIL', 'reason': 'redacted', 'production_ready': False}
    text = json.dumps(report, sort_keys=True, ensure_ascii=True)
    destination.write_text(text + '\n')
    # Short, separate host fields survive runner/UI line truncation. Full JSON remains in artifact.
    for field in ('status','reason','published','tdd_status','test_exit','issue_failure_feedback','production_ready'):
        if field in report:
            print('RESULT V2 | '+field+' = '+json.dumps(report[field],ensure_ascii=True),flush=True)
    print(text)
    return int(report['status'] != 'PASS')


if __name__ == '__main__':
    raise SystemExit(main())
