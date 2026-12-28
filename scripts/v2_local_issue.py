"""Lancement local d'une issue GitLab par le moteur Actions V2 existant."""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from opencode_pipeline.gitlab_url import valid_web_url
from opencode_pipeline.v2_legacy_names import LEGACY_PREFIX
from opencode_pipeline.v2_platform_policy import require_daemon

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PREFIXES = (
    'GITLAB_', 'V2_', LEGACY_PREFIX, 'ECC_', 'ACCEPTANCE_', 'DESIGN_REVIEW_',
    'MODEL_', 'STATUS_LABEL_', 'TASK_RATE_LIMIT_', 'OPENCODE_',
)
CONFIG_KEYS = frozenset({
    'REPOS', 'ALLOWED_AUTHORS', 'GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL',
    'GIT_DEFAULT_BRANCH', 'ISSUE_PROVENANCE_CHECK', 'LOCK_STALE_MINUTES',
    'OPENROUTER_API_KEY', 'PIPELINE_CGROUP_REQUIRED', 'PIPELINE_V2_INSTALLER_MODE',
    'PIPELINE_CGROUP_VERSION',
})


class LocalIssueError(ValueError):
    """Code d'erreur public prédéfini, sans contenu de configuration."""


def validate_dispatch(issue: str, dry_run: str, publish: str) -> None:
    if not re.fullmatch(r'[1-9][0-9]{0,9}', issue):
        raise LocalIssueError('invalid-issue-number')
    if dry_run not in ('true', 'false') or publish not in ('true', 'false'):
        raise LocalIssueError('invalid-dispatch-boolean')
    if dry_run == 'true' and publish == 'true':
        raise LocalIssueError('publication-incompatible-with-dry-run')


def dispatch_env(
    base: dict[str, str], config: Path | None, issue: str, dry_run: str, publish: str,
) -> dict[str, str]:
    validate_dispatch(issue, dry_run, publish)
    env = dict(base)
    if config is not None:
        if not config.is_file():
            raise LocalIssueError('operator-env-file-missing')
        # Fichier de configuration, pas script shell ni environnement de
        # lancement arbitraire (LD_PRELOAD, PYTHONPATH, DOCKER_HOST, etc.).
        for name, value in dotenv_values(config, interpolate=False).items():
            if value is not None and (name in CONFIG_KEYS or name.startswith(CONFIG_PREFIXES)):
                env.setdefault(name, value)
    env.setdefault('V2_AUTO_PREPARE', 'true')
    env.update({
        'OPENCODE_RUNTIME': 'v2',
        'ISSUE_INPUT': issue,
        'SONDE_INPUT': 'false',
        'DRY_RUN_INPUT': dry_run,
        'PUBLISH_INPUT': publish,
        'QUALIFY_ONLY_INPUT': 'false',
        'BATCH_INPUT': 'false',
        'CHECKPOINT_INPUT': 'false',
        'RESUME_RUN_ID_INPUT': '',
        'FEEDBACK_INPUT': 'true' if publish == 'true' else 'false',
    })
    # Pas de reprise implicite d'une exécution Actions ni chemin de sortie CI.
    for name in ('GITHUB_OUTPUT', 'GITHUB_SHA', 'RUNNER_TEMP'):
        env.pop(name, None)
    return env


