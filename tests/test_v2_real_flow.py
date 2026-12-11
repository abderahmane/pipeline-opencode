from __future__ import annotations

import hashlib
import json
import shutil
from types import SimpleNamespace

import pytest

from opencode_pipeline import v2_real_flow as flow
from opencode_pipeline import v2_real_git as real
from opencode_pipeline.v2_direct_sessions import direct_reconcile
from opencode_pipeline.v2_ledger import digest
from opencode_pipeline.v2_real_provider import EditBoundary
from opencode_pipeline.v2_real_runtime import ledger_proof, produce
from opencode_pipeline.v2_worktree_guard import pack_tree
from scripts.v2_r10_gateway import Response, completion
from tests.test_v2_r10_integration import direct_fixture
from tests.test_v2_real_git import candidate, setup


def test_key_is_private(tmp_path):
    p = tmp_path / 'key'
    p.write_text('test-key-value\n')
    p.chmod(0o644)
    with pytest.raises(ValueError, match='permissions'):
        flow.private_key(p)
    p.chmod(0o600)
    assert flow.private_key(p) == 'test-key-value'
    alias = tmp_path / 'alias'
    alias.symlink_to(p)
    with pytest.raises(ValueError, match='path'):
        flow.private_key(alias)


def test_review_bundle_real_git(tmp_path, monkeypatch):
    source, oid, out = setup(tmp_path, monkeypatch)
    archive = candidate(tmp_path, out)
    monkeypatch.setattr(real, 'load_lock', lambda *a: {'images': {}})
    monkeypatch.setattr(real, 'Docker', lambda: SimpleNamespace())
    monkeypatch.setattr(real, 'run_tests_v2', lambda *a, **k: SimpleNamespace(exit_code=0))
    report = real.qualify(out, archive, ('app.py',), out/'lock', out/'seccomp', out/'scanner', 'a'*64)
    bundle = flow.review_bundle(out, report)
    assert bundle.is_file()
    # The verified commit is importable in a separate Git repository without a push.
    copy = tmp_path / 'review'
    copy.mkdir()
    real.git(copy, 'init')
    real.git(copy, '-c', 'protocol.file.allow=always', 'fetch', str(source), oid)
    real.git(copy, 'fetch', str(bundle), 'HEAD')
    assert real.git(copy, 'rev-parse', 'FETCH_HEAD').decode().strip() == report['commit_after']
    assert real.git(source, 'rev-parse', 'HEAD').decode().strip() == oid


def test_review_bundle_refuses_changed_tree(tmp_path, monkeypatch):
    _, oid, out = setup(tmp_path, monkeypatch)
    archive = candidate(tmp_path, out)
    monkeypatch.setattr(real, 'load_lock', lambda *a: {'images': {}})
    monkeypatch.setattr(real, 'Docker', lambda: SimpleNamespace())
    monkeypatch.setattr(real, 'run_tests_v2', lambda *a, **k: SimpleNamespace(exit_code=0))
    report = real.qualify(out, archive, ('app.py',), out/'lock', out/'seccomp', out/'scanner', 'a'*64)
    report['final_tree_sha256'] = '0'*64
    with pytest.raises(ValueError, match='bundle-tree'):
        flow.review_bundle(out, report)
    assert not (out/'review.bundle').exists()


def fixture_rows():
    return [dict(id='a', event='request', alias='developer', upstream_model='chosen', title_prompt_sha256=None),
            dict(id='a', event='result', status='ok', http_status=200, tools=[dict(id='edit', name='edit', arguments_sha256='a'*64)])]


@pytest.mark.parametrize('change', ['none', 'failed', 'wrong_model', 'write', 'unpaired', 'duplicate', 'no_edit'])
def test_ledger_boundary(change):
    rows = fixture_rows()
    if change == 'none':
        assert ledger_proof(rows, 'chosen', 2)['ledger'] == rows
        return
    if change == 'failed':
        rows[1]['status'] = 'uncertain'
    if change == 'wrong_model':
        rows[0]['upstream_model'] = 'other'
    if change == 'write':
        rows[1]['tools'][0]['name'] = 'write'
    if change == 'unpaired':
        rows.append(dict(id='b', event='request', alias='developer', upstream_model='chosen'))
    if change == 'duplicate':
        rows[1]['tools'] *= 2
    if change == 'no_edit':
        rows[1]['tools'][0]['name'] = 'read'
    with pytest.raises(ValueError):
        ledger_proof(rows, 'chosen', 3)


