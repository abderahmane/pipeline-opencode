"""Real local Git boundary, simulated native phases and isolated test runner."""
from __future__ import annotations

import io
import subprocess
import sys
import tarfile
from types import SimpleNamespace

import pytest

from opencode_pipeline import v2_real_git as real
from opencode_pipeline.v2_direct_sessions import independent_read
from opencode_pipeline.v2_ledger import digest
from opencode_pipeline.v2_output_guard import validate_archive
from scripts import v2_r13_issue_controller as controller
from scripts.v2_r10_behavior import config_for


def replace(raw):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w') as tar:
        for row in validate_archive(raw):
            item = tarfile.TarInfo(row.name)
            item.mode = row.mode
            if row.data is None:
                item.type = tarfile.DIRTYPE
                tar.addfile(item)
            else:
                data = b'value = 2\n' if row.name == 'app.py' else row.data
                item.size = len(data)
                tar.addfile(item, io.BytesIO(data))
    return stream.getvalue()


@pytest.fixture
def context(tmp_path, monkeypatch):
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    source = tmp_path / 'source'
    source.mkdir()
    real.git(source, 'init')
    (source / 'app.py').write_text('value = 1\n')
    (source / 'tests').mkdir()
    (source / 'tests/test_app.py').write_text('import unittest\nfrom app import value\nclass T(unittest.TestCase):\n def test_value(self): self.assertEqual(value, 2)\n')
    real.git(source, 'add', '--', 'app.py', 'tests/test_app.py')
    real.git(source, 'commit', '-m', 'initial')
    commit = real.git(source, 'rev-parse', 'HEAD').decode().strip()
    runtime = SimpleNamespace(scanner=tmp_path/'scanner', scanner_sha256='a'*64, seccomp=tmp_path/'seccomp')
    monkeypatch.setattr(controller, 'Docker', lambda: SimpleNamespace())
    monkeypatch.setattr(controller.qualified, 'load', lambda *a: runtime)
    monkeypatch.setattr(real, 'scan_archive', lambda *a: {'status': 'PASS'})
    monkeypatch.setattr(real, 'load_lock', lambda *a: {'images': {}})
    monkeypatch.setattr(real, 'Docker', lambda: SimpleNamespace())
    events = []
    state = {'test_exit': 0, 'fault': None}

    def tests(repo, *a, **kw):
        events.append('tests')
        assert (repo/'app.py').read_text() == 'value = 2\n'
        result = subprocess.run([sys.executable, '-B', '-m', 'unittest', 'discover', '-s', 'tests'],
                                cwd=repo, capture_output=True, text=True, timeout=20, check=False)
        assert result.returncode == 0, result.stderr
        return SimpleNamespace(exit_code=state['test_exit'], stdout=result.stdout, stderr=result.stderr)

    def phase(**kw):
        child, raw = kw['child'], kw['raw']
        events.append(child)
        if child == 'developer':
            exported = replace(raw)
            proof = {'status': 'CANDIDATE_EVIDENCE_PASS', 'baseline_sha256': controller.sha(raw),
                     'export_sha256': controller.sha(exported), 'changed': ['app.py']}
            if state['fault'] == 'development':
                proof['export_sha256'] = 'wrong'
            return exported, proof
        assert kw['editable'] == () and kw['required_reads'] == frozenset({'app.py'})
        marker = 'REVIEW: ACCEPTED ' + controller.sha(raw)
        assert kw['expected_child_text'] == marker
        assert '-value = 1' in kw['prompt'] and '+value = 2' in kw['prompt']
        proof = {'status': 'CANDIDATE_EVIDENCE_PASS', 'baseline_sha256': controller.sha(raw),
                 'export_sha256': controller.sha(raw), 'changed': [], 'read_paths': ['app.py'],
                 'child_result_sha256': digest(marker)}
        if state['fault'] == 'audit':
            proof['child_result_sha256'] = 'wrong'
        if state['fault'] == 'audit-missing-read':
            proof['read_paths'] = []
        return raw, proof

    monkeypatch.setattr(real, 'run_tests_v2', tests)
    monkeypatch.setattr(controller, 'phase', phase)
    out = tmp_path/'run'
    kwargs = dict(issue={'project': 'group/project', 'iid': 1, 'title': 'Update', 'description': 'Change value'},
                  allowed=('app.py',), qualification=SimpleNamespace(directory=tmp_path/'qualification'),
                  key='synthetic-key', send=lambda *a: pytest.fail('unexpected external call'), quota=None, authorized=True)
    return source, commit, out, kwargs, events, state


def test_candidate_commits_only_after_tests_and_review(context):
    source, commit, out, kwargs, events, _ = context
    result = controller.run(source, commit, out, **kwargs)
    assert events == ['developer', 'tests', 'auditor']
    assert result['status'] == 'PASS' and result['commit_after'] != commit
    assert not result['production_ready'] and not result['published'] and not result['gitlab_issue_qualified']
    assert real.git(out/'candidate', 'rev-parse', 'HEAD^').decode().strip() == commit
    assert real.git(source, 'rev-parse', 'HEAD').decode().strip() == commit
    assert not real.git(out/'candidate', 'remote')
    assert (source/'app.py').read_text() == 'value = 1\n'


def test_failed_tests_prevent_audit_and_commit(context):
    source, commit, out, kwargs, events, state = context
    state['test_exit'] = 1
    result = controller.run(source, commit, out, **kwargs)
    assert result['status'] == 'FAIL' and result['commit_after'] is None
    assert events == ['developer', 'tests']
    assert real.git(out/'candidate', 'rev-parse', 'HEAD').decode().strip() == commit


