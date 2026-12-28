"""Gateway qualification uses synthetic data, never a live AI or Docker."""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from opencode_pipeline import v2_direct_provider as direct
from opencode_pipeline import v2_external_gateway as gateway


@pytest.fixture
def route():
    return gateway.Route('freellmapi', 'groq', 'openai/gpt-oss-120b', 'openai/gpt-oss-120b', 3001)


def response(route, *, headers=None, **changes):
    body = {'model': route.model, 'choices': [{'message': {'content': 'GATEWAY_OK'}}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 3, 'total_tokens': 13}}
    body.update(changes)
    return gateway.Reply(200, {'x-routed-via': route.identity} if headers is None else headers, json.dumps(body).encode())


def transport(route, reply, *, rows=None):
    if rows is None:
        rows = [{'id': route.request_model}]
    return Mock(side_effect=[gateway.Reply(200, {}, json.dumps({'data': rows}).encode()), reply])


def test_catalog_only(route):
    send = transport(route, None)
    result = gateway.catalog(route, 'fixture', transport=send)
    assert result['status'] == 'LISTED' and not result['free_proven']
    assert result['inference_calls'] == 0
    send.assert_called_once_with(route, 'fixture', None)


@pytest.mark.parametrize('model', ['auto', 'auto/fast', 'fusion', 'combo/anything', '../test', 'a/..', 'a b'])
def test_model_aliases_and_paths_refused(model):
    with pytest.raises(ValueError):
        gateway.Route('freellmapi', 'groq', model, model, 3001)


@pytest.mark.parametrize('provider', ['freellmapi', 'omniroute', 'auto', 'a/b', 'user@host'])
def test_provider_refused(provider):
    with pytest.raises(ValueError):
        gateway.Route('freellmapi', provider, 'model', 'model', 3001)


def test_omniroute_requires_exact_pin():
    with pytest.raises(ValueError, match='pin'):
        gateway.Route('omniroute', 'groq', 'model', 'other/model', 20128)


def test_no_implicit_live_permission(route, tmp_path):
    send = Mock()
    with pytest.raises(ValueError, match='confirmation'):
        gateway.probe(route, 'fixture', gateway.ProbeQuota(tmp_path / 'private'), transport=send)
    send.assert_not_called()


@pytest.mark.parametrize('rows', [[], [{'id': 'other'}], [{'id': 'openai/gpt-oss-120b'}] * 2])
def test_model_not_listed_no_inference(route, tmp_path, rows):
    send = transport(route, None, rows=rows)
    with pytest.raises(ValueError, match='unavailable'):
        gateway.probe(route, 'fixture', gateway.ProbeQuota(tmp_path / 'private'),
                      operator_confirmed=True, transport=send)
    assert send.call_count == 1


def test_pass_is_not_live_admission(route, tmp_path):
    send = transport(route, response(route))
    report = gateway.probe(route, 'fixture', gateway.ProbeQuota(tmp_path / 'private'),
                           operator_confirmed=True, transport=send)
    assert report['status'] == 'SYNTHETIC_PASS'
    assert report['identity'] == 'GATEWAY_REPORTED_MATCH'
    assert not report['live_admission'] and not report['free_proven'] and not report['upstream_attempts_proven']
    assert report['usage']['total_tokens'] == 13 and report['local_daily_remaining'] == 2
    assert send.call_count == 2
    assert send.call_args.args[2] == route.body(tools=False)
    assert 'fixture' not in json.dumps(report)
    with sqlite3.connect(tmp_path / 'private' / 'gateway-quota.sqlite3') as db:
        row = db.execute('SELECT status, http, tokens FROM attempts WHERE id=?', (report['attempt_id'],)).fetchone()
    assert row == ('SYNTHETIC_PASS', 200, 13)


@pytest.mark.parametrize('headers', [{}, {'x-routed-via': 'other/model'}, {'x-routed-via': 'cache'},
    {'x-routed-via': 'groq/openai/gpt-oss-120b', 'x-fallback-attempts': '2'},
    {'x-routed-via': 'groq/openai/gpt-oss-120b', 'x-fallback-trail': 'failed'}])
