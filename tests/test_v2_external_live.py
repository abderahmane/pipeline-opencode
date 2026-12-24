"""Offline evidence for the native external transport and CI bootstrap."""
import base64
import io
import json
import socket
import sqlite3
import tarfile
import threading
from unittest.mock import Mock

import pytest

from opencode_pipeline import v2_external_gateway as gate
from opencode_pipeline import v2_external_live as live
from opencode_pipeline.v2_real_provider import EditBoundary
from scripts import v2_external_live as harness
from scripts import v2_gateway_sidecar as sidecar


@pytest.fixture
def route():
    return gate.Route('freellmapi', 'groq', 'model', 'model', 3001)


def reply(route, **changes):
    data = {'id': 'completion-test', 'created': 1, 'model': route.model,
            'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'OK'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3}}
    data.update(changes)
    return gate.Reply(200, {'x-routed-via': route.identity}, json.dumps(data).encode())


def transport(route, response):
    row = {'id': route.request_model}
    if route.qualified_dispatch:
        row.update(execution_status='ready', available=True, owned_by='freellmapi')
    return Mock(side_effect=[gate.Reply(200, {}, json.dumps({'data': [row]}).encode()), response])


@pytest.mark.parametrize('stream', [True, False])
def test_buffered_native_response(route, tmp_path, stream):
    send = transport(route, reply(route))
    post = live.native_transport(route, gate.ProbeQuota(tmp_path / 'private'), confirmed=True, send=send)
    res, close = post({'model': route.request_model, 'stream': stream, 'messages': []}, 'private-key', 20)
    close()
    assert send.call_count == 2
    assert send.call_args.args[2]['stream'] is False
    assert send.call_args.args[2]['max_tokens'] == live.NATIVE_OUTPUT
    assert b'private-key' not in res.raw
    if stream:
        assert res.raw.endswith(b'data: [DONE]\n\n')
        assert b'chat.completion.chunk' in res.raw
    else:
        assert json.loads(res.raw)['usage']['total_tokens'] == 3


@pytest.mark.parametrize('changes', [{'usage': None}, {'model': 'other'}, {'choices': []},
                                    {'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 9}},
                                    {'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3, 'cost': 1}}])
def test_refusal_keeps_reservation(route, tmp_path, changes):
    root = tmp_path / 'private'
    post = live.native_transport(route, gate.ProbeQuota(root), confirmed=True, send=transport(route, reply(route, **changes)))
    with pytest.raises(ValueError):
        post({'model': route.model}, 'private-key', 20)
    with sqlite3.connect(root / 'gateway-quota.sqlite3') as db:
        assert db.execute('SELECT status FROM attempts').fetchone() == ('REFUSED',)


def test_confirmation_and_wrong_model(route, tmp_path):
    send = Mock()
    quota = gate.ProbeQuota(tmp_path / 'private')
    with pytest.raises(ValueError, match='confirmation'):
        live.native_transport(route, quota, confirmed=False, send=send)
    post = live.native_transport(route, quota, confirmed=True, send=send)
    with pytest.raises(ValueError, match='route'):
        post({'model': 'other'}, 'private-key', 20)
    send.assert_not_called()


def test_shared_native_quota(route, tmp_path):
    quota = gate.ProbeQuota(tmp_path / 'private')
    quota.reserve(route)
    other = gate.Route('omniroute', 'groq', 'model', 'groq/model', 20128)
    for _ in range(999):
        quota.reserve(other, native=True)
    with pytest.raises(ValueError, match='exhausted'):
        quota.reserve(route, native=True)


def test_fixture_through_native_edit_boundary(route, tmp_path):
    send = harness.fixture_transport(route)
    post = live.native_transport(route, gate.ProbeQuota(tmp_path / 'private'), confirmed=True, send=send)
    boundary = EditBoundary(frozenset({'canary.txt'}), frozenset({'canary.txt'}))
    guarded = boundary.wrap(post, forbidden=('secret-token', 'synthetic-fixture-only'))
    res, close = guarded({'model': route.model, 'messages': [], 'stream': True,
                          'tools': [{'type': 'function', 'function': {'name': name}} for name in ('read', 'edit')]},
                         'synthetic-fixture-only', 20)
    try:
        assert b'canary.txt' in b''.join(res.iter_content(4096))
    finally:
        close()


def test_unix_server(tmp_path):
    path = tmp_path / 's'
    with harness.UnixServer(str(path), harness.Quiet) as server:
        def app(environ, start):
            start('200 OK', [('Content-Type', 'text/plain'), ('Content-Length', '2')])
            return [b'OK']
        server.set_app(app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(3)
                sock.connect(str(path))
                sock.sendall(b'GET / HTTP/1.0\r\nHost: localhost\r\n\r\n')
                with sock.makefile('rb') as f:
                    assert f.read().endswith(b'OK')
        finally:
            server.shutdown()
            thread.join(3)


def test_sidecar_rejects_mutable_image_and_env(tmp_path):
    with pytest.raises(ValueError, match='pin'):
        sidecar.validate_image('freellmapi', sidecar.IMAGES['freellmapi'] + ':latest')
    image = sidecar.IMAGES['freellmapi'] + '@sha256:' + 'a' * 64
    assert sidecar.validate_image('freellmapi', image) == image
    for config in ('PORT=1', 'GITHUB_TOKEN=secret', 'A=1\nA=2'):
        with pytest.raises(ValueError):
            sidecar.config_file(config, tmp_path / 'env')
    sidecar.config_file('FREEAPI_CONFIG_JSON={}', tmp_path / 'env')
    assert (tmp_path / 'env').stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('name', ['config.json', '../config.json'])
def test_state_archive(tmp_path, name):
    blob = io.BytesIO()
    with tarfile.open(fileobj=blob, mode='w:gz') as archive:
        row = tarfile.TarInfo(name)
        row.size = 2
        archive.addfile(row, io.BytesIO(b'{}'))
    encoded = base64.b64encode(blob.getvalue()).decode()
    if name.startswith('..'):
        with pytest.raises(ValueError):
            sidecar.restore_state(encoded, tmp_path)
    else:
        sidecar.restore_state(encoded, tmp_path)
        assert (tmp_path / name).read_bytes() == b'{}'


@pytest.mark.parametrize('gateway', ['freellmapi', 'omniroute'])
def test_private_umask_public_canary_reaches_native_session(tmp_path, monkeypatch, gateway):
    from tests.portable_host import simulate_linux

    simulate_linux(monkeypatch, harness)
    # Reproduce the real staging path, with Docker/registry/scanner stubbed.
    # Before the fix pack_tree rejects the 0600 file under controller umask 077.
    import os
    import stat

    from opencode_pipeline.v2_output_guard import validate_archive

    selected = gate.Route(gateway, 'fixture', 'fixture-model',
                          'fixture-model' if gateway == 'freellmapi' else 'fixture/fixture-model',
                          gate.PORTS[gateway])
    out = tmp_path / 'out'
    monkeypatch.setattr(harness, 'Docker', Mock())
    monkeypatch.setattr(harness.prep, 'historical', Mock(return_value=({'scanner_sha256': 'a' * 64}, {}, {})))
    monkeypatch.setattr(harness.prep, 'restore_pinned', Mock(return_value={'ecc': 'ecc-image'}))
    monkeypatch.setattr(harness.prep, 'copy_scanner', Mock())
    calls = []

    def scan(raw, scanner, expected):
        calls.append(raw)
        assert stat.S_IMODE((out / 'synthetic').stat().st_mode) == 0o700
        assert stat.S_IMODE((out / 'synthetic' / 'canary.txt').stat().st_mode) == 0o644
        assert stat.S_IMODE((out / 'fixture-quota' / 'gateway-quota.sqlite3').stat().st_mode) == 0o600
        assert {e.name: e.data for e in validate_archive(raw)} == {'canary.txt': b'red'}
        return {'status': 'PASS'}

    monkeypatch.setattr(harness, 'scan_archive', scan)
    journal = Mock(side_effect=ValueError('test-stop-before-docker-session'))
    monkeypatch.setattr(harness, 'RunJournal', journal)
    old = os.umask(0o022)
    try:
        report = harness.run(selected, 'synthetic-fixture-only', out, confirmed=True, fixture=True)
    finally:
        os.umask(old)
    assert report['failed_stage'] == 'native-session'
    assert len(calls) == 1
    journal.assert_called_once()
    assert 'runtime_reason' not in report
    assert report['pilot_only'] and not report['production_ready']


@pytest.mark.parametrize('raw,expected', [
    (b'Error response from daemon: unauthorized: test-secret', 'registry-authentication-denied'),
    (b'manifest unknown', 'registry-manifest-unavailable'),
    (b'no matching manifest for linux/amd64', 'registry-platform-unavailable'),
    (b'toomanyrequests: test-secret', 'registry-rate-limited'),
    (b'no space left on device', 'docker-storage-exhausted'),
    (b'digest mismatch', 'registry-integrity-error'),
    (b'dial tcp: i/o timeout', 'registry-network-error'),
    (b'arbitrary test-secret', 'registry-pull-failed-unclassified'),
])
def test_runtime_pull_reason_is_redacted(raw, expected):
    assert harness.prep.pinned_pull_reason(raw) == expected


def test_runtime_reports_failed_pull_role_without_raw_output(route, tmp_path, monkeypatch):
    from tests.portable_host import simulate_linux

    simulate_linux(monkeypatch, harness)
    import os

    from opencode_pipeline.v2_docker import DockerError

    docker = Mock()
    docker.result.return_value = (1, b'unauthorized: test-secret')
    monkeypatch.setattr(harness, 'Docker', Mock(return_value=docker))
    monkeypatch.setattr(harness.prep, 'image_id', Mock(side_effect=DockerError('docker-command-failed:image')))
    old = os.umask(0o022)
    try:
        report = harness.run(route, 'synthetic-fixture-only', tmp_path / 'out', confirmed=True, fixture=True)
    finally:
        os.umask(old)
    assert report['failed_stage'] == 'pinned-runtime'
    assert report['runtime_step'] == 'registry-pull'
    assert report['runtime_role'] == 'agent'
    assert report['runtime_reason'] == 'registry-authentication-denied'
    assert 'test-secret' not in (tmp_path / 'out' / 'summary.json').read_text()
    assert report['pilot_only'] and not report['live_admission']
    docker.result.assert_called_once()


def test_runtime_unknown_exception_is_redacted(route, tmp_path, monkeypatch):
    from tests.portable_host import simulate_linux

    simulate_linux(monkeypatch, harness)
    import os

    monkeypatch.setattr(harness, 'Docker', Mock(side_effect=ValueError('test-secret')))
    old = os.umask(0o022)
    try:
        report = harness.run(route, 'synthetic-fixture-only', tmp_path / 'out', confirmed=True, fixture=True)
    finally:
        os.umask(old)
    assert report['runtime_step'] == 'docker-context'
    assert report['runtime_reason'] == 'runtime-error-unclassified'
    assert 'test-secret' not in (tmp_path / 'out' / 'summary.json').read_text()


@pytest.mark.parametrize('model', ['openai/gpt-oss-20b', 'openai/gpt-oss-120b'])
def test_qualified_freellmapi_catalog_and_wire(tmp_path, model):
    route = gate.Route('freellmapi', 'groq', model, model, 3001,
                       qualified_dispatch=True)
    rows = [{'id': 'auto', 'available': True},
            {'id': model.split('/')[1], 'owned_by': 'freellmapi', 'available': True, 'execution_status': 'ready'},
            {'id': 'other', 'owned_by': 'freellmapi', 'available': True, 'execution_status': 'exhausted'}]
    send = Mock(side_effect=[gate.Reply(200, {}, json.dumps({'data': rows}).encode()), reply(route)])
    post = live.native_transport(route, gate.ProbeQuota(tmp_path / 'private'), confirmed=True, send=send)
    result, close = post({'model': route.request_model, 'messages': [], 'stream': False}, 'private-key', 20)
    close()
    assert send.call_args.args[2]['model'] == 'groq:' + model
    assert json.loads(result.raw)['model'] == route.request_model


@pytest.mark.parametrize('mismatch', ['header', 'model'])
def test_large_model_refuses_silent_switch(tmp_path, mismatch):
    model = 'openai/gpt-oss-120b'
    other = 'openai/gpt-oss-20b'
    route = gate.Route('freellmapi', 'groq', model, model, 3001, qualified_dispatch=True)
    rows = [{'id': 'gpt-oss-120b', 'owned_by': 'freellmapi', 'available': True, 'execution_status': 'ready'}]
    response = (gate.Reply(200, {'x-routed-via': 'groq/' + other}, reply(route).raw)
                if mismatch == 'header' else reply(route, model=other))
    send = Mock(side_effect=[gate.Reply(200, {}, json.dumps({'data': rows}).encode()), response])
    quota = gate.ProbeQuota(tmp_path / 'private')
    post = live.native_transport(route, quota, confirmed=True, send=send)
    with pytest.raises(ValueError, match='external-live-identity' if mismatch == 'header' else 'external-live-model'):
        post({'model': model}, 'private-key', 20)
    assert send.call_count == 2
    assert quota.summary(route)['by_status'] == {'REFUSED': 1}


@pytest.mark.parametrize('rows', [[], [{'id': 'auto', 'available': True}],
    [{'id': 'auto', 'owned_by': 'freellmapi', 'available': True, 'execution_status': 'ready'}],
    [{'id': 'gpt-oss-20b', 'owned_by': 'freellmapi', 'available': False, 'execution_status': 'ready'}],
    [{'id': 'one', 'owned_by': 'freellmapi', 'available': True, 'execution_status': 'ready'},
     {'id': 'two', 'owned_by': 'freellmapi', 'available': True, 'execution_status': 'ready'}],
    [{'id': 'one', 'owned_by': 'freellmapi', 'available': True, 'execution_status': 'ready'}, {'id': 'one'}]])
def test_qualified_catalog_fail_closed(rows, tmp_path):
    route = gate.Route('freellmapi', 'groq', 'openai/gpt-oss-20b', 'openai/gpt-oss-20b', 3001,
                       qualified_dispatch=True)
    send = Mock(return_value=gate.Reply(200, {}, json.dumps({'data': rows}).encode()))
    quota = gate.ProbeQuota(tmp_path / 'private')
    post = live.native_transport(route, quota, confirmed=True, send=send)
    with pytest.raises(ValueError, match='external-live-catalog'):
        post({'model': route.request_model}, 'private-key', 20)
    assert send.call_count == 1
    assert quota.summary(route)['attempts'] == 0


def test_qualified_dispatch_refuses_other_provider_or_model():
    with pytest.raises(ValueError, match='gateway-qualified-dispatch'):
        gate.Route('freellmapi', 'groq', 'model', 'model', 3001, qualified_dispatch=True)
    with pytest.raises(ValueError, match='gateway-qualified-dispatch'):
        gate.Route('omniroute', 'groq', 'model', 'groq/model', 20128, qualified_dispatch=True)


@pytest.mark.parametrize('choices,single', [(None, False), ({}, False), ([], False),
                                            ([None], True), ([{}, {}], False)])
def test_response_shape_handles_non_message_choices(route, choices, single):
    shape = harness.response_shape(route, json.dumps({'choices': choices}).encode())
    assert shape['single_choice'] is single
    assert 'finish_reason' not in shape


def test_observe_transport_preserves_reply_and_redacts(route):
    secret = 'private-provider-secret'
    original = gate.Reply(200, {'x-routed-via': secret, 'x-fallback-trail': secret},
                          json.dumps({'model': secret, 'id': secret, 'created': 1,
                                      'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                                      'choices': [{'message': {'role': 'assistant', 'content': secret},
                                                   'finish_reason': secret}]}).encode())
    events = []
    send = Mock(return_value=original)
    observed = harness.observe_transport(send, events)
    body = {'messages': [{'content': secret}]}
    assert observed(route, secret, body) is original
    send.assert_called_once_with(route, secret, body)
    assert events[0]['http_status'] == 200
    assert events[0]['route_matches'] is False
    assert events[0]['fallback_reported'] is True
    assert events[0]['response_shape']['finish_reason'] == 'other'
    assert events[0]['response_shape']['tokens']['total_tokens'] == 3
    assert secret not in json.dumps(events)


@pytest.mark.parametrize('status', [400, 401, 429, 503])
def test_observe_completion_http_without_retry(route, status):
    events = []
    send = Mock(return_value=gate.Reply(status, {}, b'private error body'))
    result = harness.observe_transport(send, events)(route, 'private-key', {})
    assert result.status == status
    assert events == [{'kind': 'completion', 'http_status': status}]
    send.assert_called_once()


def test_observe_transport_bounded_failure(route):
    events = []
    send = Mock(side_effect=ValueError('private-provider-secret'))
    observed = harness.observe_transport(send, events)
    for _ in range(35):
        with pytest.raises(ValueError, match='private-provider-secret'):
            observed(route, 'private-key', None)
    assert len(events) == 32
    assert send.call_count == 35
    assert events[0] == {'kind': 'catalog', 'reason': 'transport-unclassified'}
    assert 'private' not in json.dumps(events)


def test_native_failure_report_includes_agent_and_gateway_reason(route, tmp_path, monkeypatch):
    from tests.portable_host import simulate_linux

    simulate_linux(monkeypatch, harness)
    import os

    from opencode_pipeline.v2_failure_detail import AgentExit

    monkeypatch.setattr(harness, 'Docker', Mock())
    monkeypatch.setattr(harness.prep, 'historical', Mock(return_value=({'scanner_sha256': 'a' * 64}, {}, {})))
    monkeypatch.setattr(harness.prep, 'restore_pinned', Mock(return_value={'ecc': 'e', 'helper': 'h', 'agent': 'a'}))
    monkeypatch.setattr(harness.prep, 'copy_scanner', Mock())
    monkeypatch.setattr(harness, 'scan_archive', Mock(return_value={'status': 'PASS'}))

    def volume(_docker, journal, *_args):
        journal.transition('LOADED')
        return Mock()

    monkeypatch.setattr(harness, 'WorkVolume', volume)
    monkeypatch.setattr(harness, 'relay_start', Mock(return_value=('net', 'relay')))
    monkeypatch.setattr(harness, 'relay_close', Mock())
    ledger = Mock()
    ledger.rows.return_value = [{'event': 'request'}, {'event': 'result', 'status': 'uncertain',
        'transport_diagnostic': {'reason': 'external-live-http', 'private': 'secret-raw'}}]
    monkeypatch.setattr(harness, 'Ledger', Mock(return_value=ledger))
    monkeypatch.setattr(harness, 'build_gateway', Mock())
    failure = AgentExit('agent-cli-exit', 1)
    failure.agent_diagnostic = {'output_received': True, 'categories': ['gateway-transport-uncertain', 'secret-raw']}
    monkeypatch.setattr(harness, 'agent_snapshot', Mock(side_effect=failure))
    old = os.umask(0o022)
    try:
        report = harness.run(route, 'synthetic-fixture-only', tmp_path / 'out', confirmed=True, fixture=True)
    finally:
        os.umask(old)
    assert report['status'] == 'BLOCKED'
    assert report['native_step'] == 'opencode-agent'
    detail = report['failure_detail']
    assert detail['reason'] == 'agent-cli-exit' and detail['exit_code'] == 1
    assert detail['agent']['categories'] == ['gateway-transport-uncertain']
    assert detail['gateway']['transport_errors'] == [{'reason': 'external-live-http'}]
    assert report['upstream_http'] == [{'kind': 'catalog', 'http_status': 200}]
    assert 'secret-raw' not in json.dumps(report)
    assert json.loads((tmp_path / 'out' / 'summary.json').read_text()) == report


@pytest.mark.parametrize('status', [400, 429, 502])
def test_actual_gateway_refusal_retains_upstream_reason_and_no_retry(route, tmp_path, status):
    from opencode_pipeline.v2_budget import Budget, Limits
    from opencode_pipeline.v2_failure_detail import (
        gateway_rows_diagnostic,
        safe_diagnostics,
    )
    from opencode_pipeline.v2_ledger import Ledger
    from opencode_pipeline.v2_real_provider import build_gateway

    budget = Budget(tmp_path / 'budget.db', 'run', Limits(6, 240, 1))
    ledger = Ledger(tmp_path / 'ledger.db', 'run', 'tdd')
    quota = gate.ProbeQuota(tmp_path / 'quota')
    send = transport(route, gate.Reply(status, {}, b'private error body'))
    events = []
    app = build_gateway(budget, ledger, model=route.request_model, token='private-local-token-with-at-least-32-characters',
                        upstream_key='private-upstream-key', readable=frozenset({'canary.txt'}),
                        editable=frozenset({'canary.txt'}), authorized=True,
                        transport=live.native_transport(route, quota, confirmed=True,
                                                        send=harness.observe_transport(send, events)))
    raw = json.dumps({'model': 'developer', 'messages': [], 'stream': True}).encode()
    env = {'PATH_INFO': '/v1/chat/completions', 'REQUEST_METHOD': 'POST',
           'HTTP_AUTHORIZATION': 'Bearer private-local-token-with-at-least-32-characters', 'CONTENT_LENGTH': str(len(raw)),
           'wsgi.input': io.BytesIO(raw)}
    statuses = []
    output = b''.join(app(env, lambda s, h: statuses.append(s)))
    assert statuses == ['502 Bad Gateway'] and b'private' not in output
    assert send.call_count == 2  # one catalog and one completion, no replay
    assert events == [{'kind': 'catalog', 'http_status': 200}, {'kind': 'completion', 'http_status': status}]
    detail = safe_diagnostics({'gateway': gateway_rows_diagnostic(ledger.rows())})
    assert detail['gateway']['transport_errors'] == [{'reason': 'external-live-http'}]
    assert budget.summary()['calls'] == 1 and quota.summary(route)['attempts'] == 1


@pytest.mark.parametrize('path', ['/work/canary.txt', 'canary.txt', './canary.txt',
                                  '/work', '.', '/work/../canary.txt', '/work//canary.txt',
                                  '/home/agent/canary.txt', '/work/other.txt', '../canary.txt'])
@pytest.mark.parametrize('stream', [True, False])
def test_live_canary_exact_path_through_boundary(route, tmp_path, path, stream):
    call = {'id': 'call-path', 'type': 'function', 'function': {'name': 'edit',
        'arguments': json.dumps({'path': path, 'oldString': 'red', 'newString': 'green'})}}
    response = reply(route, choices=[{'index': 0, 'finish_reason': 'tool_calls',
        'message': {'role': 'assistant', 'content': None, 'tool_calls': [call]}}])
    send = transport(route, response)
    quota = gate.ProbeQuota(tmp_path / 'quota')
    post = live.native_transport(route, quota, confirmed=True, send=send, synthetic_canary=True)
    boundary = EditBoundary(frozenset({'canary.txt'}), frozenset({'canary.txt'}))
    tools = [{'type': 'function', 'function': {'name': 'edit', 'parameters': {'type': 'object',
        'properties': {'path': {'type': 'string'}, 'oldString': {'type': 'string'},
                       'newString': {'type': 'string'}}, 'required': ['path', 'oldString', 'newString']}}}]
    body = {'model': route.request_model, 'messages': [], 'stream': stream, 'tools': tools}
    guarded = boundary.wrap(post)
    if path in ('/work/canary.txt', 'canary.txt', './canary.txt'):
        result, close = guarded(body, 'private-key', 20)
        try:
            raw = b''.join(result.iter_content(1024))
            assert b'/work/canary.txt' in raw
        finally:
            close()
    else:
        with pytest.raises(ValueError, match='real-provider-path'):
            guarded(body, 'private-key', 20)
    assert send.call_count == 2
    assert quota.summary(route)['attempts'] == 1
    upstream = send.call_args.args[2]['tools'][0]['function']['parameters']['properties']['path']
    assert upstream['enum'] == ['/work/canary.txt']
    assert 'enum' not in tools[0]['function']['parameters']['properties']['path']


def test_canary_scope_does_not_relax_normal_boundary(route, tmp_path):
    call = {'id': 'call-path', 'type': 'function', 'function': {'name': 'edit',
        'arguments': json.dumps({'path': 'canary.txt', 'oldString': 'red', 'newString': 'green'})}}
    response = reply(route, choices=[{'index': 0, 'finish_reason': 'tool_calls',
        'message': {'role': 'assistant', 'content': None, 'tool_calls': [call]}}])
    post = live.native_transport(route, gate.ProbeQuota(tmp_path / 'quota'), confirmed=True,
                                 send=transport(route, response))
    boundary = EditBoundary(frozenset({'canary.txt'}), frozenset({'canary.txt'}))
    with pytest.raises(ValueError, match='real-provider-path'):
        boundary.wrap(post)({'model': route.request_model, 'messages': [], 'stream': True,
                             'tools': [{'type': 'function', 'function': {'name': 'edit'}}]}, 'private-key', 20)


def test_canary_path_classification_does_not_publish_values():
    calls = [{'function': {'name': 'edit', 'arguments': json.dumps({'path': path})}}
             for path in ('/work/canary.txt', './canary.txt', '/private/secret-value', 'secret-value', None)]
    calls.append({'function': {'name': 'secret-value', 'arguments': 'secret-value'}})
    classes = harness.tool_path_classes(calls)
    assert classes == ['canonical-canary', 'relative-canary', 'other-absolute',
                       'other-relative', 'missing-or-invalid', 'other-tool']
    assert 'secret-value' not in json.dumps(classes)


def test_canary_scope_rejects_unknown_schema_before_inference(route, tmp_path):
    send = Mock()
    post = live.native_transport(route, gate.ProbeQuota(tmp_path / 'quota'), confirmed=True,
                                 send=send, synthetic_canary=True)
    with pytest.raises(ValueError, match='external-live-tool-shape'):
        post({'model': route.request_model, 'tools': [{'function': {'name': 'edit'}}]}, 'private-key', 20)
    send.assert_not_called()


@pytest.mark.parametrize('model', sorted(gate.BOOTSTRAP_MODELS))
@pytest.mark.parametrize('finish,accepted', [('stop', True), ('length', False)])
def test_groq_native_generation_budget(tmp_path, model, finish, accepted):
    route = gate.Route('freellmapi', 'groq', model, model, 3001, True)
    response = reply(route, choices=[{'index': 0, 'finish_reason': finish,
        'message': {'role': 'assistant', 'content': 'OK'}}],
        usage={'prompt_tokens': 1508, 'completion_tokens': 2048, 'total_tokens': 3556})
    send = transport(route, response)
    quota = gate.ProbeQuota(tmp_path / 'quota')
    post = live.native_transport(route, quota, confirmed=True, send=send)
    if accepted:
        post({'model': route.model}, 'private-key', 20)
    else:
        with pytest.raises(ValueError, match='external-live-choice'):
            post({'model': route.model}, 'private-key', 20)
    assert send.call_args.args[2]['max_tokens'] == 4096
    with sqlite3.connect(quota.path) as db:
        assert db.execute('SELECT status FROM attempts').fetchone() == (
            'SYNTHETIC_PASS' if accepted else 'REFUSED',)


@pytest.mark.parametrize('model,role', [('openai/gpt-oss-20b', 'orchestrator'),
                                       ('openai/gpt-oss-120b', 'auditor')])
@pytest.mark.parametrize('scenario', ['initial-read', 'missing-read', 'wrong-tool', 'mixed-tools', 'title', 'after-read'])
def test_staged_read_only_first_tool(tmp_path, scenario, model, role):
    route = gate.Route('freellmapi', 'groq', model, model, 3001, True)
    body = {'model': model, 'messages': [{'role': 'user', 'content': 'Read the file'}]}
    if scenario != 'title':
        body['tools'] = [{'type': 'function', 'function': {'name': 'read', 'parameters': {
            'type': 'object', 'properties': {'path': {'type': 'string'}}}}}]
    if scenario == 'after-read':
        body['messages'].append({'role': 'tool', 'content': 'file data', 'tool_call_id': 'read-1'})
    response = reply(route)
    if scenario in ('initial-read', 'wrong-tool', 'mixed-tools'):
        calls = [{'id': 'read-1', 'type': 'function', 'function': {'name': 'read',
                  'arguments': '{"path":"/work/canary.txt"}'}}]
        wrong = {'id': 'wrong-1', 'type': 'function', 'function': {'name': 'edit',
                 'arguments': '{"path":"/work/canary.txt"}'}}
        if scenario == 'wrong-tool':
            calls = [wrong]
        elif scenario == 'mixed-tools':
            calls.append(wrong)
        response = reply(route, choices=[{'index': 0, 'finish_reason': 'tool_calls', 'message': {
            'role': 'assistant', 'content': None, 'tool_calls': calls}}])
    send = transport(route, response)
    quota = gate.ProbeQuota(tmp_path / 'quota')
    run_id = 'a' * 24
    quota.start_native_run(run_id, route, role)
    post = live.native_transport(route, quota, confirmed=True, send=send, synthetic_canary=True,
                                 run_id=run_id, role=role, require_initial_read=True)
    if scenario in ('missing-read', 'wrong-tool', 'mixed-tools'):
        with pytest.raises(ValueError, match='external-live-required-read'):
            post(body, 'private-key', 20)
    else:
        post(body, 'private-key', 20)
    outbound = send.call_args.args[2]
    if scenario not in ('title', 'after-read'):
        assert outbound['tool_choice'] == 'auto'
        assert [t['function']['name'] for t in outbound['tools']] == ['read']
    else:
        assert 'tool_choice' not in outbound
        assert outbound['messages'] == body['messages']
    assert quota.summary(route)['attempts'] == 1


@pytest.mark.parametrize('content', ['Original stage task', [{'type': 'text', 'text': 'Original stage task'}]])
def test_staged_read_first_phase_cue_preserves_original_request(tmp_path, content):
    route = gate.Route('freellmapi', 'groq', 'openai/gpt-oss-20b', 'openai/gpt-oss-20b', 3001, True)
    body = {'model': route.model, 'messages': [{'role': 'system', 'content': 'Read-only'},
            {'role': 'user', 'content': content}], 'tools': [{'type': 'function', 'function': {
                'name': 'read', 'parameters': {'type': 'object', 'properties': {'path': {'type': 'string'}}}}}]}
    original = json.dumps(body, sort_keys=True)
    call = {'id': 'read-1', 'type': 'function', 'function': {'name': 'read',
            'arguments': '{"path":"/work/canary.txt"}'}}
    response = reply(route, choices=[{'index': 0, 'finish_reason': 'tool_calls', 'message': {
        'role': 'assistant', 'content': None, 'tool_calls': [call]}}])
    send = transport(route, response)
    quota = gate.ProbeQuota(tmp_path / 'quota')
    rid = 'a' * 24
    quota.start_native_run(rid, route, 'orchestrator')
    post = live.native_transport(route, quota, confirmed=True, send=send, synthetic_canary=True,
                                 run_id=rid, role='orchestrator', require_initial_read=True)
    post(body, 'private-key', 20)
    messages = send.call_args.args[2]['messages']
    assert messages[0] == body['messages'][0]
    assert len(messages) == 2
    outgoing = messages[1]['content']
    text = outgoing if isinstance(outgoing, str) else outgoing[-1]['text']
    assert 'Call read' in text and 'Do not answer in text' in text
    assert 'Original stage task' in json.dumps(outgoing)
    assert json.dumps(body, sort_keys=True) == original
    assert quota.summary(route)['attempts'] == 1


def test_http_400_public_diagnostic_contains_no_payload(route):
    events = []
    send = Mock(return_value=gate.Reply(400, {}, b'', error_class='tool_use_failed'))
    observed = harness.observe_transport(send, events)
    result = observed(route, 'private-key', {'model': route.model, 'messages': [
        {'role': 'user', 'content': 'private-prompt'}], 'tool_choice': {'type': 'function',
        'function': {'name': 'private-tool'}}, 'tools': [{}], 'max_tokens': 4096})
    assert result.status == 400
    assert events == [{'kind': 'completion', 'http_status': 400, 'error_class': 'tool_use_failed',
                       'request_shape': {'tool_choice': 'named', 'tool_count': 1, 'max_tokens': 4096}}]
    assert 'private' not in json.dumps(events)
    send.assert_called_once()


@pytest.mark.parametrize('role,model,expected', [
    ('developer', 'openai/gpt-oss-20b', ('text', 'read', 'read-history', 'edit')),
    ('auditor', 'openai/gpt-oss-120b', ('text', 'read', 'read-history')),
])
@pytest.mark.parametrize('fault', [None, 'http400', 'wrong-path', 'no-tool', 'wrong-tool', 'bad-history', 'bad-schema',
                                   'zero-usage', 'bad-index', 'bad-type', 'bad-id', 'extra-argument', 'null-range'])
@pytest.mark.parametrize('paced', [False, True])
def test_provider_preflight_wire(tmp_path, role, model, expected, fault, paced):
    from opencode_pipeline.v2_provider_preflight import run_probes

    route = gate.Route('freellmapi', 'groq', model, model, 3001, True)
    quota = gate.ProbeQuota(tmp_path / 'quota')
    sent = []

    def send(selected, key, body):
        assert selected == route and key == 'private-key'
        if body is None:
            return gate.Reply(200, {}, json.dumps({'data': [{'id': 'group', 'execution_status': 'ready',
                'available': True, 'owned_by': 'freellmapi'}]}).encode())
        step = expected[len(sent)]
        sent.append(body)
        assert body['max_tokens'] == live.GROQ_NATIVE_OUTPUT and body['stream'] is False
        if step == 'read' and fault == 'http400':
            return gate.Reply(400, {}, b'', error_class='unknown')
        if step in ('read', 'edit'):
            assert body['tool_choice'] == 'auto'
            assert [t['function']['name'] for t in body['tools']] == [step]
            args = {'path': '/work/canary.txt'}
            if step == 'edit':
                args.update(oldString='red', newString='green')
            if step == 'read' and fault == 'wrong-path':
                args['path'] = '/work/private'
            if step == 'read' and fault == 'extra-argument':
                args['secret-private-field'] = 'secret-private-value'
            if step == 'read' and fault == 'null-range':
                args['offset'] = None
            fn = {'name': 'edit' if step == 'read' and fault == 'wrong-tool' else step,
                  'arguments': json.dumps(args)}
            if step == 'read' and fault == 'bad-schema':
                fn = None
            if step != 'read' or fault != 'no-tool':
                return reply(route, choices=[{'index': 1 if step == 'read' and fault == 'bad-index' else 0,
                    'finish_reason': 'tool_calls', 'message': {
                        'role': 'assistant', 'content': None, 'tool_calls': [{
                            'id': '' if step == 'read' and fault == 'bad-id' else 'probe-call',
                            'type': 'secret-private-type' if step == 'read' and fault == 'bad-type' else 'function',
                            'function': fn}]}}],
                    **({'usage': dict.fromkeys(('prompt_tokens', 'completion_tokens', 'total_tokens'), 0)}
                       if step == 'read' and fault in ('zero-usage', 'bad-index', 'bad-type', 'bad-id',
                                                       'extra-argument', 'null-range') else {}))
        if step == 'read-history':
            assert body['messages'][2] == {'role': 'tool', 'tool_call_id': 'probe-call', 'content': 'GATEWAY_OK'}
        return reply(route, choices=[{'index': 0, 'finish_reason': 'stop', 'message': {
            'role': 'assistant', 'content': 'secret-invalid' if step == 'read-history' and fault == 'bad-history'
            else 'GATEWAY_OK'}}])

    events = []
    clock = PaceClock()
    pacer = live.GroqPacer(quota.path, clock=clock.now, sleep=clock.sleep) if paced else None
    report = run_probes(route, 'private-key', quota, role=role, confirmed=True,
                        send=harness.observe_transport(send, events), pacer=pacer)
    if paced:
        with sqlite3.connect(quota.path) as db:
            assert db.execute('SELECT COUNT(*) FROM groq_pacing WHERE finished IS NOT NULL').fetchone() == (len(sent),)
        assert clock.waits
    if fault in ('zero-usage', 'bad-index', 'bad-type', 'bad-id', 'extra-argument', 'null-range'):
        observed = events[3]
        assert observed['http_status'] == 200 and observed['route_matches'] is True
        shape = observed['response_shape']
        assert shape['finish_reason'] == 'tool_calls' and shape['tool_calls_present'] is True
        assert shape['tool_path_classes'] == ['canonical-canary']
        assert shape['tokens'] == dict.fromkeys(('prompt_tokens', 'completion_tokens', 'total_tokens'), 0)
    if fault in (None, 'zero-usage'):
        assert report['status'] == 'PASS_SYNTHETIC_WIRE'
        assert report['failed_check'] is None
        assert report['steps'] == dict.fromkeys(expected, 'PASS')
        assert report['client_calls'] == len(expected)
    else:
        assert report['status'] == 'BLOCKED'
        assert report['failed_step'] == ('read-history' if fault == 'bad-history' else 'read')
        assert len(sent) == (3 if fault == 'bad-history' else 2)
        assert report['failed_check'] == {
            'http400': 'external-live-http', 'wrong-path': 'real-provider-path',
            'no-tool': 'provider-preflight-call-count', 'wrong-tool': 'provider-preflight-tool-name',
            'bad-history': 'provider-preflight-text', 'bad-schema': 'provider-preflight-function',
            'bad-index': 'external-live-choice-index', 'bad-type': 'provider-preflight-tool-type',
            'bad-id': 'provider-preflight-tool-id', 'extra-argument': 'real-provider-read-arguments',
            'null-range': 'real-provider-read-range',
        }[fault]
    assert report['steps_started'] == len(sent)
    assert 'secret-private' not in json.dumps(report)
    assert quota.summary(route)['attempts'] == len(sent)
    assert report['live_admission'] is False and report['production_ready'] is False
    assert 'private-key' not in json.dumps(report) and 'secret-invalid' not in json.dumps(report)


def test_provider_preflight_denies_non_bootstrap_or_unconfirmed(tmp_path):
    from opencode_pipeline.v2_provider_preflight import run_probes

    send = Mock()
    quota = gate.ProbeQuota(tmp_path / 'quota')
    model = 'openai/gpt-oss-20b'
    for route, confirmed in [(gate.Route('freellmapi', 'groq', model, model, 3001), True),
                             (gate.Route('freellmapi', 'groq', model, model, 3001, True), False)]:
        with pytest.raises(ValueError, match='provider-preflight-route'):
            run_probes(route, 'private-key', quota, role='developer', confirmed=confirmed, send=send)
    send.assert_not_called()


@pytest.mark.parametrize('exc,expected', [
    (ValueError('private-key'), 'provider-preflight-unclassified'),
    (KeyError('private-key'), 'provider-preflight-missing-field'),
    (TypeError('private-key'), 'provider-preflight-invalid-type'),
    (TimeoutError('private-key'), 'provider-preflight-timeout'),
    (OSError('private-key'), 'provider-preflight-io'),
    (RuntimeError('private-key'), 'provider-preflight-unclassified'),
])
def test_provider_preflight_never_publishes_unknown_errors(exc, expected):
    from opencode_pipeline.v2_provider_preflight import failure_check

    assert failure_check(exc) == expected


@pytest.mark.parametrize('phase', ['initial', 'read', 'edit'])
@pytest.mark.parametrize('content', ['ECC original task', [{'type': 'text', 'text': 'ECC original task'}]])
def test_developer_phase_cue_exact_path_and_original_transcript(tmp_path, phase, content):
    route = gate.Route('freellmapi', 'groq', 'openai/gpt-oss-20b', 'openai/gpt-oss-20b', 3001, True)
    tools = [{'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object',
              'properties': {'path': {'type': 'string'}}}}} for name in ('read', 'edit')]
    messages = [{'role': 'system', 'content': 'Native ECC'}, {'role': 'user', 'content': content}]
    for name in (() if phase == 'initial' else ('read',) if phase == 'read' else ('read', 'edit')):
        messages.extend([{'role': 'assistant', 'content': None, 'tool_calls': [{'id': name + '-1',
            'type': 'function', 'function': {'name': name, 'arguments': '{"path":"/work/canary.txt"}'}}]},
            {'role': 'tool', 'tool_call_id': name + '-1', 'content': 'Actual tool result'}])
    body = {'model': route.model, 'messages': messages, 'tools': tools}
    original = json.dumps(body, sort_keys=True)
    send = transport(route, reply(route))
    quota = gate.ProbeQuota(tmp_path / 'quota')
    rid = 'a' * 24
    quota.start_native_run(rid, route, 'developer')
    post = live.native_transport(route, quota, confirmed=True, send=send, synthetic_canary=True,
                                 run_id=rid, role='developer', guide_edit=True)
    post(body, 'private-key', 20)
    sent = send.call_args.args[2]
    outgoing = sent['messages'][1]['content']
    text = outgoing if isinstance(outgoing, str) else outgoing[-1]['text']
    expected = {'initial': 'First call read on /work/canary.txt',
                'read': 'Now call edit on /work/canary.txt',
                'edit': 'If the edit succeeded, finish'}
    assert expected[phase] in text
    assert 'No other file' in text
    assert 'ECC original task' in json.dumps(outgoing)
    assert sent['messages'][0] == messages[0] and sent['messages'][2:] == messages[2:]
    assert [t['function']['name'] for t in sent['tools']] == ['read', 'edit']
    assert all(t['function']['parameters']['properties']['path']['enum'] == ['/work/canary.txt']
               for t in sent['tools'])
    assert json.dumps(body, sort_keys=True) == original
    assert quota.summary(route)['attempts'] == 1


def test_developer_phase_cue_not_enabled_outside_scoped_groq(route, tmp_path):
    with pytest.raises(ValueError, match='external-live-route'):
        live.native_transport(route, gate.ProbeQuota(tmp_path / 'quota'), confirmed=True,
                              synthetic_canary=True, role='developer', guide_edit=True)


def test_developer_phase_cue_leaves_title_request_unchanged(tmp_path):
    route = gate.Route('freellmapi', 'groq', 'openai/gpt-oss-20b', 'openai/gpt-oss-20b', 3001, True)
    body = {'model': route.model, 'messages': [{'role': 'user', 'content': 'Title'}]}
    quota = gate.ProbeQuota(tmp_path / 'quota')
    rid = 'a' * 24
    quota.start_native_run(rid, route, 'developer')
    send = transport(route, reply(route))
    live.native_transport(route, quota, confirmed=True, send=send, synthetic_canary=True,
                          run_id=rid, role='developer', guide_edit=True)(body, 'private-key', 20)
    assert send.call_args.args[2]['messages'] == body['messages']


@pytest.mark.parametrize('path', ['/work/canary.txt', '/work/src/canary.txt', '/home/agent/canary.txt',
                                  '/work/../canary.txt', '/work/tests/test_canary.py'])
def test_guided_edit_still_rejects_other_absolute_paths(tmp_path, path):
    route = gate.Route('freellmapi', 'groq', 'openai/gpt-oss-20b', 'openai/gpt-oss-20b', 3001, True)
    read_call = {'id': 'read-1', 'type': 'function', 'function': {'name': 'read',
                 'arguments': '{"path":"/work/canary.txt"}'}}
    edit_call = {'id': 'edit-1', 'type': 'function', 'function': {'name': 'edit',
                 'arguments': json.dumps({'path': path, 'oldString': 'zero', 'newString': 'abs-double'})}}
    response = reply(route, choices=[{'index': 0, 'finish_reason': 'tool_calls',
                     'message': {'role': 'assistant', 'content': None, 'tool_calls': [edit_call]}}])
    send = transport(route, response)
    quota = gate.ProbeQuota(tmp_path / 'quota')
    rid = 'a' * 24
    quota.start_native_run(rid, route, 'developer')
    post = live.native_transport(route, quota, confirmed=True, send=send, synthetic_canary=True,
                                 run_id=rid, role='developer', guide_edit=True)
    boundary = EditBoundary(frozenset({'canary.txt'}), frozenset({'canary.txt'}))
    body = {'model': route.model, 'messages': [{'role': 'user', 'content': 'Implement'},
            {'role': 'assistant', 'content': None, 'tool_calls': [read_call]},
            {'role': 'tool', 'tool_call_id': 'read-1', 'content': 'implementation=zero;test=2:4'}],
            'tools': [{'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object',
                       'properties': {'path': {'type': 'string'}}}}} for name in ('read', 'edit')]}
    guarded = boundary.wrap(post)
    if path == '/work/canary.txt':
        result, close = guarded(body, 'private-key', 20)
        close()
        assert b'/work/canary.txt' in result.raw
    else:
        with pytest.raises(ValueError, match='real-provider-path'):
            guarded(body, 'private-key', 20)
    assert send.call_count == 2
    assert 'Now call edit on /work/canary.txt' in send.call_args.args[2]['messages'][0]['content']
    assert quota.summary(route)['attempts'] == 1