@pytest.mark.parametrize('fault,events_expected', [('development', ['developer']),
    ('audit', ['developer', 'tests', 'auditor']), ('audit-missing-read', ['developer', 'tests', 'auditor'])])
def test_refuses_unbound_proof(context, fault, events_expected):
    source, commit, out, kwargs, events, state = context
    state['fault'] = fault
    with pytest.raises(ValueError, match='issue-controller-'):
        controller.run(source, commit, out, **kwargs)
    assert events == events_expected
    assert real.git(out/'candidate', 'rev-parse', 'HEAD').decode().strip() == commit


@pytest.mark.parametrize('override', [{'authorized': False}, {'calls': 26},
    {'allowed': ('tests/test_app.py',)}, {'allowed': ('app.py', 'app.py')},
    {'issue': {'iid': 1}}, {'profile': 'docs'}, {'test_timeout': 0}, {'send': None}])
def test_refuses_invalid_scope_before_agent(context, override):
    source, commit, out, kwargs, events, _ = context
    with pytest.raises(ValueError, match='issue-controller-'):
        controller.run(source, commit, out, **(kwargs | override))
    assert not events and not out.exists()


def test_refuses_hosted_pilot_credentials(context, monkeypatch):
    source, commit, out, kwargs, events, _ = context
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    with pytest.raises(ValueError, match='issue-controller-authorization'):
        controller.run(source, commit, out, **kwargs)
    assert not events and not out.exists()


def test_native_config_contains_scoped_real_files():
    cfg = config_for('tdd', editable=('app.py', 'src/other.py'))
    rules = cfg['agents']['pipeline-developer']['permissions']
    assert {'action': 'edit', 'resource': '/work/app.py', 'effect': 'allow'} in rules
    assert {'action': 'edit', 'resource': '/work/src/other.py', 'effect': 'allow'} in rules
    assert {'action': 'edit', 'resource': '/work/canary.txt', 'effect': 'allow'} not in rules
    assert {'action': 'shell', 'resource': '*', 'effect': 'deny'} in rules


@pytest.mark.parametrize('options', [{}, {'native_phase': 'tdd', 'parent_only': True},
    {'native_phase': 'code-review', 'external_role': 'auditor'}, {'native_phase': 'wrong'}])
def test_reader_refuses_export_callback_outside_delegation(options):
    with pytest.raises(ValueError, match='issue-reader-delegation-scope'):
        independent_read(None, '', '', b'', {}, None, '', (), delegation_check=lambda *a: {}, **options)


@pytest.mark.parametrize('failure', [False, True])
def test_independent_reader_checks_export_after_stopping(tmp_path, monkeypatch, failure):
    import json

    from opencode_pipeline import v2_direct_sessions as reader
    from opencode_pipeline import v2_session_audit

    events = []
    sessions = [{'id': 'root'}, {'id': 'child'}]
    messages = {'root': [{'id': 'r1'}], 'child': [{'id': 'c1'}]}
    active = {'data': {}}

    class Docker:
        def result(self, *args, **kwargs):
            return 0, b''

        def command(self, *args, **kwargs):
            if '/usr/local/bin/opencode' in args:
                pytest.fail('unexpected command')
            if args[0] == 'exec' and '/api/' in args[-1]:
                route = args[-1].split('?')[0]
                if route == '/api/session':
                    row = {'data': sessions, 'cursor': {'next': None}}
                elif route == '/api/session/active':
                    row = active
                elif route.endswith('/message'):
                    row = {'data': messages[route.split('/')[-2]], 'cursor': {'next': None}}
                else:
                    row = {'data': next(s for s in sessions if s['id'] == route.split('/')[-1])}
                return json.dumps(row).encode()
            return b''

        def stopped(self, name):
            events.append('stopped')
            return 0

        def remove(self, name):
            events.append('removed')

    class ReaderVolume:
        name = 'reader-volume'

        def __init__(self, docker, journal, *args):
            self.journal = journal
            journal.transition('LOADED')

        def create(self, *args):
            assert args[3] == 'none'

        def remove_verified(self):
            events.append('volume-verified')
            assert self.journal.row['state'] == 'VERIFIED'
            self.journal.transition('REMOVED')

    monkeypatch.setattr(reader, 'WorkVolume', ReaderVolume)
    monkeypatch.setattr(reader, 'scan_archive', lambda *a: {'status': 'PASS'})
    monkeypatch.setattr(v2_session_audit, 'reconcile', lambda *a, **k: {'consistent': True})
    volume = SimpleNamespace(docker=Docker(), journal=SimpleNamespace(root=tmp_path), helper='helper', seccomp='seccomp')

    def check(actual_sessions, actual_messages, actual_active):
        assert events == ['stopped', 'removed']
        assert (actual_sessions, actual_messages, actual_active) == (sessions, messages, active)
        events.append('checked')
        return {'status': 'BLOCKED' if failure else 'CANDIDATE_EVIDENCE_PASS'}

    args = (volume, 'image', '{}', b'snapshot', {'ledger': []}, tmp_path/'scanner', 'sha', ())
    if failure:
        with pytest.raises(ValueError, match='issue-reader-export-unverified'):
            reader.independent_read(*args, native_phase='tdd', delegation_check=check)
        assert events == ['stopped', 'removed', 'checked']
    else:
        result = reader.independent_read(*args, native_phase='tdd', delegation_check=check)
        assert events == ['stopped', 'removed', 'checked', 'volume-verified']
        assert result['issue_export']['status'] == 'CANDIDATE_EVIDENCE_PASS'
        assert not {'messages', 'active'} & result.keys()
