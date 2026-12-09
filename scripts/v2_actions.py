"""GitHub Actions adapter for the existing real V2 pilot, never V1.

Only trusted operator configuration selects projects, paths, resources and models.
No qualification is manufactured here. No target code is executed on the host.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from opencode_pipeline.config import _parse_repos
from opencode_pipeline.gitlab_client import _extract_section, issue_to_task
from opencode_pipeline.gitlab_url import normalize_gitlab_url, valid_web_url
from opencode_pipeline.v2_confinement import classify_name
from opencode_pipeline.v2_direct_provider import upstream_model, validate_config
from opencode_pipeline.v2_image_lock import load_lock, policy_key, sha
from opencode_pipeline.v2_real_git import git, inventory
from opencode_pipeline.v2_real_publish import GitLab, branch_commit, branch_path, issue_snapshot, project_path
from opencode_pipeline.v2_staging import scanner_identity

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
                branch=env.get('GIT_DEFAULT_BRANCH') or 'main')


def select_issue(row: dict, cfg: dict, iid: int) -> tuple[str, str, str]:
    require(type(iid) is int and iid > 0 and row.get('iid') == iid and row.get('state') == 'opened', 'issue-not-open')
    require((row.get('author') or {}).get('username') in cfg['authors'], 'issue-author-not-allowed')
    require(_extract_section(row.get('description') or '', 'Prompt') != '', 'issue-prompt-required')
    task = issue_to_task(row)
    require(task is not None, 'issue-status-todo-required')
    names = csv(task['Repo'])
    require(len(names) == 1 and names[0] in cfg['repos'], 'issue-single-configured-repo-required')
    repo = cfg['repos'][names[0]]
    require(repo.type == 'python', 'v2-only-python-unittest-supported')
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
    require(bool(paths) and len(set(paths)) == len(paths) and all(
        p and classify_name(p) == 'keep' and p.split('/')[0].casefold() != 'tests' for p in paths),
        'explicit-existing-edit-paths-required')
    return paths


def check_inventory(files: dict, paths: tuple[str, ...]) -> None:
    require(set(paths) <= set(files), 'allowed-file-not-in-target-commit')
    require(any(p.startswith('tests/') and p.rsplit('/', 1)[-1].startswith('test') and p.endswith('.py')
                for p in files), 'target-has-no-python-unittest-files')


def private_write(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(text)


def clean_env() -> dict[str, str]:
    return {k: os.environ[k] for k in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'OPENCODE_RUNTIME') if k in os.environ}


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
                 '--', cfg['base'] + '/' + project + '.git', str(source)], timeout=180, env=env)
    finally:
        helper.unlink(missing_ok=True)
    require(git(source, 'rev-parse', 'HEAD').decode().strip() == commit, 'target-moved-during-clone')


def prior_publication(api: GitLab, project: str, iid: int) -> bool:
    # Refuse a previous branch even if MR creation was interrupted. Never replay
    # an uncertain publication. A new human-approved issue is the retry unit.
    prefix = f'opencode-v2/issue-{iid}-'
    p = project_path(project)
    rows = api.request(p + '/repository/branches?' + urlencode({'search': '^' + prefix, 'per_page': 100}))
    require(isinstance(rows, list) and all(isinstance(r, dict) for r in rows), 'gitlab-branch-list-invalid')
    if any(str(r.get('name', '')).startswith(prefix) for r in rows):
        return True
    rows = api.request(p + '/merge_requests?' + urlencode({'scope': 'all', 'state': 'all', 'search': f'OpenCode V2 issue {iid}', 'per_page': 100}))
    require(isinstance(rows, list) and all(isinstance(r, dict) for r in rows) and len(rows) < 100, 'gitlab-mr-list-invalid-or-truncated')
    return any(str(r.get('source_branch', '')).startswith(prefix) for r in rows)


def admitted_resources(root: Path) -> tuple[dict, Path, dict, dict]:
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
    scanner_identity(scanner, SCANNER_SHA)
    lock = load_lock(lock_path, root / 'seccomp.json', scanner, SCANNER_SHA)
    refs = json.loads((root / 'registry.json').read_text())
    require(isinstance(refs, dict) and set(refs) == {'agent', 'helper', 'test', 'gateway', 'proxy'}
            and all(isinstance(v, str) and PIN.fullmatch(v) for v in refs.values()), 'registry-digests-required')
    provider = validate_config(json.loads((root / 'provider.json').read_text()))
    return lock, scanner, refs, provider


def restore_images(lock: dict, refs: dict, provider: dict) -> None:
    for role, ref in refs.items():
        command(['docker', 'pull', '--platform', 'linux/amd64', ref], timeout=600)
        image = command(['docker', 'image', 'inspect', '--format', '{{.Id}}', ref], timeout=30, capture=True)
        expected = provider['proxy_image'] if role == 'proxy' else lock['images'][role]['image_id']
        require(image == expected, 'qualified-image-id-mismatch-' + role)
        if role == 'proxy':
            command(['docker', 'tag', ref, 'opencode-egress-proxy'], timeout=30)


def run(env: dict[str, str], temp: Path, report: dict, token: str, key: str) -> None:
    cfg = settings(env)
    api = GitLab(cfg['base'], token)
    p = project_path(cfg['tasks'])
    if flag(env['SONDE_INPUT']):
        rows = api.request(p + '/issues?' + urlencode({'state': 'opened', 'labels': 'status::todo', 'per_page': 100}))
        require(isinstance(rows, list) and len(rows) < 100, 'sonde-list-invalid-or-truncated')
        eligible = []
        for row in rows:
            try:
                select_issue(row, cfg, row['iid'])
            except (ValueError, KeyError, TypeError):
                continue
            eligible.append(row['iid'])
        report.update(status='PASS', mode='sonde', candidate_issues=eligible)
        return
    require(bool(re.fullmatch(r'[1-9][0-9]{0,9}', env.get('ISSUE_INPUT', ''))), 'explicit-issue-number-required')
    iid = int(env['ISSUE_INPUT'])
    row = api.request(p + '/issues/' + str(iid))
    name, project, target = select_issue(row, cfg, iid)
    snapshot = issue_snapshot(api, cfg['tasks'], iid, cfg['authors'])
    require(snapshot['title'] == row.get('title') and snapshot['description'] == (row.get('description') or '')
            and snapshot['updated_at'] == row.get('updated_at'), 'issue-changed-during-selection')
    paths = allowed_paths(env, name)
    commit = branch_commit(api, project, target)
    report.update(issue=iid, issue_project=cfg['tasks'], project=project, target=target, base_commit=commit)
    if prior_publication(api, project, iid):
        raise ValueError('prior-v2-publication-review-required')
    source = temp / 'target.git'
    clone_pinned(source, temp, cfg, project, target, token, commit)
    check_inventory(inventory(source, commit), paths)
    if flag(env['DRY_RUN_INPUT']):
        report.update(status='PASS', mode='dry_run', provider_called=False, published=False)
        return
    # From here on, only a validated resource set and an explicit live dispatch.
    require(bool(key) and key != token, 'separate-opencode-key-required')
    lock, scanner, refs, provider = admitted_resources(RESOURCES)
    model = env.get('MODEL_DEV') or 'opencode/big-pickle'
    upstream_model(provider, model)
    host = urlsplit(provider['base_url']).hostname
    allowlist = (ROOT / 'config/v2-direct/allowlist.txt').read_text().splitlines()
    require(host in allowlist, 'provider-host-not-in-operator-allowlist')
    require(command(['docker', 'info', '--format', '{{.OSType}}/{{.Architecture}}/{{.CgroupVersion}}'], timeout=30, capture=True)
            in ('linux/x86_64/2', 'linux/amd64/2'), 'linux-amd64-cgroup-v2-required')
    from scripts.ecc_v2_port.real_guidance import guidance
    from scripts.v2_ecc_evidence import import_proof
    # Validate both ECC resources before any live request or Git mutation.
    guidance(RESOURCES / 'ecc-source.zip', 'tdd')
    evidence = RESOURCES / 'ecc-joint-evidence.zip'
    proof_dir = temp / 'ecc-proof'
    proof_dir.mkdir(mode=0o700)
    evidence_sha = env.get('V2_ECC_EVIDENCE_SHA256', '')
    require(bool(re.fullmatch(r'[a-f0-9]{64}', evidence_sha)) and sha(evidence) == evidence_sha, 'ecc-evidence-operator-pin-required')
    import_proof(evidence, evidence_sha, lock, proof_dir)
    restore_images(lock, refs, provider)
    keyfile, gitkey, providerfile = (temp / n for n in ('provider.key', 'gitlab.key', 'provider.json'))
    private_write(keyfile, key)
    private_write(gitkey, token)
    private_write(providerfile, json.dumps(provider))
    limits = tuple(int(env.get(n, d)) for n, d in (('V2_MAX_CALLS', '12'), ('V2_SECONDS', '180'), ('V2_TEST_TIMEOUT', '120')))
    require(2 <= limits[0] <= 24 and 1 <= limits[1] <= 240 and 1 <= limits[2] <= 300, 'invalid-v2-limits')
    compose = ['docker', 'compose', '-f', str(ROOT / 'docker-compose.v2-direct.yml')]
    out = temp / 'out'
    report.update(mode='live', model=model, published=False, status='FAIL')
    try:
        command(compose + ['up', '-d', '--no-build'], timeout=90)
        # Recheck the selected issue (including labels), before the real adapter's
        # own snapshot and before any model call.
        fresh = api.request(p + '/issues/' + str(iid))
        require(select_issue(fresh, cfg, iid) == (name, project, target) and fresh.get('updated_at') == snapshot['updated_at']
                and fresh.get('description') == row.get('description') and fresh.get('title') == row.get('title'), 'issue-changed-before-run')
        require(not prior_publication(api, project, iid), 'prior-v2-publication-review-required')
        args = [sys.executable, '-m', 'scripts.v2_operator', 'ecc-issue-run',
                '--source', str(source), '--commit', commit, '--out', str(out),
                '--scanner', str(scanner), '--scanner-sha256', SCANNER_SHA,
                '--lock', str(RESOURCES / 'agent-image.lock.json'), '--seccomp', str(RESOURCES / 'seccomp.json'),
                '--key-file', str(keyfile), '--gitlab-key-file', str(gitkey), '--model', model,
                '--provider-config', str(providerfile), '--egress-network', 'opencode-v2-direct-internal',
                '--gitlab-url', cfg['base'], '--project', project, '--target', target,
                '--issue-project', cfg['tasks'], '--issue', str(iid),
                '--ecc-source', str(RESOURCES / 'ecc-source.zip'), '--ecc-joint-evidence', str(evidence),
                '--ecc-evidence-sha256', evidence_sha, '--monitor-dir', str(temp / 'monitor'),
                '--max-calls', str(limits[0]), '--seconds', str(limits[1]), '--timeout', str(limits[2]),
                '--authorize-real-provider']
        for path in paths:
            args += ['--allow', path]
        for author in cfg['authors']:
            args += ['--allowed-author', author]
        if flag(env['PUBLISH_INPUT']):
            args.append('--authorize-draft-publication')
        proc = subprocess.run(args, env=clean_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=900, check=False)
        # Never upload raw CLI output, prompt, target source or run directory.
        try:
            result = json.loads(proc.stdout)
        except (ValueError, UnicodeError):
            raise ValueError('real-v2-no-json-result') from None
        require(isinstance(result, dict), 'real-v2-invalid-result')
        report['pipeline_exit'] = proc.returncode
        report['published'] = result.get('published') is True
        report['native_ecc_hooks_requested'] = result.get('native_ecc_hooks_requested') is True
        if type(result.get('test_exit')) is int:
            report['test_exit'] = result['test_exit']
        for field in ('commit_before', 'commit_after'):
            if re.fullmatch(r'[a-f0-9]{40}', str(result.get(field, ''))):
                report[field] = result[field]
        publication = result.get('publication') or {}
        if report['published'] and valid_web_url(publication.get('mr_url'), cfg['base']):
            report['mr_url'] = publication['mr_url']
        if isinstance(result.get('error_type'), str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', result['error_type']):
            report['pipeline_error_type'] = result['error_type']
        require(proc.returncode == 0 and result.get('status') == 'PASS', 'real-v2-run-failed')
        require(not flag(env['PUBLISH_INPUT']) or report['published'], 'draft-publication-not-verified')
        report['status'] = 'PASS'
    finally:
        # A GitHub-hosted runner is ephemeral. Do not delete target GitLab refs.
        subprocess.run(compose + ['down'], env=clean_env(), stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90, check=False)


def main() -> int:
    token = os.environ.pop('GITLAB_TOKEN', '')
    key = os.environ.pop('OPENCODE_API_KEY', '')
    env = dict(os.environ)
    report: dict = {'status': 'FAIL', 'production_ready': False, 'published': False}
    destination = Path(env['RUNNER_TEMP']) / 'pipeline-v2-summary.json'
    os.umask(0o077)
    try:
        require(bool(token), 'gitlab-token-required')
        require(env.get('OPENCODE_RUNTIME') == 'v2', 'v2-runtime-required')
        with tempfile.TemporaryDirectory(prefix='pipeline-v2-', dir=destination.parent) as folder:
            run(env, Path(folder).resolve(), report, token, key)
    except Exception as exc:
        report['status'] = 'BLOCKED' if report.get('mode') != 'live' else 'FAIL'
        reason = str(exc)
        # Only our bounded reason identifiers; no raw errors, URLs or values.
        report['reason'] = reason if isinstance(exc, ValueError) and re.fullmatch(r'[a-z][a-z0-9-]{2,100}', reason) else type(exc).__name__
    if any(s and s in str(report) for s in (token, key)):
        report = {'status': 'FAIL', 'reason': 'redacted', 'production_ready': False}
    text = json.dumps(report, sort_keys=True, ensure_ascii=True)
    destination.write_text(text + '\n')
    print(text)
    return int(report['status'] != 'PASS')


if __name__ == '__main__':
    raise SystemExit(main())
