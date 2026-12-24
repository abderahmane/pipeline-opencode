"""R10.2-B: trusted local Git admission and isolated candidate qualification.

No provider calls, pushes, hooks, or edits to the source checkout. This is the
host-side Git/test boundary for an eventual separately qualified real runner.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from opencode_pipeline.operational_limits import setting

from .git_ops import CmdResult
from .v2_apply import apply_verified
from .v2_confinement import classify_name
from .v2_docker import Docker, bounded
from .v2_image_lock import load_lock, load_runtime_manifest
from .v2_new_files import (
    EMPTY_SHA,
    PLACEHOLDER,
    PLACEHOLDER_SHA,
    is_test_addition,
    validate_new_paths,
)
from .v2_output_guard import MAX_ARCHIVE, inspect_export, validate_archive
from .v2_progress import ProgressCallback, emit
from .v2_recovery import durable
from .v2_run_state import RunJournal
from .v2_staging import scan_archive
from .v2_test_profiles import PROFILES, plan, protected_edit, validate_profile_scope
from .v2_test_sandbox import run_tests_v2, valid_test_timeout
from .v2_worktree_guard import pack_tree

MAX_DIAGNOSTICS_BYTES = setting('v2_real_git.max_diagnostics_bytes', 6 * 1024)
DIAGNOSTICS_MARKER = '[earlier test diagnostics omitted; full logs retained by host]\n'


def bounded_diagnostics(text: str) -> str:
    raw = text.encode('utf-8')
    if len(raw) <= MAX_DIAGNOSTICS_BYTES:
        return text
    # Retain a valid UTF-8 tail, including the explicit omission marker.
    return DIAGNOSTICS_MARKER + raw[-(MAX_DIAGNOSTICS_BYTES - len(DIAGNOSTICS_MARKER.encode())):].decode('utf-8', 'ignore')


def write_qualification(path: Path, report: dict[str, Any]) -> None:
    # Publish the complete fsynced report atomically, never replace evidence.
    fd, name = tempfile.mkstemp(prefix='.qualification-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(json.dumps(report, sort_keys=True).encode())
            stream.flush()
            os.fsync(stream.fileno())
        os.link(name, path, follow_symlinks=False)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        os.unlink(name)


OID = re.compile(r'[0-9a-f]{40}')


def git_status(repo: Path, *args: str, limit: int = 1024 * 1024) -> tuple[int, bytes]:
    return bounded(['env', 'GIT_CONFIG_NOSYSTEM=1', 'GIT_CONFIG_GLOBAL=/dev/null',
                         'GIT_CONFIG_SYSTEM=/dev/null', 'GIT_TEMPLATE_DIR=', 'GIT_LITERAL_PATHSPECS=1',
                         'git', '-C', str(repo), '-c', 'core.hooksPath=/dev/null',
                         '-c', 'commit.gpgsign=false', '-c', 'core.fsmonitor=false', '-c', 'core.autocrlf=false',
                         '-c', 'user.name=OpenCode V2 pilot',
                         '-c', 'user.email=pilot@example.invalid', *args], limit=limit)


def git(repo: Path, *args: str, limit: int = 1024 * 1024) -> bytes:
    code, raw = git_status(repo, *args, limit=limit)
    if code:
        raise ValueError('real-git-command-failed')
    return raw


def inventory(repo: Path, commit: str) -> dict[str, int]:
    if not OID.fullmatch(commit):
        raise ValueError('real-git-commit')
    result: dict[str, int] = {}
    for row in git(repo, 'ls-tree', '-rz', commit, limit=MAX_ARCHIVE).split(b'\0'):
        if not row:
            continue
        meta, raw = row.split(b'\t', 1)
        mode, kind, oid = meta.split()
        name = raw.decode('utf-8', 'strict')
        if (kind != b'blob' or mode not in (b'100644', b'100755') or classify_name(name) != 'keep'
                or name in result or not OID.fullmatch(oid.decode())):
            raise ValueError('real-git-unsupported-entry')
        result[name] = int(mode[-3:], 8)
    if not result:
        raise ValueError('real-git-empty')
    return result


def prepare(source: Path, commit: str, out: Path, scanner: Path, scanner_sha: str) -> dict[str, Any]:
    if (not source.is_dir() or source.resolve() != source or out.resolve() != out
            or out == source or source in out.parents or out.exists()):
        raise ValueError('real-git-path')
    expected = inventory(source, commit)
    out.mkdir(mode=0o700)
    repo = out / 'candidate'
    repo.mkdir(mode=0o700)
    git(repo, 'init')
    # Local, explicit object fetch, no remote configured and no checkout of an
    # unreviewed branch. Source must be a trusted, local Git repository.
    git(repo, '-c', 'protocol.file.allow=always', 'fetch', '--no-tags', '--no-recurse-submodules', str(source), commit)
    if git(repo, 'rev-parse', 'FETCH_HEAD').decode().strip() != commit:
        raise ValueError('real-git-fetch-mismatch')
    # Actions deliberately runs with umask 077 to protect credentials. Git
    # otherwise checks out ordinary tracked files as 0600/0700, which the
    # archive validator rejects. Only this checkout uses the Git file modes;
    # its enclosing private directories remain 0700 and the umask is restored.
    previous_umask = os.umask(0o022)
    try:
        git(repo, 'checkout', '--detach', commit)
    finally:
        os.umask(previous_umask)
    raw, base = pack_tree(repo, exclude_generated=True)
    if base['modes'] != expected or set(base['manifest']) != set(expected):
        raise ValueError('real-git-staging-inventory')
    if git(repo, 'status', '--porcelain', '-z') or git(repo, 'remote'):
        raise ValueError('real-git-not-clean')
    if scan_archive(raw, scanner, scanner_sha)['status'] != 'PASS':
        raise ValueError('real-git-input-scan')
    report = {'schema': 'r102-real-git/1', 'commit': commit, 'baseline': base,
              'archive_sha256': hashlib.sha256(raw).hexdigest(), 'production_ready': False}
    (out / 'admission.json').write_text(json.dumps(report, sort_keys=True))
    durable(out / 'baseline.tar', raw)
    return report


def qualify(out: Path, candidate: Path, allowed: tuple[str, ...], lock_path: Path, seccomp: Path,
            scanner: Path, scanner_sha: str, *, timeout: int = 120,
            fix: Callable[[Path, str], Path] | None = None,
            progress: ProgressCallback | None = None,
            test_profile: str = 'python-unittest', new_files: tuple[str, ...] = (),
            max_corrections: int = 1, runtime_unqualified: bool = False, native_dynamic: bool = False,
            after_tests: Callable | None = None, review_corrections: int = 0, frozen_tests: dict[str,str] | None = None, tests_only: bool = False,
            scope_review_required: bool = False, scope_contract: dict | None = None,
            commit_message_required: bool = False, commit_title: str = "",
            git_identity: tuple[str, str] | None = None) -> dict[str, Any]:
    """One initial export and bounded corrections, no commit on failed tests.

    A trusted host producer may supply another full archive on a genuine test
    failure. It receives a private snapshot path and scanned test diagnostics,
    not the mutable Git checkout. Infrastructure errors never invoke it.
    """
    from .v2_commit_policy import disabled_subject, identity, strict_subject

    if git_identity is not None:
        git_identity = identity(*git_identity)
    if type(commit_message_required) is not bool:
        raise ValueError('invalid-commit-message-policy')
    if commit_message_required and after_tests is None:
        raise ValueError('ecc-commit-message-review-required')
    if native_dynamic and not runtime_unqualified:
        raise ValueError('native-dynamic-runtime-only')
    if (out.resolve() != out or not valid_test_timeout(timeout) or not allowed
            or len(set(allowed)) != len(allowed) or type(max_corrections) is not int or max_corrections < 0):
        raise ValueError('real-git-qualification-parameters')
    repo = out / 'candidate'
    row = json.loads((out / 'admission.json').read_text())
    base = row['baseline']
    raw_base, current = pack_tree(repo, exclude_generated=True)
    if (row['schema'] != 'r102-real-git/1' or current != base or
            hashlib.sha256(raw_base).hexdigest() != row['archive_sha256'] or
            git(repo, 'rev-parse', 'HEAD').decode().strip() != row['commit'] or
            git(repo, 'status', '--porcelain', '-z') or git(repo, 'remote')):
        raise ValueError('real-git-baseline-changed')
    if test_profile not in PROFILES:
        raise ValueError('unsupported-test-profile')
    existing = set(base['manifest'])
    validate_new_paths(new_files, existing)
    validate_profile_scope(test_profile, allowed)
    new = set(new_files)
    if not native_dynamic and (test_profile != 'python-unittest' or new):
        plan(test_profile, existing | new)
    if not new <= set(allowed) or not set(allowed) <= existing | new or any(protected_edit(p) for p in allowed if p not in new):
        raise ValueError('real-git-change-scope')
    expected_modes = base['modes'] | {p: 0o644 for p in new}
    # Test additions cannot suppress the original tests: run the original
    # inventory independently, if one existed, then the combined suite.
    new_tests = tuple(p for p in new_files if is_test_addition(p)) if not native_dynamic else ()
    prior_suite = False
    if new_tests:
        try:
            plan(test_profile, existing)
            prior_suite = True
        except ValueError:
            pass  # first test addition; report the missing prior suite explicitly
    report: dict[str, Any] = {'status': 'FAIL', 'test_exit': None, 'changed': [],
              'commit_before': row['commit'], 'commit_after': None, 'production_ready': False,
              'published': False, 'autocorrection_attempts': 0, 'attempts': [],
              'new_files': list(new_files), 'prior_suite_required': prior_suite}
    if scope_review_required:
        report['scope_review_required']=True
    previous = base
    test_fixes = review_fixes = 0
    try:
        for attempt in range(1 + (max_corrections if fix is not None else 0) + review_corrections):
            if candidate.is_symlink() or not candidate.is_file() or candidate.stat().st_size > MAX_ARCHIVE:
                raise ValueError('real-git-candidate')
            raw = candidate.read_bytes()
            # Every attempt must respect the ORIGINAL admission, including
            # protected files and modes. A retry cannot widen its scope.
            guard = inspect_export(raw, base['manifest'], baseline_modes=base['modes'])
            changed = cast(list[str], guard.get('changed', []))
            manifest = cast(dict[str, str], guard.get('manifest', {}))
            if frozen_tests and any(manifest.get(p)!=digest for p,digest in frozen_tests.items()):
                raise ValueError('tdd-test-changed-after-red')
            if native_dynamic:
                from .v2_new_files import native_candidate_changes
                actual_new = native_candidate_changes(guard, base['manifest'], base['modes'], profile=test_profile)
                if tests_only and (set(changed) != set(actual_new) or not all(is_test_addition(p) for p in actual_new)):
                    raise ValueError('characterization-not-test-only')
                plan(test_profile, set(manifest))
                new_tests = tuple(p for p in actual_new if is_test_addition(p))
                prior_suite = False
                if new_tests:
                    try:
                        plan(test_profile, existing)
                        prior_suite = True
                    except ValueError:
                        pass
                report.update(new_files=list(actual_new), prior_suite_required=prior_suite)
            else:
                if (guard.get('ok') is not True or guard.get('removed') or not guard.get('changed')
                        or not set(changed) <= set(allowed) or guard.get('modes') != expected_modes
                        or any(manifest.get(p) in (None, PLACEHOLDER_SHA, EMPTY_SHA) for p in new)):
                    raise ValueError('real-git-change-scope')
                if new and any(e.name in new and (e.data is None or not e.data.strip() or PLACEHOLDER.strip() in e.data)
                               for e in validate_archive(raw)):
                    raise ValueError('real-git-unfilled-new-file')
            if attempt and guard['manifest'] == previous['manifest']:
                raise ValueError('real-git-unchanged-correction')
            if scan_archive(raw, scanner, scanner_sha)['status'] != 'PASS':
                raise ValueError('real-git-output-scan')
            if attempt == 0:
                lock = (load_runtime_manifest(lock_path, seccomp, scanner, scanner_sha)
                        if runtime_unqualified else load_lock(lock_path, seccomp, scanner, scanner_sha))
                docker = Docker()
                for image in lock['images'].values():
                    docker.image(image['image_id'])
            # Recheck HEAD and tree immediately before applying. No Git index
            # staging until the final green test result.
            if git(repo, 'rev-parse', 'HEAD').decode().strip() != row['commit'] or git(repo, 'remote'):
                raise ValueError('real-git-baseline-changed')
            apply_verified(repo, raw, previous)
            _, previous = pack_tree(repo, exclude_generated=True)
            emit(progress, 'TESTS' if attempt == 0 else 'RETEST')
            def test_attempt(*, original_only: bool = False, docker: Docker = docker,
                             lock: dict[str, Any] = lock, new_tests: tuple[str, ...] = new_tests,
                             attempt: int = attempt) -> CmdResult:
                rid = secrets.token_hex(12)
                with RunJournal(out / rid, rid) as journal:
                    outcome = run_tests_v2(repo, test_profile, timeout, docker=docker, images=lock['images'],
                                        seccomp=seccomp, scanner=scanner, scanner_sha=scanner_sha, journal=journal,
                                        omit_new_tests=new_tests if original_only else (),
                                        required_new_tests=new_tests if not original_only else ())
                report.setdefault('test_reports', []).append({'kind':'prior_tests' if original_only else 'tests',
                    'status':'PASS' if outcome.exit_code == 0 else 'FAIL', 'exit':outcome.exit_code,
                    'attempt':attempt+1, 'text':getattr(outcome,'stdout','')+'\n'+getattr(outcome,'stderr','')})
                return outcome
            if prior_suite:
                result = test_attempt(original_only=True)
                report.setdefault('prior_suite_exits', []).append(result.exit_code)
                if result.exit_code == 0:
                    result = test_attempt()
            else:
                result = test_attempt()
            _, final = pack_tree(repo, exclude_generated=True)
            if final != previous or final['manifest'] != guard['manifest'] or final['modes'] != guard['modes']:
                raise ValueError('real-git-candidate-changed')
            from .v2_semantic_scope import file_inventory
            report.update(test_exit=result.exit_code, changed=guard['changed'],
                          file_inventory=file_inventory(base, final),
                          tested_candidate_sha256=hashlib.sha256(raw).hexdigest())
            report['attempts'].append({'phase': 'dev' if attempt == 0 else 'fix', 'exit': result.exit_code,
                'export_sha256': hashlib.sha256(raw).hexdigest()})
            if result.exit_code == 0:
                message = None
                if after_tests is not None:
                    decision = after_tests(repo,raw,report)
                    report['review_reports'] = decision.get('reports',[])
                    if decision.get('blocked'):
                        report.update(status='BLOCKED', reason=decision['blocked'])
                        # Keep only the independently tested export, never a refused
                        # correction. It remains private and is not a publication proof.
                        if native_dynamic and frozen_tests:
                            from .v2_acceptance_resume import CANDIDATE, eligible
                            if eligible(report) and pack_tree(repo, exclude_generated=True)[1] == final:
                                durable(out / CANDIDATE, raw)
                        break
                    if decision.get('candidate') is not None:
                        if review_fixes >= review_corrections:
                            report.update(status='BLOCKED', reason='review-correction-budget-exhausted')
                            break
                        candidate = decision['candidate']
                        review_fixes += 1
                        report['review_corrections'] = review_fixes
                        continue
                    message = decision.get('commit_message')
                if scope_review_required:
                    from .v2_semantic_scope import (
                        additive_policy,
                        digest,
                        encoded,
                        verify_scope,
                    )
                    scope=report.get('semantic_scope',{})
                    task=(scope_contract or {}).get('task')
                    description=task.get('description','') if isinstance(task,dict) else task or ''
                    if (scope_contract is None or scope.get('contract_sha256')!=digest(encoded(scope_contract))
                            or scope.get('policy')!=additive_policy(description)
                            or not verify_scope(raw_base,raw,scope,report.get('review_reports',[]))):
                        report.update(status='BLOCKED',reason='semantic-scope-proof-missing')
                        break
                if commit_message_required:
                    message = strict_subject(message)
                    if message is None:
                        report.update(status='BLOCKED', reason='ecc-commit-message-invalid-or-unavailable')
                        break
                    message_source = 'ecc'
                elif message is not None:
                    message = strict_subject(message)
                    if message is None:
                        report.update(status='BLOCKED', reason='commit-message-invalid')
                        break
                    message_source = 'controller'
                else:
                    message = disabled_subject(commit_title)
                    message_source = 'deterministic-disabled'
                if message_source != 'deterministic-disabled' or commit_title:
                    from .v2_test_sandbox import scan_output
                    try:
                        scan_output(message.encode(), scanner, scanner_sha)
                    except Exception:
                        report.update(status='BLOCKED', reason='commit-message-scan-failed')
                        break
                report['commit_metadata'] = {
                    'source': message_source, 'subject_sha256': hashlib.sha256(message.encode()).hexdigest(),
                    'identity': 'operator' if git_identity else 'pilot-default',
                    'generation_required': commit_message_required,
                }
                emit(progress, 'COMMIT')
                git(repo, 'add', '--', *changed)
                staged = git(repo, 'diff', '--cached', '--name-only', '-z', limit=MAX_ARCHIVE)
                if set(staged.decode('utf-8').strip('\0').split('\0')) != set(changed):
                    raise ValueError('real-git-index-scope-mismatch')
                for path in changed:
                    blob = git(repo, 'show', ':' + path, limit=MAX_ARCHIVE)
                    if hashlib.sha256(blob).hexdigest() != manifest[path]:
                        raise ValueError('real-git-index-content-mismatch')
                author_args = ('-c', 'user.name=' + git_identity[0], '-c', 'user.email=' + git_identity[1]) if git_identity else ()
                git(repo, *author_args, 'commit', '-m', message)
                report.update(status='PASS', commit_after=git(repo, 'rev-parse', 'HEAD').decode().strip(),
                              final_tree_sha256=hashlib.sha256(pack_tree(repo, exclude_generated=True)[0]).hexdigest())
                break
            if result.exit_code != 1 or test_fixes >= max_corrections or fix is None:
                break
            from .v2_test_sandbox import scan_output
            diagnostics = (result.stdout + '\n' + result.stderr).encode('utf-8')
            scan_output(diagnostics, scanner, scanner_sha)
            snapshot = out / ('failed-candidate.tar' if attempt == 0 else f'failed-candidate-{attempt}.tar')
            durable(snapshot, raw)
            test_fixes += 1
            report['autocorrection_attempts'] = test_fixes
            candidate = fix(snapshot, bounded_diagnostics(diagnostics.decode('utf-8')))
    finally:
        write_qualification(out / 'qualification.json', report)
    return report