def test_developer_phase_ignores_unmatched_tool_result():
    body = {'messages': [{'role': 'user', 'content': 'Implement'},
            {'role': 'tool', 'tool_call_id': 'unknown', 'content': 'Not correlated'}]}
    live.cue_developer_phase(body)
    assert 'First call read on /work/canary.txt' in body['messages'][0]['content']


class PaceClock:
    def __init__(self):
        self.value = 1000.0
        self.waits = []

    def now(self):
        return self.value

    def sleep(self, delay):
        assert delay > 0
        self.waits.append(delay)
        self.value += delay


def test_groq_pace_shared_across_preflight_and_native(tmp_path):
    clock = PaceClock()
    quota = gate.ProbeQuota(tmp_path / 'pace')
    first = live.GroqPacer(quota.path, clock=clock.now, sleep=clock.sleep)
    second = live.GroqPacer(quota.path, clock=clock.now, sleep=clock.sleep)
    first.acquire('one', 5000, 120)
    first.finish('one', 3000)
    second.acquire('two', 5000, 120)
    assert clock.waits == [live.GROQ_WINDOW]
    second.finish('two', 200)
    first.acquire('three', 5000, 120)
    assert clock.waits[-1] == live.GROQ_MIN_GAP
    first.finish('three', 200)


def test_groq_pace_refuses_pending_or_insufficient_deadline(tmp_path):
    clock = PaceClock()
    quota = gate.ProbeQuota(tmp_path / 'pace')
    pace = live.GroqPacer(quota.path, clock=clock.now, sleep=clock.sleep)
    pace.acquire('one', 5000, 120)
    with pytest.raises(ValueError, match='groq-pacing-active'):
        pace.acquire('two', 5000, 120)
    pace.finish('one', None)
    with pytest.raises(ValueError, match='groq-pacing-deadline'):
        pace.acquire('two', 5000, 1)
    assert not clock.waits