def test_fallback_or_missing_identity_refused(route, tmp_path, headers):
    send = transport(route, response(route, headers=headers))
    result = gateway.probe(route, 'fixture', gateway.ProbeQuota(tmp_path / 'private'),
                           operator_confirmed=True, transport=send)
    assert result['status'] == 'REFUSED' and not result['live_admission']
    assert send.call_count == 2


@pytest.mark.parametrize('changes', [{'model': 'other'}, {'usage': None},
    {'usage': {'prompt_tokens': 1, 'completion_tokens': True, 'total_tokens': 2}},
    {'usage': {'prompt_tokens': 1, 'completion_tokens': None, 'total_tokens': 2}},
    {'usage': {'prompt_tokens': 1, 'completion_tokens': 1}},
    {'usage': {'prompt_tokens': 1.0, 'completion_tokens': 1, 'total_tokens': 2}},
    {'usage': {'prompt_tokens': -1, 'completion_tokens': 2, 'total_tokens': 1}},
    {'usage': {'prompt_tokens': 1, 'completion_tokens': 257, 'total_tokens': 258}},
    {'usage': {'prompt_tokens': 2048, 'completion_tokens': 1, 'total_tokens': 2049}},
    {'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 9}},
    {'choices': []}, {'choices': [{'message': {'content': 'secret-raw-response'}}]}])
def test_bad_response_refused_without_raw_data(route, tmp_path, changes):
    result = gateway.probe(route, 'fixture', gateway.ProbeQuota(tmp_path / 'private'),
                           operator_confirmed=True, transport=transport(route, response(route, **changes)))
    assert result['status'] == 'REFUSED' and 'secret-raw-response' not in json.dumps(result)


def test_tool_call_not_executed(route, tmp_path):
    choices = [{'message': {'tool_calls': [{'type': 'function', 'function': {
        'name': 'canary', 'arguments': '{"value":"GATEWAY_OK"}'}}]}}]
    send = transport(route, response(route, choices=choices))
    result = gateway.probe(route, 'fixture', gateway.ProbeQuota(tmp_path / 'private'),
                           operator_confirmed=True, tools=True, transport=send)
    assert result['status'] == 'SYNTHETIC_PASS'
    assert send.call_count == 2 and send.call_args.args[2]['tools'][0]['function']['name'] == 'canary'


def test_omniroute_no_false_provider_proof(tmp_path):
    route = gateway.Route('omniroute', 'groq', 'model', 'groq/model', 20128)
    result = gateway.probe(route, 'fixture', gateway.ProbeQuota(tmp_path / 'private'),
                           operator_confirmed=True, transport=transport(route, response(route, headers={})))
    assert route.headers()['x-omniroute-provider'] == 'groq'
    assert result['status'] == 'INCONCLUSIVE' and result['identity'] == 'UPSTREAM_NOT_PROVEN'


def test_quota_concurrent_durable_shared_provider(route, tmp_path):
    directory = tmp_path / 'private'
    quota = gateway.ProbeQuota(directory)

    def reserve(_):
        try:
            return quota.reserve(route).remaining
        except ValueError:
            return -1

    with ThreadPoolExecutor(max_workers=5) as pool:
        assert sorted(pool.map(reserve, range(5))) == [-1, -1, 0, 1, 2]
    alternate = gateway.Route('freellmapi', 'groq', 'other', 'other', 3001)
    with pytest.raises(ValueError, match='exhausted'):
        gateway.ProbeQuota(directory).reserve(alternate)
    other_gateway = gateway.Route('omniroute', 'groq', 'other', 'groq/other', 20128)
    with pytest.raises(ValueError, match='exhausted'):
        gateway.ProbeQuota(directory).reserve(other_gateway)
    assert gateway.ProbeQuota(directory, day=lambda: '2099-01-01').reserve(alternate).remaining == 2


def test_failure_consumes_reservation(route, tmp_path):
    quota = gateway.ProbeQuota(tmp_path / 'private')
    for remaining in (2, 1, 0):
        result = gateway.probe(route, 'fixture', quota, operator_confirmed=True,
                               transport=transport(route, gateway.Reply(429, {}, b'')))
        assert result['status'] == 'REFUSED' and result['local_daily_remaining'] == remaining
    send = transport(route, response(route))
    with pytest.raises(ValueError, match='exhausted'):
        gateway.probe(route, 'fixture', quota, operator_confirmed=True, transport=send)
    assert send.call_count == 1


@pytest.mark.parametrize('name', ['freellmapi', 'omniroute', 'FreeLLMAPI'])
def test_pipeline_refuses_external_gateways(name):
    assert gateway.external_model(name + '/model')
    with pytest.raises(ValueError, match='not-qualified'):
        direct.validate_config({'provider': name, 'base_url': 'https://api.example.com/v1',
                                'proxy_image': 'sha256:' + 'a' * 64})
    assert not gateway.external_model('opencode/big-pickle')


def test_transport_is_loopback_no_redirect(route, monkeypatch):
    connection = Mock()
    http = Mock(return_value=connection)
    monkeypatch.setattr(gateway.http.client, 'HTTPConnection', http)
    incoming = Mock(status=302)
    from contextlib import nullcontext
    connection.getresponse.return_value = nullcontext(incoming)
    reply = gateway.request(route, 'fixture', route.body(tools=False))
    http.assert_called_once_with('127.0.0.1', 3001, timeout=gateway.TIMEOUT)
    assert reply.status == 302 and reply.raw == b''
    assert connection.request.call_count == 1
    assert connection.request.call_args.args == ('POST', '/v1/chat/completions')
    connection.close.assert_called_once()


@pytest.mark.parametrize('payload,expected', [
    (b'{"error":{"code":"tool_use_failed","message":"secret detail","failed_generation":"secret"}}', 'tool_use_failed'),
    (b'{"error":{"code":"invalid_request_error","param":"tool_choice","message":"secret"}}', 'invalid-tool_choice'),
    (b'{"error":{"code":"secret-unknown","message":"secret"}}', 'unknown'),
    (b'{"error":{"code":"provider_rejected_request","message":"secret"}}', 'provider_rejected_request'),
    (b'{"error":{"type":"invalid_request_error","message":"Invalid request: messages.1.content: secret"}}', 'invalid-messages'),
    (b'{"error":{"type":"invalid_request_error","message":"Invalid request: tools.0.function: secret"}}', 'invalid-tools'),
    (b'{"error":{"type":"invalid_request_error","message":"Invalid request: secret: secret"}}', 'invalid_request_error'),
    (b'{"error":{"type":"secret","message":"Invalid request: tools: secret"}}', 'unknown'),
    (b'not-json-secret', 'unknown'),
    (b'{"error":{"param":[],"code":{}}}', 'unknown'),
    (b'x' * 16385, 'unknown'),
])
def test_groq_bad_request_only_exposes_bounded_class(monkeypatch, payload, expected):
    from contextlib import nullcontext

    route = gateway.Route('freellmapi', 'groq', 'openai/gpt-oss-20b', 'openai/gpt-oss-20b', 3001, True)
    incoming = Mock(status=400)
    incoming.getheader.return_value = 'identity'
    incoming.read1.side_effect = [payload, b'']
    connection = Mock()
    connection.getresponse.return_value = nullcontext(incoming)
    monkeypatch.setattr(gateway.http.client, 'HTTPConnection', Mock(return_value=connection))
    result = gateway.request(route, 'private-key', route.body(tools=True))
    assert result.status == 400 and result.raw == b'' and result.headers == {}
    assert result.error_class == expected
    assert 'secret' not in repr(result)
    assert connection.request.call_count == 1
    connection.close.assert_called_once()


@pytest.mark.parametrize('headers,expected', [
    ([('Retry-After', '75'), ('X-Private', 'secret')], {'retry-after': '75'}),
    ([('Retry-After', 'secret')], {}),
    ([('Retry-After', '75'), ('retry-after', '60')], {}),
    ([], {}),
])
def test_groq_rate_limit_only_retains_numeric_retry_after(route, monkeypatch, headers, expected):
    from contextlib import nullcontext

    incoming = Mock(status=429)
    incoming.getheaders.return_value = headers
    connection = Mock()
    connection.getresponse.return_value = nullcontext(incoming)
    monkeypatch.setattr(gateway.http.client, 'HTTPConnection', Mock(return_value=connection))
    result = gateway.request(route, 'private-key', route.body(tools=False))
    assert result.status == 429 and result.headers == expected and result.raw == b''
    incoming.read1.assert_not_called()
    connection.request.assert_called_once()
    connection.close.assert_called_once()
