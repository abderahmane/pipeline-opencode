"""Development tests only: no Docker or provider; not qualification G0–G4."""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import tarfile

import pytest

from opencode_pipeline.v2_apply import apply_verified
from opencode_pipeline.v2_callpaths import verify
from opencode_pipeline.v2_confinement import AgentProfile, docker_args
from opencode_pipeline.v2_direct_sessions import direct_reconcile, normalize_snapshot
from opencode_pipeline.v2_docker import bounded
from opencode_pipeline.v2_gate_cache import read_prior, reusable
from opencode_pipeline.v2_image_lock import review_scan
from opencode_pipeline.v2_ledger import digest
from opencode_pipeline.v2_output_guard import validate_archive
from opencode_pipeline.v2_runner import (
    CONTEXT,
    MODEL,
    PROMPT,
    PilotContext,
    run_task_v2,
)
from opencode_pipeline.v2_worktree_guard import pack_tree
from scripts.v2_r10_gateway import EditFixture
from scripts.v2_validate import V1_C15_APPROVED, v1_baseline_status, v1_unchanged

IMAGE = 'sha256:' + 'a' * 64
DIFF = 'sha256:' + 'b' * 64


def tar_entry(name, data=b'value', mode=0o644, kind=tarfile.REGTYPE):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:', format=tarfile.USTAR_FORMAT) as t:
        row = tarfile.TarInfo(name)
        row.type = kind
        row.mode = mode
        row.size = len(data) if kind == tarfile.REGTYPE else 0
        if kind == tarfile.SYMTYPE:
            row.linkname = '/host/secret'
        t.addfile(row, io.BytesIO(data) if kind == tarfile.REGTYPE else None)
    return stream.getvalue()


def test_v1_and_callpaths():
    baseline = v1_baseline_status()
    assert baseline['status'] == 'PASS'
    assert baseline['checked'] == 85
    assert {e['path']: (e['historical_sha256'], e['approved_sha256']) for e in baseline['approved_exceptions']} == {
        'opencode_pipeline/parallel_slots.py': (
            'c2e13efca08927af81519b970fce639148d142d304a676e721316c0c18c2f385',
            '98cc2276a81d5ca2acb04993e62906e79a6395759e40fcc86f6e2407848bb03f'),
        **V1_C15_APPROVED,
    }
    assert not v1_unchanged()
    assert verify()


@pytest.mark.parametrize('role', ['helper', 'test', 'export', 'reader'])
def test_network_disabled_profiles(role):
    profile = AgentProfile(IMAGE, 'none', 'private', role=role)
    args = docker_args(profile)
    assert args[args.index('--network') + 1] == 'none'
    assert '--read-only' in args and '--cap-drop' in args
    assert ('readonly' in args[args.index('--mount') + 1]) == (role in ('export', 'reader'))


def test_agent_cannot_use_none_or_host():
    for network in ('none', 'host', 'bridge', 'default'):
        with pytest.raises(ValueError):
            AgentProfile(IMAGE, network, 'private')


def test_bounded_nonzero_and_stdin():
    code, raw = bounded([sys.executable, '-c', 'import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.exit(7)'], data=b'fixed', limit=5)
    assert (code, raw) == (7, b'fixed')


def test_bounded_overflow():
    with pytest.raises(ValueError, match='capture-limit'):
        bounded([sys.executable, '-c', 'print("x"*1000)'], limit=10)


def test_bounded_timeout():
    with pytest.raises(subprocess.TimeoutExpired):
        bounded([sys.executable, '-c', 'import time;time.sleep(10)'], timeout=.1)


def test_bounded_no_provider_env(monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'synthetic')
    with pytest.raises(ValueError, match='ambient'):
        bounded([sys.executable, '-c', 'print(1)'])


def scan_fixture():
    return {'diagnostics_complete': True, 'status': 'VIOLATION', 'image': IMAGE, 'sensitive_names': 0,
            'config_scan': {'finding_count': 0, 'status': 'PASS', 'fingerprints': []},
            'layers': [{'diff_id': DIFF, 'scan': {'status': 'VIOLATION', 'finding_count': 1, 'fingerprints': [
                {'path': 'public-example', 'rule': 'generic-api-key', 'line': 1, 'file_sha256': 'c'*64, 'value_sha256': 'd'*64}]}}]}