def test_groq_pace_preserves_uncertain_usage_and_cooldown(tmp_path):
    clock = PaceClock()
    quota = gate.ProbeQuota(tmp_path / 'pace')
    pace = live.GroqPacer(quota.path, clock=clock.now, sleep=clock.sleep)
    pace.acquire('one', 5000, 120)
    pace.finish('one', 0, retry_after=90)
    with pytest.raises(ValueError, match='groq-pacing-deadline'):
        pace.acquire('two', 100, 30)
    clock.value += 90
    pace.acquire('two', 100, 120)
    pace.finish('two', 100)
    assert not clock.waits


def test_paced_native_429_is_counted_without_retry(tmp_path):
    clock = PaceClock()
    quota = gate.ProbeQuota(tmp_path / 'pace')
    route = gate.Route('freellmapi', 'groq', 'openai/gpt-oss-20b', 'openai/gpt-oss-20b', 3001, True)
    pacer = live.GroqPacer(quota.path, clock=clock.now, sleep=clock.sleep)
    send = transport(route, gate.Reply(429, {'retry-after': '75'}, b''))
    post = live.native_transport(route, quota, confirmed=True, send=send, pacer=pacer)
    with pytest.raises(ValueError, match='external-live-http'):
        post({'model': route.model}, 'private-key', 180)
    assert send.call_count == 2
    assert quota.summary(route)['attempts'] == 1
    with sqlite3.connect(quota.path) as db:
        assert db.execute('SELECT status,http FROM attempts').fetchone() == ('REFUSED', 429)
        assert db.execute('SELECT blocked_until FROM groq_pacing').fetchone() == (1075.0,)