def test_real_direct_reconcile_multiple_calls_and_title():
    sessions, messages, active, proof = direct_fixture()
    args = {'path': '/work/canary.txt'}
    messages[1]['content'].insert(0, {'type': 'tool', 'id': 'read1', 'name': 'read', 'state': {'input': args}})
    proof['ledger'][0]['id'] = 'b'
    proof['ledger'][0]['tools'].append({'id': 'read1', 'name': 'read', 'arguments_sha256': digest(args)})
    proof['ledger'] += [dict(id='t', event='request', title_prompt_sha256=digest('the task')),
                        dict(id='t', event='result', status='ok', tools=[], text_sha256=digest('fixture'))]
    assert direct_reconcile(sessions, messages, active, proof, real_prompt='the task')['tools'] == 2
    with pytest.raises(ValueError, match='unattributed'):
        direct_reconcile(sessions, messages, active, proof, real_prompt='wrong task')


def test_real_provider_secret_refused_before_transport():
    policy = EditBoundary(frozenset(('app.py',)), frozenset(('app.py',)))
    with pytest.raises(ValueError, match='secret-in-request'):
        policy.wrap(lambda *a: pytest.fail('paid transport'), forbidden=('private-marker',))(
            {'messages': [{'role': 'user', 'content': 'private-marker'}]}, 'key', 5)
    raw = completion('chosen', True, 'private-marker')
    with pytest.raises(ValueError, match='secret-in-response'):
        policy.wrap(lambda *a: (Response(raw), lambda: None), forbidden=('private-marker',))(
            {'messages': [], 'stream': True}, 'key', 5)


def test_real_flow_requires_authorization_before_any_io(tmp_path, monkeypatch):
    monkeypatch.setattr(flow, 'load_lock', lambda *a: pytest.fail('load lock'))
    with pytest.raises(ValueError, match='authorization'):
        flow.run(tmp_path, 'a'*40, tmp_path/'out', 'task', ('app.py',), tmp_path/'lock', tmp_path/'seccomp',
                 tmp_path/'scanner', 'a'*64, key_file=tmp_path/'key', model='chosen', egress='external', authorized=False)


