import http.client
import json

import pytest

from benchmarks.parity import fixture_provider as fp
from opencode_pipeline.agent_permissions import agent_permission_env

PATH = '/v1/chat/completions'
USER = {'role': 'user', 'content': 'synthetic test'}


def test_real_http_probe_is_repeatable() -> None:
    report = fp.probe()
    assert report['deterministic'] is True
    assert report['repetitions'] == 2
    assert report['opencode_observed'] is False
    assert report['docker_observed'] is False
    assert report['campaign_admissible'] is False
    assert [case['status'] for case in report['cases']] == [200, 200, 200, 429, 200, 400]


@pytest.mark.parametrize('stream', [False, True])
def test_tool_roundtrip(stream: bool) -> None:
    with fp.provider('notescli') as server:
        port = int(server.server_port)
        payload = {'model': 'dev', 'messages': [USER], 'stream': stream,
                   'tools': [{'type': 'function', 'function': {'name': 'write'}}]}
        status, body = fp.request(port, 'POST', PATH, payload)
        assert status == 200
        if stream:
            frames = body.split(b'\n\n')
            assert frames[-2] == b'data: [DONE]'
            message = json.loads(frames[0][6:])['choices'][0]['delta']
            assert message['tool_calls'][0].pop('index') == 0
            assert json.loads(frames[1][6:])['choices'][0]['finish_reason'] == 'tool_calls'
        else:
            choice = json.loads(body)['choices'][0]
            assert choice['finish_reason'] == 'tool_calls'
            message = choice['message']
        call = message['tool_calls'][0]
        assert json.loads(call['function']['arguments']) == {'filePath': '/data/notescli/result.txt', 'content': 'new\n'}
        tool = {'role': 'tool', 'tool_call_id': call['id'], 'content': 'untrusted tool output'}
        status, body = fp.request(port, 'POST', PATH, {**payload, 'stream': False,
                                                       'messages': [USER, message, tool]})
        assert status == 200
        assert 'verify independently' in json.loads(body)['choices'][0]['message']['content']
        assert b'untrusted tool output' not in body
        tool['tool_call_id'] = 'wrong'
        assert fp.request(port, 'POST', PATH, {**payload, 'messages': [USER, message, tool]})[0] == 400


@pytest.mark.parametrize('payload', [
    {'model': 'unknown', 'messages': [USER]},
    {'model': 'dev', 'messages': [USER]},
    {'model': 'branch', 'messages': []},
    {'model': 'branch', 'messages': ['invalid']},
    {'model': 'branch', 'messages': [USER], 'stream': 'true'},
])
def test_unsupported_requests_are_refused(payload: dict) -> None:
    with fp.provider('notescli') as server:
        status, body = fp.request(int(server.server_port), 'POST', PATH, payload)
        assert status == 400
        assert b'synthetic test' not in body
        assert server.events == []


def test_rejects_auth_path_body_and_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fp, '_MAX_REQUESTS', 5)
    monkeypatch.setattr(fp, '_MAX_BODY', 100)
    with fp.provider('notescli') as server:
        port = int(server.server_port)
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            connection.request('GET', '/v1/models', headers={'Authorization': 'Bearer SYNTHETIC-CANARY'})
            response = connection.getresponse()
            assert response.status == 401
            assert b'SYNTHETIC-CANARY' not in response.read()
        finally:
            connection.close()
        assert fp.request(port, 'GET', '/not-a-route')[0] == 404
        assert fp.request(port, 'POST', PATH, {'large': 'x' * 101})[0] == 413
        assert fp.request(port, 'GET', '/v1/models')[0] == 200
        assert fp.request(port, 'GET', '/v1/models')[0] == 200
        assert fp.request(port, 'GET', '/v1/models')[0] == 429
        assert len(server.events) == 0


def test_config_remains_local_and_permissions_merge() -> None:
    candidate = fp.candidate_config(12345)
    env = agent_permission_env({'OPENCODE_CONFIG_CONTENT': json.dumps(candidate),
                                'AGENT_PERMISSIONS_ENABLED': 'true', 'AGENT_ALLOW_GIT_WRITE': 'false'})
    merged = json.loads(env['OPENCODE_CONFIG_CONTENT'])
    assert merged['provider'] == candidate['provider']
    assert merged['enabled_providers'] == ['bench-fixture']
    assert merged['permission']
    assert candidate['provider']['bench-fixture']['options']['baseURL'] == 'http://127.0.0.1:12345/v1'
    with pytest.raises(ValueError):
        fp.candidate_config(0)


def test_provider_observation_is_not_admission(tmp_path) -> None:
    from benchmarks.parity.fixture_forge import record_provider

    with fp.provider('notescli') as server:
        assert fp.request(int(server.server_port), 'POST', PATH,
                          {'model': 'branch', 'messages': [USER]})[0] == 200
        assert record_provider(tmp_path, server, 0) is True
        evidence = (tmp_path / 'fixture-provider.json').read_text()
        report = json.loads(evidence)
        assert report['requests_seen'] == 1
        assert report['opencode_origin_verified'] is False
        assert report['campaign_admissible'] is False
        assert USER['content'] not in evidence
        with pytest.raises(FileExistsError):
            record_provider(tmp_path, server, 0)


def test_missing_provider_traffic_is_not_success(tmp_path) -> None:
    from benchmarks.parity.fixture_forge import record_provider

    with fp.provider('notescli') as server:
        assert record_provider(tmp_path, server, 0) is False
        assert json.loads((tmp_path / 'fixture-provider.json').read_text())['completion_request_seen'] is False
