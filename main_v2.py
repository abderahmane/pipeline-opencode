#!/usr/bin/env python3
"""Independent local V2 synthetic pilot. Does not import or run V1 main."""
from __future__ import annotations

import argparse
import json
import os
import secrets
from pathlib import Path
from typing import Any


def pilot(out: Path, lock_path: Path, seccomp: Path, scanner: Path, scanner_sha: str, *, authorize_synthetic: bool) -> dict[str, Any]:
    if not authorize_synthetic:
        raise ValueError('synthetic-authorization-required')
    os.environ['OPENCODE_RUNTIME'] = 'v2'
    from opencode_pipeline.v2_docker import Docker, bounded, host_env
    from opencode_pipeline.v2_image_lock import load_lock
    from opencode_pipeline.v2_run_state import RunJournal
    from opencode_pipeline.v2_runner import CONTEXT, FIRST_PROMPT, FIX_PROMPT, MODEL, PilotContext, run_task_v2
    from opencode_pipeline.v2_test_sandbox import run_tests_v2

    host_env()
    lock = load_lock(lock_path, seccomp, scanner, scanner_sha)
    docker = Docker()
    out.mkdir(mode=0o700, parents=False, exist_ok=False)
    worktree = out / 'synthetic-repo'
    worktree.mkdir(mode=0o700)
    (worktree / 'canary.txt').write_text('red')
    (worktree / 'canary.txt').chmod(0o644)
    # Git is host-side only, a newly initialized disposable repository. Disable
    # global/system config, templates, hooks and signing. No remote is added.
    git_home = out / 'git-home'
    git_home.mkdir(mode=0o700)
    def git(*args: str) -> bytes:
        env_args = ['env', 'GIT_CONFIG_NOSYSTEM=1', 'GIT_CONFIG_GLOBAL=/dev/null', 'GIT_CONFIG_SYSTEM=/dev/null',
                    'GIT_TEMPLATE_DIR=' + str(git_home)]
        code, raw = bounded([*env_args, 'git', '-C', str(worktree), '-c', 'core.hooksPath=/dev/null',
                             '-c', 'commit.gpgsign=false', '-c', 'user.name=R10 synthetic',
                             '-c', 'user.email=r10@example.invalid', *args])
        if code:
            raise ValueError('synthetic-git-failed')
        return raw

    git('init', '--initial-branch=pilot')
    git('add', '--', 'canary.txt')
    git('commit', '-m', 'synthetic baseline')
    before = git('rev-parse', 'HEAD').decode().strip()

    def tests() -> int:
        rid = secrets.token_hex(12)
        with RunJournal(out / rid, rid) as journal:
            return run_tests_v2(worktree, 'r10-synthetic', 60, docker=docker, images=lock['images'],
                                seccomp=seccomp, scanner=scanner, scanner_sha=scanner_sha, journal=journal).exit_code

    red = tests()
    report: dict[str, Any] = {'schema': 'r10-e2e/1', 'status': 'FAIL', 'scope': 'SYNTHETIC', 'qualified': False,
                              'production_ready': False, 'promotion': False, 'red': red, 'agent_exit': None,
                              'green': None, 'commit_before': before, 'commit_after': None, 'autocorrection_attempts': 0}
    if red == 1:
        context = CONTEXT.set(PilotContext(worktree, out, lock_path, seccomp, scanner, scanner_sha, True))
        try:
            report['agent_exit'], _ = run_task_v2(worktree, FIRST_PROMPT, MODEL, 180, out / 'agent.log')
            if report['agent_exit'] == 0:
                report['intermediate_test'] = tests()
                if report['intermediate_test'] == 1:
                    report['autocorrection_attempts'] = 1
                    report['fix_exit'], _ = run_task_v2(worktree, FIX_PROMPT, MODEL, 180, out / 'fix.log')
        finally:
            CONTEXT.reset(context)
        if report['agent_exit'] == 0 and report.get('fix_exit') == 0:
            report['green'] = tests()
            if report['green'] == 0 and (worktree / 'canary.txt').read_bytes() == b'green' and git('remote') == b'':
                git('add', '--', 'canary.txt')
                git('commit', '-m', 'synthetic V2 edit')
                report['commit_after'] = git('rev-parse', 'HEAD').decode().strip()
                report['status'] = 'PASS' if report['commit_after'] != before else 'FAIL'
    (out / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    return report


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--lock', type=Path, required=True)
    p.add_argument('--seccomp', type=Path, required=True)
    p.add_argument('--scanner', type=Path, required=True)
    p.add_argument('--scanner-sha256', required=True)
    p.add_argument('--authorize-synthetic', action='store_true')
    a = p.parse_args()
    report = pilot(a.out.resolve(), a.lock.resolve(), a.seccomp.resolve(), a.scanner.resolve(), a.scanner_sha256,
                   authorize_synthetic=a.authorize_synthetic)
    print(json.dumps(report))
    return int(report['status'] != 'PASS')


if __name__ == '__main__':
    raise SystemExit(main())
