"""R10.2-B local candidate lifecycle and opt-in real edit-only pilot."""
from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Any, TypedDict

from opencode_pipeline.v2_progress import Progress
from opencode_pipeline.v2_real_git import prepare, qualify
from opencode_pipeline.v2_test_profiles import PROFILES


class _RuntimeOptions(TypedDict, total=False):
    runtime_unqualified: bool


def main(argv: list[str] | None = None) -> int:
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
            s.add_argument('--provider-config', type=Path, help='Operator HTTPS provider configuration; omit for legacy OmniRoute mode')
            s.add_argument('--authorize-real-provider', action='store_true')
            s.add_argument('--runtime-unqualified', action='store_true', help='Use runtime identities without image qualification or synthetic ECC proof; keep real hooks and tests')
            s.add_argument('--ecc-command', help='Optional verified ECC recipe; advisory only, not native plugin')
            s.add_argument('--ecc-native-proof', type=Path, help='Successful same-lock ECC native hook probe; no additional tools or delegation')
            s.add_argument('--ecc-joint-evidence', type=Path, help='Compact R10.8 joint evidence ZIP; exact same lock required')
            s.add_argument('--ecc-evidence-sha256', help='Operator-verified SHA256 of the compact evidence ZIP')
            s.add_argument('--ecc-source', type=Path, help='Original ecc-source.zip, required with --ecc-command')
            s.add_argument('--monitor-dir', type=Path, help='New private host directory for redacted ECC pilot progress')
            s.add_argument('--max-calls', type=int, default=12)
            s.add_argument('--max-corrections', type=int, default=1)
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
            s.add_argument('--review-options', type=json.loads, help='Trusted operator review configuration')
            s.add_argument('--resume-work', type=json.loads, help='Host-resolved existing branch and MR')
            s.add_argument('--expected-issue-sha256')
            s.add_argument('--resume-candidate', type=Path, help='Private host acceptance checkpoint; retest and re-audit, no development')
        if action == 'qualify':
            s.add_argument('--candidate', type=Path, required=True)
            s.add_argument('--fix-candidate', type=Path, help='Second independently produced archive; used only on test exit 1')
        if action in ('qualify', 'run', 'issue-run'):
            s.add_argument('--allow', action='append', required=action!='issue-run', default=[])
            s.add_argument('--new-file', action='append', default=[], help='Explicit new file, also listed in --allow')
            s.add_argument('--lock', type=Path, required=True)
            s.add_argument('--seccomp', type=Path, required=True)
            s.add_argument('--timeout', type=int, default=120)
            s.add_argument('--test-profile', choices=sorted(PROFILES), default='python-unittest')
    local = sub.add_parser('recover-publication', help='Recover an exact tested local candidate without a provider')
    local.add_argument('--previous-out', type=Path, required=True)
    local.add_argument('--out', type=Path, required=True)
    local.add_argument('--lock', type=Path, required=True)
    local.add_argument('--seccomp', type=Path, required=True)
    local.add_argument('--scanner', type=Path, required=True)
    local.add_argument('--scanner-sha256', required=True)
    local.add_argument('--gitlab-url', required=True)
    local.add_argument('--gitlab-key-file', type=Path, required=True)
    local.add_argument('--allowed-author', action='append', required=True)
    local.add_argument('--authorize-draft-publication', action='store_true')
    local.add_argument('--runtime-unqualified', action='store_true')
    local.add_argument('--timeout', type=int, default=120)
    a = p.parse_args(argv)
    if a.action == 'recover-publication':
        from opencode_pipeline.v2_local_publication import recover
        result = recover(a.previous_out.absolute(), a.out.absolute(), a.lock.absolute(),
                         a.seccomp.absolute(), a.scanner.absolute(), a.scanner_sha256,
                         base=a.gitlab_url, gitlab_key=a.gitlab_key_file.absolute(), authors=tuple(a.allowed_author),
                         authorized=a.authorize_draft_publication, timeout=a.timeout,
                         runtime_unqualified=a.runtime_unqualified)
        print(json.dumps(result, sort_keys=True))
        return int(result.get('status') != 'PASS')
    ecc = None
    if a.action in ('run', 'issue-run'):
        if a.runtime_unqualified and (a.ecc_native_proof or a.ecc_joint_evidence or not a.ecc_command or not a.authorize_real_provider):
            p.error('unqualified runtime requires ECC guidance and provider authorization, without qualification proof')
        if bool(a.ecc_command) != bool(a.ecc_source):
            p.error('--ecc-command and --ecc-source must be supplied together')
        if bool(a.ecc_joint_evidence) != bool(a.ecc_evidence_sha256):
            p.error('--ecc-joint-evidence and --ecc-evidence-sha256 must be supplied together')
        if a.ecc_joint_evidence and (a.ecc_native_proof or not a.ecc_command or not a.authorize_real_provider):
            p.error('joint evidence requires verified ECC guidance, explicit provider authorization and no separate native proof')
        if a.ecc_native_proof is not None and not a.ecc_command:
            p.error('--ecc-native-proof requires verified ECC guidance')
        if a.ecc_command:
            if not a.authorize_real_provider:
                p.error('real provider authorization required')
            from scripts.ecc_v2_port.real_guidance import guidance
            ecc = guidance(a.ecc_source, a.ecc_command)
    progress = None
    if getattr(a, 'monitor_dir', None) is not None:
        if ecc is None or not a.authorize_real_provider:
            p.error('--monitor-dir requires verified ECC guidance and real provider authorization')
        folder = a.monitor_dir.absolute()
        protected = [a.source.resolve(), a.out.resolve(), a.key_file.resolve()]
        if a.action == 'issue-run':
            protected.append(a.gitlab_key_file.resolve())
        if any(folder == path or folder in path.parents or path in folder.parents for path in protected):
            p.error('monitor must be a separate directory outside source, output and keys')
        progress = Progress(folder, native_hooks_requested=a.ecc_native_proof is not None or a.ecc_joint_evidence is not None or a.runtime_unqualified)
    try:
        if getattr(a, 'ecc_joint_evidence', None) is not None:
            from opencode_pipeline.v2_image_lock import load_lock
            from scripts.v2_ecc_evidence import import_proof
            admitted = load_lock(a.lock.absolute(), a.seccomp.absolute(), a.scanner.absolute(), a.scanner_sha256)
            with tempfile.TemporaryDirectory(prefix='ecc-joint-proof-') as directory:
                a.ecc_native_proof = import_proof(a.ecc_joint_evidence, a.ecc_evidence_sha256, admitted, Path(directory))
                result = execute(a, ecc, progress)
        else:
            result = execute(a, ecc, progress)
    except BaseException as exc:
        if progress is not None:
            progress('INTERRUPTED' if isinstance(exc, KeyboardInterrupt) else 'FAIL')
        raise
    if progress is not None:
        progress('DRAFT_PASS' if result.get('status') == 'PASS' and result.get('published') is True
                 else 'LOCAL_PASS' if result.get('status') == 'PASS' else 'FAIL')
    print(json.dumps(result, sort_keys=True))
    return int(result.get('status', 'PASS') != 'PASS')