def test_review_exact_identity():
    report = scan_fixture()
    review = {'schema': 'r10-image-review/1', 'entries': []}
    first = review_scan(report, review)
    assert first['unresolved'] == 1 and first['status'] == 'FAIL'
    review['entries'] = [{'image': IMAGE, 'identity': first['remaining'][0]['identity'], 'status': 'NOT_A_SECRET',
                          'reviewer': 'synthetic', 'date': '2026-12-06', 'reason': 'test-vector', 'reference': 'unit fixture'}]
    assert review_scan(report, review)['status'] == 'PASS'
    report['layers'][0]['scan']['fingerprints'][0]['value_sha256'] = 'e'*64
    with pytest.raises(ValueError, match='stale'):
        review_scan(report, review)


def test_review_incomplete_scan_refused():
    report = scan_fixture()
    report['diagnostics_complete'] = False
    with pytest.raises(ValueError, match='incomplete'):
        review_scan(report, {'schema': 'r10-image-review/1', 'entries': []})


def test_review_sensitive_inventory():
    report = scan_fixture()
    report['sensitive_names'] = 1
    with pytest.raises(ValueError, match='sensitive-inventory'):
        review_scan(report, {'schema': 'r10-image-review/1', 'entries': []})


def test_snapshot_normalizes_private_modes():
    raw = tar_entry('data/session.db', b'fixture', mode=0o600)
    entries = validate_archive(normalize_snapshot(raw, (b'forbidden',)))
    assert entries[0].mode == 0o644 and entries[0].data == b'fixture'


@pytest.mark.parametrize('name', ['../outside', 'data/../outside', 'config/auth.json', '/data/file', 'data/.env'])
def test_snapshot_rejects_paths(name):
    with pytest.raises(ValueError):
        normalize_snapshot(tar_entry(name), ())


def test_snapshot_rejects_link_or_canary():
    with pytest.raises(ValueError):
        normalize_snapshot(tar_entry('data/link', kind=tarfile.SYMTYPE), ())
    with pytest.raises(ValueError):
        normalize_snapshot(tar_entry('data/state', b'forbidden'), (b'forbidden',))


def test_apply_verified_file_modes(tmp_path):
    root = tmp_path / 'repo'
    root.mkdir()
    (root/'a').write_bytes(b'old')
    (root/'a').chmod(0o644)
    _, baseline = pack_tree(root)
    apply_verified(root, tar_entry('a', b'new', mode=0o755), baseline)
    assert (root/'a').read_bytes() == b'new' and (root/'a').stat().st_mode & 0o777 == 0o755


def test_apply_changed_host_refused(tmp_path):
    root = tmp_path / 'repo'
    root.mkdir()
    (root/'a').write_bytes(b'old')
    (root/'a').chmod(0o644)
    _, baseline = pack_tree(root)
    (root/'a').write_bytes(b'host change')
    with pytest.raises(ValueError, match='worktree-changed'):
        apply_verified(root, tar_entry('a', b'new'), baseline)
    assert (root/'a').read_bytes() == b'host change'


def test_fixture_correlation():
    fixture = EditFixture('red', 'amber')
    body = {'model': 'developer', 'stream': False, 'tools': [{'function': {'name': name}} for name in ('edit', 'read')], 'messages': []}
    call = json.loads(fixture.reply(body))['choices'][0]['message']['tool_calls'][0]
    assert json.loads(call['function']['arguments'])['newString'] == 'amber'
    with pytest.raises(ValueError, match='not-replayed'):
        fixture.reply(body)
    body['messages'] = [{'role': 'assistant', 'tool_calls': [call]}, {'role': 'tool', 'tool_call_id': call['id'], 'content': 'success'}]
    fixture.reply(body)
    assert fixture.evidence()['replayed']


def test_fixture_refuses_shell():
    with pytest.raises(ValueError, match='tool-inventory'):
        EditFixture().reply({'model': 'developer', 'tools': [{'function': {'name': name}} for name in ('read', 'edit', 'shell')], 'messages': []})


def direct_fixture():
    model = {'id': 'developer', 'providerID': 'pipeline-budget'}
    session = {'id': 'session', 'agent': 'pipeline-edit', 'outcome': 'succeeded', 'model': model, 'title': 'fixture'}
    args = {'path': '/work/canary.txt', 'oldString': 'red', 'newString': 'green'}
    content = [{'type': 'tool', 'id': 'call1', 'name': 'edit', 'state': {'input': args}}, {'type': 'text', 'text': 'done'}]
    messages = [{'type': 'idle', 'outcome': 'succeeded'}, {'type': 'assistant', 'agent': 'pipeline-edit', 'model': model, 'content': content}]
    evidence = {'fixture': {'title_sha256': digest('fixture')}, 'ledger': [{'event': 'result', 'status': 'ok', 'text_sha256': digest('done'), 'tools': [{'id': 'call1', 'name': 'edit', 'arguments_sha256': digest(args)}]}]}
    return [session], messages, {'data': {}}, evidence


