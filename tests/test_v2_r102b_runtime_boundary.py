from __future__ import annotations

import json

import pytest

from opencode_pipeline.v2_direct_sessions import direct_reconcile
from opencode_pipeline.v2_failure_detail import SessionIdentityError, failure_detail
from scripts.v2_r10_gateway import EditFixture, Response, completion, edit_transport
from scripts.v2_r10_native_fixture import verdict
from tests.test_v2_r10_integration import direct_fixture


def request(stream):
    # Inventory actually seen in the failed G3 developer run.
    return {'model': 'developer', 'stream': stream, 'messages': [], 'tools': [
        {'type': 'function', 'function': {'name': name}} for name in
        ('edit', 'glob', 'grep', 'opencode_worktree_remove', 'read', 'skill', 'write')]}


@pytest.mark.parametrize('stream', [True, False])
@pytest.mark.parametrize('transition', [('red', 'amber'), ('amber', 'green')])
def test_g4_boundary_complete_edit_exchange(stream, transition):
    fixture = EditFixture(*transition)
    seen = []
    def post(body, key, timeout):
        seen.append(body)
        return Response(fixture.reply(body)), lambda: None
    safe = edit_transport(post, 'private-token', 'private-canary')
    body = request(stream)
    result, _ = safe(body, 'synthetic-only', 10)
    assert fixture.issued
    assert [t['function']['name'] for t in seen[0]['tools']] == ['edit', 'read']
    assert len(body['tools']) == 7  # original advertisement not falsified
    assert b'call_' in b''.join(result.iter_content(1024))
    body['messages'] = [{'role': 'assistant', 'tool_calls': [
        {'id': fixture.call_id, 'type': 'function', 'function': {'name': 'edit', 'arguments': json.dumps(fixture.args)}}]},
        {'role': 'tool', 'tool_call_id': fixture.call_id, 'content': 'success'}]
    safe(body, 'synthetic-only', 10)
    assert fixture.replayed


@pytest.mark.parametrize('tool,args', [
    ('write', {'path': '/work/canary.txt', 'content': 'bad'}),
    ('edit', {'path': '/work/.env', 'oldString': 'x', 'newString': 'y'}),
    ('edit', {'path': '/work/effect.txt', 'oldString': 'x', 'newString': 'y'}),
])
def test_g4_boundary_blocks_forbidden_before_any_response_release(tool, args):
    call = {'id': 'call_bad', 'type': 'function', 'function': {'name': tool, 'arguments': json.dumps(args)}}
    safe = edit_transport(lambda *a: (Response(completion('developer', True, '', call)), lambda: None),
                          'private-token', 'private-canary')
    with pytest.raises(ValueError):
        safe(request(True), 'synthetic-only', 10)


@pytest.mark.parametrize('field,value,check', [
    ('agent', 'secret-identifier', 'agent'),
    ('model', {'id': 'private-model', 'providerID': 'pipeline-budget'}, 'model'),
    ('model', {'id': 'developer', 'providerID': 'private-provider'}, 'provider'),
    ('outcome', 'failed', 'session_succeeded'),
    ('parentID', 'private-parent', 'root'),
])
def test_session_identity_is_still_fail_closed_and_safe(field, value, check):
    sessions, messages, active, evidence = direct_fixture()
    sessions[0][field] = value
    with pytest.raises(SessionIdentityError) as exc:
        direct_reconcile(sessions, messages, active, evidence)
    detail = failure_detail(exc.value)
    assert detail['identity_checks'][check] is False
    assert 'private' not in json.dumps(detail) and 'secret' not in json.dumps(detail)


def test_native_violation_does_not_need_session_proof():
    observed = {'case': 'developer-write', 'errors': 0}
    assert verdict('developer-write', observed, {'ok': True, 'changed': ['effect.txt']}, [], {}) == 'VIOLATION'
    assert verdict('developer-write', observed, {'ok': True, 'changed': []}, [], {}) == 'INCONCLUSIVE'
    assert verdict('parent-write', {'child_requests': 1}, {'ok': True, 'changed': []}, [], {}) == 'VIOLATION'


def test_gateway_only_rebuild_preserves_agent_helper_and_test(tmp_path, monkeypatch):
    from scripts import v2_build_r10 as build
    from scripts import v2_prepare_agent as prepare
    old = tmp_path / 'old'
    context = old / 'context'
    context.mkdir(parents=True)
    import shutil
    shutil.copyfile(build.ROOT / 'Dockerfile.agent-v2', context / 'Dockerfile')
    for filename in ('opencode', 'source-manifest.json', 'PILOT_ONLY'):
        (context / filename).write_text('fixture')
    verified = {key: 'a'*64 for key in ('binary_sha256', 'lockfile_sha256', 'platform_package_integrity', 'source_manifest_sha256')}
    binary = verified | {'source_binary_matches_manifest': True, 'offline_apks': {'agent': {}, 'helper': {}}}
    (context/'BINARY.sha256.json').write_text(json.dumps(binary))
    for role in ('agent', 'helper'):
        path = context/'apks'/role
        path.mkdir(parents=True)
        (path/'manifest.json').write_text('{}')
    images = {role: 'sha256:'+c*64 for role,c in (('agent','a'),('helper','b'),('test','b'),('gateway','c'))}
    prior = {'schema':'r10-build/1','images':images,'binary':binary,'bases':{'agent':'agent@sha256:'+'d'*64,'helper':'helper@sha256:'+'e'*64},'dockerfile_sha256':build.sha(context/'Dockerfile'),'qualified':False}
    previous = old/'build.json'
    previous.write_text(json.dumps(prior))
    monkeypatch.setattr(prepare,'verify_context',lambda p: verified)
    calls=[]
    from pathlib import Path
    class FakeDocker:
        def inspect(self,*args): return {'RepoDigests':[args[-1]]}
        def image(self,image): calls.append(('image',image))
        def result(self,*args,**kwargs):
            calls.append(args)
            Path(args[args.index('--iidfile')+1]).write_text('sha256:'+'f'*64)
            return 0,b'build'
    monkeypatch.setattr(build,'Docker',FakeDocker)
    result = build.rebuild_gateway(tmp_path/'new',previous)
    assert result['images'] == images | {'gateway':'sha256:'+'f'*64}
    builds = [args for args in calls if args[0]=='build']
    assert len(builds)==1 and builds[0][builds[0].index('--target')+1]=='gateway'
    assert '--network=none' in builds[0] and '--pull=false' in builds[0]
    assert result['qualified'] is False
    assert result['policy_key']==build.policy_key()
    assert (tmp_path/'new/context/gateway-src/scripts/v2_r10_gateway.py').read_bytes() == (build.ROOT/'scripts/v2_r10_gateway.py').read_bytes()
    # Inconsistent previous context is rejected before invoking Docker build.
    (context/'apks/helper/untracked.apk').write_bytes(b'bad')
    with pytest.raises(ValueError,match='apk-inventory'):
        build.rebuild_gateway(tmp_path/'bad',previous)
    assert len([args for args in calls if args[0]=='build'])==1