@pytest.mark.parametrize("runtime_unqualified", [False, True])
def test_real_flow_end_to_end_host_with_doubled_agent(tmp_path, monkeypatch, runtime_unqualified):
    source, oid, previous = setup(tmp_path, monkeypatch)
    key = tmp_path/'key'
    key.write_text('dummy-test-key')
    key.chmod(0o600)
    out = tmp_path/'actual'
    loader = 'load_runtime_manifest' if runtime_unqualified else 'load_lock'
    other = 'load_lock' if runtime_unqualified else 'load_runtime_manifest'
    monkeypatch.setattr(flow, loader, lambda *a: {'images': {}})
    monkeypatch.setattr(flow, other, lambda *a: pytest.fail('wrong manifest loader'))
    monkeypatch.setattr(flow, 'Docker', lambda: SimpleNamespace())
    monkeypatch.setattr(real, loader, lambda *a: {'images': {}})
    monkeypatch.setattr(real, other, lambda *a: pytest.fail('wrong test manifest loader'))
    monkeypatch.setattr(real, 'Docker', lambda: SimpleNamespace())
    codes = iter([1, 0])
    monkeypatch.setattr(real, 'run_tests_v2', lambda *a, **k: SimpleNamespace(exit_code=next(codes), stdout='assertion failed', stderr=''))
    monkeypatch.setattr('opencode_pipeline.v2_test_sandbox.scan_output', lambda *a, **k: None)
    seen = []
    def producer(raw, prompt, dest, allowed, *a, **kw):
        assert kw.get('runtime_unqualified', False) is runtime_unqualified
        assert kw['native_ecc_hooks'] is runtime_unqualified
        seen.append((prompt, kw['calls']))
        if len(seen) == 2:
            assert hashlib.sha256(raw).hexdigest() == hashlib.sha256((dest/'produced-1.tar').read_bytes()).hexdigest()
            assert 'assertion failed' in prompt
        staging = tmp_path / ('stage-' + str(len(seen)))
        shutil.copytree(source, staging, ignore=shutil.ignore_patterns('.git'))
        (staging/'app.py').write_text('value = ' + str(len(seen)+1) + '\n')
        path = dest / ('produced-' + str(len(seen)) + '.tar')
        path.write_bytes(pack_tree(staging, exclude_generated=True)[0])
        return path
    monkeypatch.setattr(flow, 'produce', producer)
    phases = []
    result = flow.run(source, oid, out, 'fix value', ('app.py',), out/'lock', out/'seccomp', out/'scanner', 'a'*64,
                      key_file=key, model='chosen', egress='external', authorized=True, max_calls=9, progress=phases.append, runtime_unqualified=runtime_unqualified)
    assert phases == ['ADMISSION', 'DEVELOPMENT', 'TESTS', 'CORRECTION', 'RETEST', 'COMMIT', 'BUNDLE']
    assert result['status'] == 'PASS' and result['autocorrection_attempts'] == 1
    assert result['review_bundle'] == 'review.bundle' and [x[1] for x in seen] == [5, 4]
    assert result['image_qualification'] == ('NOT_PERFORMED' if runtime_unqualified else 'QUALIFIED')
    assert not result['published'] and not result['production_ready']
    assert json.loads((out/'real-flow.json').read_text()) == result
    assert (source/'app.py').read_text() == 'value = 1\n'


def test_real_runtime_refuses_repo_opencode_config(tmp_path):
    (tmp_path/'app.py').write_text('x=1')
    (tmp_path/'opencode.json').write_text('{}')
    raw, _ = pack_tree(tmp_path)
    with pytest.raises(ValueError, match='runtime-config'):
        produce(raw, 'task', tmp_path, ('app.py',), tmp_path/'lock', tmp_path/'seccomp', tmp_path/'scanner', 'a'*64,
                key='dummy-key', model='chosen', egress='network', calls=2, seconds=60)


def test_nonlegacy_toolchain_probe_blocks_before_provider(tmp_path, monkeypatch):
    from opencode_pipeline import v2_real_flow as flow
    source, oid, _ = setup(tmp_path, monkeypatch)
    key = tmp_path / 'keyfile'
    key.write_text('private-key-test')
    key.chmod(0o600)
    out = tmp_path / 'probe-run'
    monkeypatch.setattr(flow, 'load_lock', lambda *a: {'images': {}})
    monkeypatch.setattr(flow, 'Docker', lambda: object())
    monkeypatch.setattr(flow, 'produce', lambda *a, **k: pytest.fail('provider called before toolchain admission'))
    def probe(repo, profile, timeout, **kwargs):
        assert repo == out / 'candidate' and profile == 'python-pytest' and kwargs['probe_only'] is True
        return SimpleNamespace(exit_code=125)
    monkeypatch.setattr(flow, 'run_tests_v2', probe)
    result = flow.run(source, oid, out, 'modify app.py', ('app.py',), tmp_path/'lock', tmp_path/'seccomp',
                      tmp_path/'scanner', 'a'*64, key_file=key, model='test', egress='net', authorized=True,
                      test_profile='python-pytest')
    assert result['status'] == 'BLOCKED' and result['provider_called'] is False
    assert result['reason'] == 'v2-test-toolchain-unavailable-or-unqualified'


@pytest.mark.parametrize('key', ['a', 'x'*4097, 'x'*16000])
def test_private_key_has_no_arbitrary_length_restriction(tmp_path, key):
    p = tmp_path / 'key'
    p.write_text(key)
    p.chmod(0o600)
    assert flow.private_key(p) == key