def test_direct_session_reconciles():
    assert direct_reconcile(*direct_fixture())['status'] == 'PASS'


def test_direct_session_mismatch_refused():
    sessions, messages, active, evidence = direct_fixture()
    evidence['ledger'][0]['tools'][0]['arguments_sha256'] = digest('other')
    with pytest.raises(ValueError, match='ledger-mismatch'):
        direct_reconcile(sessions, messages, active, evidence)


def test_direct_session_rejects_active():
    sessions, messages, _, evidence = direct_fixture()
    with pytest.raises(ValueError, match='inventory'):
        direct_reconcile(sessions, messages, {'data': {'session': 'running'}}, evidence)


def test_runner_refuses_without_context(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENCODE_RUNTIME', 'v2')
    assert run_task_v2(tmp_path, PROMPT, MODEL, 60, tmp_path/'log')[0] == 125
    assert not (tmp_path/'log').exists()


@pytest.mark.parametrize('kwargs', [{'max_tries': 2}, {'command': 'shell'}, {'extra_env': {'x': 'y'}}, {'profile': 'other'}, {'fallback': object()}])
def test_runner_refuses_unsupported(tmp_path, monkeypatch, kwargs):
    monkeypatch.setenv('OPENCODE_RUNTIME', 'v2')
    token = CONTEXT.set(PilotContext(tmp_path, tmp_path, tmp_path/'lock', tmp_path/'seccomp', tmp_path/'scanner', 'a'*64, True))
    try:
        assert run_task_v2(tmp_path, PROMPT, MODEL, 60, tmp_path/'log', **kwargs)[0] == 125
    finally:
        CONTEXT.reset(token)
    assert not (tmp_path/'log').exists()


def test_cache_rejects_changed_evidence(tmp_path):
    report = {'schema': 'r10-validation/1', 'source_unchanged': True, 'qualified': False, 'production_ready': False,
              'gates': {'G0': {'status': 'PASS', 'cache_key': 'exact'}, 'G1': {'status': 'FAIL', 'cache_key': 'exact'}}}
    path = tmp_path/'validation.json'
    path.write_text(json.dumps(report))
    (tmp_path/'SHA256SUMS.json').write_text(json.dumps({'validation.json': hashlib.sha256(path.read_bytes()).hexdigest()}))
    prior = read_prior(tmp_path)
    assert reusable(prior, 'G0', 'exact')['cached']
    assert reusable(prior, 'G0', 'changed') is None and reusable(prior, 'G1', 'exact') is None
    path.write_text('{}')
    with pytest.raises(ValueError, match='evidence-changed'):
        read_prior(tmp_path)


def test_pilot_red_green_and_local_commit_mocked(tmp_path, monkeypatch):
    import main_v2
    from opencode_pipeline import v2_docker, v2_image_lock, v2_runner, v2_test_sandbox
    from opencode_pipeline.git_ops import CmdResult

    monkeypatch.setattr(v2_image_lock, 'load_lock', lambda *a, **k: {'images': {}})
    monkeypatch.setattr(v2_docker, 'Docker', lambda: object())
    monkeypatch.setattr(v2_test_sandbox, 'run_tests_v2', lambda repo, *a, **k: CmdResult(0 if (repo/'canary.txt').read_text() == 'green' else 1, '', ''))
    def fake_runner(repo, prompt, *a, **k):
        before, after = v2_runner.TRANSITIONS[prompt]
        assert (repo/'canary.txt').read_text() == before
        (repo/'canary.txt').write_text(after)
        return 0, 'synthetic double'
    monkeypatch.setattr(v2_runner, 'run_task_v2', fake_runner)
    monkeypatch.setenv('OPENCODE_RUNTIME', 'v2')
    report = main_v2.pilot(tmp_path/'out', tmp_path/'lock', tmp_path/'seccomp', tmp_path/'scanner', 'a'*64, authorize_synthetic=True)
    assert report['status'] == 'PASS' and report['red'] == report['intermediate_test'] == 1
    assert report['autocorrection_attempts'] == 1 and report['green'] == 0
    assert report['commit_before'] != report['commit_after']