def execute(a: argparse.Namespace, ecc: dict[str, str] | None, progress: Progress | None) -> dict[str, Any]:
    runtime_options: _RuntimeOptions = {}
    if getattr(a, 'runtime_unqualified', False):
        runtime_options['runtime_unqualified'] = True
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
                     authorized=a.authorize_real_provider, max_calls=a.max_calls, seconds=a.seconds, test_timeout=a.timeout, progress=progress,
                     ecc_native_proof=a.ecc_native_proof, provider_config=a.provider_config.absolute() if a.provider_config else None, test_profile=a.test_profile, new_files=tuple(a.new_file), max_corrections=getattr(a, 'max_corrections', 1), **runtime_options)
    elif a.action == 'issue-run':
        from opencode_pipeline.v2_real_publish import issue_run
        result = issue_run(a.source.absolute(), a.commit, a.out.absolute(), tuple(a.allow),
                           a.lock.absolute(), a.seccomp.absolute(), a.scanner.absolute(), a.scanner_sha256,
                           base=a.gitlab_url, project=a.project, target=a.target, issue_project=a.issue_project,
                           iid=a.issue, authors=tuple(a.allowed_author), gitlab_key=a.gitlab_key_file.absolute(),
                           publish=a.authorize_draft_publication, authorized=a.authorize_real_provider,
                           key_file=a.key_file.absolute(), model=a.model, egress=a.egress_network,
                           max_calls=a.max_calls, seconds=a.seconds, test_timeout=a.timeout, ecc_guidance=ecc, progress=progress,
                           ecc_native_proof=a.ecc_native_proof, provider_config=a.provider_config.absolute() if a.provider_config else None, test_profile=a.test_profile, new_files=tuple(a.new_file), max_corrections=getattr(a, 'max_corrections', 1), **runtime_options,
                           **({'review_options': a.review_options, 'ecc_source': a.ecc_source.absolute()} if getattr(a,'review_options',None) is not None and a.ecc_source else {}),
                           **({'resume_work':a.resume_work} if getattr(a,'resume_work',None) else {}),
                           **({'expected_issue_sha256':a.expected_issue_sha256} if getattr(a,'expected_issue_sha256',None) else {}),
                           **({'resume_candidate':a.resume_candidate.absolute()} if getattr(a,'resume_candidate',None) else {}))
    else:
        result = qualify(a.out.absolute(), a.candidate.absolute(), tuple(a.allow), a.lock.absolute(),
                         a.seccomp.absolute(), a.scanner.absolute(), a.scanner_sha256, timeout=a.timeout,
                         fix=(lambda _snapshot, _diagnostics: a.fix_candidate.absolute()) if a.fix_candidate else None, test_profile=a.test_profile, new_files=tuple(a.new_file))
    return result


if __name__ == '__main__':
    raise SystemExit(main())