@pytest.mark.parametrize('key', ['', '  ', 'a b', 'a\x00b'])
def test_private_key_rejects_empty_or_unsafe_header_value(tmp_path, key):
    p = tmp_path / 'key'
    p.write_text(key)
    p.chmod(0o600)
    with pytest.raises(ValueError, match='real-key-format'):
        flow.private_key(p)


def test_two_corrections_share_the_explicit_total_budget(tmp_path, monkeypatch):
    source, oid, _ = setup(tmp_path, monkeypatch)
    key = tmp_path/'key'
    key.write_text('dummy-test-key')
    key.chmod(0o600)
    out = tmp_path/'multi'
    monkeypatch.setattr(flow, 'load_lock', lambda *a: {'images': {}})
    monkeypatch.setattr(flow, 'Docker', lambda: SimpleNamespace())
    monkeypatch.setattr(real, 'load_lock', lambda *a: {'images': {}})
    monkeypatch.setattr(real, 'Docker', lambda: SimpleNamespace())
    codes = iter([1, 1, 0])
    timeouts = []
    def tests(*a, **kw):
        timeouts.append(a[2])
        return SimpleNamespace(exit_code=next(codes), stdout='failed', stderr='')
    monkeypatch.setattr(real, 'run_tests_v2', tests)
    monkeypatch.setattr('opencode_pipeline.v2_test_sandbox.scan_output', lambda *a, **k: None)
    seen = []
    def producer(raw, prompt, dest, allowed, *a, **kw):
        seen.append((kw['calls'], kw['seconds']))
        staging = tmp_path / ('stage-' + str(len(seen)))
        shutil.copytree(source, staging, ignore=shutil.ignore_patterns('.git'))
        (staging/'app.py').write_text('value = ' + str(len(seen)+1) + '\n')
        path = dest / ('produced-' + str(len(seen)) + '.tar')
        path.write_bytes(pack_tree(staging, exclude_generated=True)[0])
        return path
    monkeypatch.setattr(flow, 'produce', producer)
    result = flow.run(source, oid, out, 'fix value', ('app.py',), out/'lock', out/'seccomp', out/'scanner', 'a'*64,
                      key_file=key, model='chosen', egress='external', authorized=True,
                      max_calls=31, max_corrections=2, seconds=600, test_timeout=300)
    assert result['status'] == 'PASS' and result['autocorrection_attempts'] == 2
    assert seen == [(11,600), (10,600), (10,600)] and timeouts == [300]*3
    assert (out/'failed-candidate.tar').is_file() and (out/'failed-candidate-1.tar').is_file()


def test_agent_failure_detail_reaches_real_flow(tmp_path, monkeypatch):
    from opencode_pipeline.v2_failure_detail import AgentExit
    source, oid, _ = setup(tmp_path, monkeypatch)
    key = tmp_path/'key'
    key.write_text('private-api-secret')
    key.chmod(0o600)
    out = tmp_path/'failure'
    monkeypatch.setattr(flow, 'load_lock', lambda *a: {'images': {}})
    monkeypatch.setattr(flow, 'Docker', lambda: SimpleNamespace())
    def refuse(*args, **kwargs):
        exc = AgentExit('agent-cli-exit', 1)
        exc.gateway_diagnostic = {'available':True,'requests':1,'results':1,'successful':0,'http_statuses':[429]}
        raise exc
    monkeypatch.setattr(flow, 'produce', refuse)
    result = flow.run(source, oid, out, 'modify app.py', ('app.py',), tmp_path/'lock', tmp_path/'seccomp',
                      tmp_path/'scanner', 'a'*64, key_file=key, model='test', egress='net', authorized=True)
    assert result['status'] == 'FAIL' and result['error_type'] == 'AgentExit'
    assert result['failure_detail']['gateway']['http_statuses'] == [429]
    assert result['failure_detail']['exit_code'] == 1
    assert 'private-api-secret' not in (out/'real-flow.json').read_text()