@pytest.mark.parametrize('value,expected', [('60', 60), ('0', 0), ('999999', None), ('secret', None), ('1.5', None)])
def test_retry_after_seconds_is_bounded(value, expected):
    assert gate.retry_after_seconds(value) == expected


def test_groq_pacing_long_campaign_stays_within_rolling_limits(tmp_path):
    clock = PaceClock()
    quota = gate.ProbeQuota(tmp_path / 'pace')
    calls = []
    for i in range(36):
        # Each sidecar reopens the same host ledger. Model switching does not
        # reset the minute window. Test the two-model seven-stage workload.
        pacer = live.GroqPacer(quota.path, clock=clock.now, sleep=clock.sleep)
        charge = 5000 if i >= 7 else 4200
        used = 2000 if i >= 7 else 200
        pacer.acquire(str(i), charge, 120)
        recent = [row for row in calls if row[0] > clock.value - live.GROQ_WINDOW]
        assert len(recent) < live.GROQ_LOCAL_RPM
        assert sum(row[1] for row in recent) + charge <= live.GROQ_LOCAL_TPM
        if calls:
            assert clock.value - calls[-1][0] >= live.GROQ_MIN_GAP
        pacer.finish(str(i), used)
        calls.append((clock.value, used))
    assert len(calls) == 36
    assert clock.waits


def test_observed_429_reports_only_safe_retry_after(route):
    events = []
    response = gate.Reply(429, {'retry-after': '75', 'private': 'secret'}, b'private body')
    send = Mock(return_value=response)
    assert harness.observe_transport(send, events)(route, 'private-key', {}) is response
    assert events == [{'kind': 'completion', 'http_status': 429, 'retry_after_seconds': 75}]
    send.assert_called_once()


def test_pacer_does_not_enable_other_routes(route, tmp_path):
    quota = gate.ProbeQuota(tmp_path / 'pace')
    with pytest.raises(ValueError, match='external-live-route'):
        live.native_transport(route, quota, confirmed=True, pacer=live.GroqPacer(quota.path))
