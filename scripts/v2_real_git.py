"""R10.2-B local candidate lifecycle and opt-in real edit-only pilot."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from opencode_pipeline.v2_real_git import prepare, qualify


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='action', required=True)
    for action in ('prepare', 'qualify', 'run', 'issue-run'):
        s = sub.add_parser(action)
        s.add_argument('--out', type=Path, required=True)
        s.add_argument('--scanner', type=Path, required=True)
        s.add_argument('--scanner-sha256', required=True)
        if action in ('prepare', 'run', 'issue-run'):
            s.add_argument('--source', type=Path, required=True)
            s.add_argument('--commit', required=True)
        if action in ('run', 'issue-run'):
            if action == 'run':
                s.add_argument('--task-file', type=Path, required=True)
            s.add_argument('--key-file', type=Path, required=True)
            s.add_argument('--model', required=True)
            s.add_argument('--egress-network', required=True)
            s.add_argument('--authorize-real-provider', action='store_true')
            s.add_argument('--ecc-command', help='Optional verified ECC recipe; advisory only, not native plugin')
            s.add_argument('--ecc-source', type=Path, help='Original ecc-source.zip, required with --ecc-command')
            s.add_argument('--max-calls', type=int, default=12)
            s.add_argument('--seconds', type=int, default=180)
        if action == 'issue-run':
            s.add_argument('--gitlab-url', required=True)
            s.add_argument('--project', required=True)
            s.add_argument('--target', required=True)
            s.add_argument('--issue-project', required=True)
            s.add_argument('--issue', type=int, required=True)
            s.add_argument('--allowed-author', action='append', required=True)
            s.add_argument('--gitlab-key-file', type=Path, required=True)
            s.add_argument('--authorize-draft-publication', action='store_true')
        if action == 'qualify':
            s.add_argument('--candidate', type=Path, required=True)
            s.add_argument('--fix-candidate', type=Path, help='Second independently produced archive; used only on test exit 1')
        if action in ('qualify', 'run', 'issue-run'):
            s.add_argument('--allow', action='append', required=True)
            s.add_argument('--lock', type=Path, required=True)
            s.add_argument('--seccomp', type=Path, required=True)
            s.add_argument('--timeout', type=int, default=120)
    a = p.parse_args()
    ecc = None
    if a.action in ('run', 'issue-run'):
        if bool(a.ecc_command) != bool(a.ecc_source):
            p.error('--ecc-command and --ecc-source must be supplied together')
        if a.ecc_command:
            if not a.authorize_real_provider:
                p.error('real provider authorization required')
            from scripts.ecc_v2_port.real_guidance import guidance
            ecc = guidance(a.ecc_source, a.ecc_command)
    if a.action == 'prepare':
        result = prepare(a.source.absolute(), a.commit, a.out.absolute(), a.scanner.absolute(), a.scanner_sha256)
    elif a.action == 'run':
        from opencode_pipeline.v2_real_flow import run
        task = a.task_file.read_text()
        if ecc is not None:
            task = json.dumps({'task': task, 'ecc_guidance': ecc}, ensure_ascii=False)
        result = run(a.source.absolute(), a.commit, a.out.absolute(), task, tuple(a.allow),
                     a.lock.absolute(), a.seccomp.absolute(), a.scanner.absolute(), a.scanner_sha256,
                     key_file=a.key_file.absolute(), model=a.model, egress=a.egress_network,
                     authorized=a.authorize_real_provider, max_calls=a.max_calls, seconds=a.seconds, test_timeout=a.timeout)
    elif a.action == 'issue-run':
        from opencode_pipeline.v2_real_publish import issue_run
        result = issue_run(a.source.absolute(), a.commit, a.out.absolute(), tuple(a.allow),
                           a.lock.absolute(), a.seccomp.absolute(), a.scanner.absolute(), a.scanner_sha256,
                           base=a.gitlab_url, project=a.project, target=a.target, issue_project=a.issue_project,
                           iid=a.issue, authors=tuple(a.allowed_author), gitlab_key=a.gitlab_key_file.absolute(),
                           publish=a.authorize_draft_publication, authorized=a.authorize_real_provider,
                           key_file=a.key_file.absolute(), model=a.model, egress=a.egress_network,
                           max_calls=a.max_calls, seconds=a.seconds, test_timeout=a.timeout, ecc_guidance=ecc)
    else:
        result = qualify(a.out.absolute(), a.candidate.absolute(), tuple(a.allow), a.lock.absolute(),
                         a.seccomp.absolute(), a.scanner.absolute(), a.scanner_sha256, timeout=a.timeout,
                         fix=(lambda _snapshot, _diagnostics: a.fix_candidate.absolute()) if a.fix_candidate else None)
    print(json.dumps(result, sort_keys=True))
    return int(result.get('status', 'PASS') != 'PASS')


if __name__ == '__main__':
    raise SystemExit(main())