def docker_query(args: list[str], env: dict[str, str]) -> str:
    # Le précontrôle ne reçoit aucun jeton GitLab, fournisseur ou Telegram.
    clean = {k: env[k] for k in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR') if k in env}
    try:
        result = subprocess.run(
            ['docker', *args], env=clean, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise LocalIssueError('local-docker-unavailable') from None
    if result.returncode:
        raise LocalIssueError('local-docker-unavailable')
    return result.stdout.strip()


def check_live_host(env: dict[str, str]) -> dict[str, Any]:
    # Le scanner épinglé extrait par Actions est un exécutable Linux amd64.
    # Le Docker Desktop d'un Mac (même cgroup v2) ne qualifie pas le contrôleur.
    if sys.platform != 'linux' or platform.machine() not in ('x86_64', 'amd64'):
        raise LocalIssueError('native-linux-amd64-required')
    if any(env.get(k) for k in ('DOCKER_HOST', 'DOCKER_CONTEXT')):
        raise LocalIssueError('explicit-remote-docker-context-refused')
    if not docker_query(['context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'], env).startswith('unix://'):
        raise LocalIssueError('docker-not-local')
    try:
        cgroup = require_daemon(env, lambda fmt: docker_query(['info', '--format', fmt], env))
    except LocalIssueError:
        raise
    except ValueError as exc:
        # The policy only raises fixed public reason codes.
        raise LocalIssueError(str(exc)) from None
    docker_query(['compose', 'version'], env)
    # Indication préalable uniquement : les attestations réelles restent
    # obligatoires dans le moteur Actions; aucune admission créée ici.
    return {'docker_cgroup_version': cgroup, 'host_precheck': 'CAPABILITIES_ONLY'}


def run(issue: str, dry_run: str, publish: str, env_file: str) -> int:
    try:
        config = Path(env_file).expanduser() if env_file else None
        env = dispatch_env(dict(os.environ), config, issue, dry_run, publish)
        directory = Path(tempfile.mkdtemp(prefix='opencode-v2-issue-')).resolve()
    except (OSError, ValueError) as exc:
        # Les erreurs de configuration fichiers ne doivent pas afficher des
        # chemins ou contenus arbitraires.
        reason = str(exc) if isinstance(exc, LocalIssueError) else 'operator-config-unavailable'
        print(json.dumps({'status': 'BLOCKED', 'reason': reason,
                          'provider_called': False, 'published': False, 'production_ready': False}))
        return 1
    summary = directory / 'pipeline-v2-summary.json'
    print(f'Rapport V2 : {summary}', flush=True)
    if dry_run == 'false':
        try:
            check_live_host(env)
        except LocalIssueError as exc:
            row = {'status': 'BLOCKED', 'reason': str(exc),
                   'host_platform': sys.platform, 'host_architecture': platform.machine(),
                   'provider_called': False, 'published': False, 'production_ready': False}
            summary.write_text(json.dumps(row) + '\n', encoding='utf-8')
            print(json.dumps(row), flush=True)
            print('LIVE : sur macOS, Windows ou Linux arm64, utiliser le contrôleur Docker '
                  '(V2_BACKEND=docker). Pour un démon cgroup v1, poser PIPELINE_CGROUP_VERSION=1. '
                  'Le mode hors ligne ne remplace pas le confinement.', flush=True)
            return 1
    env['RUNNER_TEMP'] = str(directory)
    report_copy = env.pop('V2_LOCAL_REPORT_COPY', '')
    # Même point d'entrée et mêmes contrôles que le workflow pipeline-v2.
    # Aucune valeur de configuration ou secret n'est placé en argument.
    result = subprocess.run(
        [sys.executable, '-E', '-m', 'scripts.v2_actions'], cwd=ROOT, env=env,
        check=False,
    ).returncode
    if report_copy and summary.is_file():
        # Controller container: give the launcher a predictable, secret-free file.
        Path(report_copy).write_bytes(summary.read_bytes())
    if result == 0 and publish == 'true':
        # PASS du moteur seul (p.ex. déjà fusionnée) ne démontre pas une MR.
        try:
            row = json.loads(summary.read_text(encoding='utf-8'))
            mr_url = row.get('mr_url') if isinstance(row, dict) else None
            verified = (isinstance(row, dict) and row.get('status') == 'PASS'
                        and row.get('issue') == int(issue) and row.get('published') is True
                        and isinstance(mr_url, str)
                        and valid_web_url(mr_url, env.get('GITLAB_URL') or 'https://gitlab.com')
                        and re.search(r'/-/merge_requests/[1-9][0-9]*$', mr_url) is not None)
        except (OSError, ValueError, TypeError):
            verified = False
        if not verified:
            print('V2 | MR non confirmée par le rapport ; vérifier GitLab avant toute reprise.', flush=True)
            return 1
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--issue', default=os.environ.get('V2_LOCAL_ISSUE', ''))
    parser.add_argument('--dry-run', choices=('true', 'false'), default=os.environ.get('V2_LOCAL_DRY_RUN', 'true'))
    parser.add_argument('--publish', choices=('true', 'false'), default=os.environ.get('V2_LOCAL_PUBLISH', 'false'))
    parser.add_argument('--env-file', default=os.environ.get('V2_LOCAL_ENV_FILE', '.env'))
    parser.add_argument('--backend', choices=('auto', 'native', 'vm', 'docker'),
                        default=os.environ.get('V2_LOCAL_BACKEND', 'native'))
    args = parser.parse_args()
    backend = args.backend
    if backend == 'auto':
        # Dry-run reste natif ; LIVE hors Linux ne délègue que si une VM a
        # été explicitement configurée par l'opérateur.
        backend = ('vm' if args.dry_run == 'false'
                   and (sys.platform != 'linux' or platform.machine() not in ('x86_64', 'amd64'))
                   and os.environ.get('V2_VM_USER') and os.environ.get('V2_VM_REPO') else 'native')
    if backend == 'docker':
        launcher = ROOT / 'scripts/v2_docker_live.sh'
        return subprocess.run(['sh', str(launcher)], cwd=ROOT, check=False, env=dict(os.environ) | {
            'V2_LOCAL_ISSUE': args.issue, 'V2_LOCAL_DRY_RUN': args.dry_run,
            'V2_LOCAL_PUBLISH': args.publish, 'V2_LOCAL_ENV_FILE': args.env_file}).returncode
    if backend == 'vm':
        from scripts import v2_vm_issue
        return v2_vm_issue.run(args.issue, args.dry_run, args.publish, dict(os.environ))
    return run(args.issue, args.dry_run, args.publish, args.env_file)


if __name__ == '__main__':
    raise SystemExit(main())
