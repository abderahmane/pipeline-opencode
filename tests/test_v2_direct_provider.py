"""No live provider or Docker calls: explicit direct route and fail-closed checks."""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from opencode_pipeline import v2_direct_provider as dp
from opencode_pipeline.v2_docker import DockerError
from opencode_pipeline.v2_real_runtime import RealGatewayRun, direct_proxy
from scripts import v2_real_gateway

IMAGE = 'sha256:' + 'a' * 64
CONFIG = {'provider': 'opencode', 'base_url': 'https://opencode.ai/inference/openai/v1', 'proxy_image': IMAGE}
MODEL = 'big-pickle'
FREE = {'data': [{'id': MODEL, 'cost': {'input': 0, 'output': 0, 'cache_read': 0, 'cache_write': 0}}]}


def test_resolve_selected_model_without_omniroute():
    assert dp.upstream_model(dp.validate_config(CONFIG), 'opencode/big-pickle') == MODEL
    other = dict(CONFIG, provider='other', base_url='https://api.example.com/v1')
    assert dp.upstream_model(dp.validate_config(other), 'other/another-model') == 'another-model'
    with pytest.raises(ValueError, match='mismatch'):
        dp.upstream_model(CONFIG, 'other/big-pickle')


@pytest.mark.parametrize('url', ['http://opencode.ai/v1', 'https://127.0.0.1/v1', 'https://localhost/v1',
                               'https://x.local/v1', 'https://user@opencode.ai/v1', 'https://opencode.ai:443/v1',
                               'https://opencode.ai/v1?q=a', 'https://opencode.ai/v1/../other',
                               'https://opencode.ai/v1#fragment'])
def test_reject_bad_url(url):
    with pytest.raises(ValueError, match='url'):
        dp.validate_config(dict(CONFIG, base_url=url))


def test_only_private_operator_config(tmp_path):
    source, out = tmp_path/'source', tmp_path/'out'
    source.mkdir()
    inside = source/'config.json'
    inside.write_text(json.dumps(CONFIG))
    with pytest.raises(ValueError, match='location'):
        dp.load_config(inside, source, out)
    path = tmp_path/'config.json'
    path.write_text(json.dumps(CONFIG))
    path.chmod(0o666)
    with pytest.raises(ValueError, match='permissions'):
        dp.load_config(path, source, out)
    path.chmod(0o600)
    assert dp.load_config(path, source, out) == CONFIG


@pytest.mark.parametrize('catalog', [None, {'data': []}, {'data': [dict(FREE['data'][0], cost={})]},
                                    {'data': [dict(FREE['data'][0], cost={'input': 0, 'output': 1, 'cache_read': 0, 'cache_write': 0})]},
                                    {'data': [dict(FREE['data'][0], cost={'input': False, 'output': 0, 'cache_read': 0, 'cache_write': 0})]},
                                    {'data': FREE['data'] * 2}])
def test_cost_unknown_or_nonzero_denied(catalog):
    with pytest.raises(ValueError, match='price-unverified'):
        dp.require_free(catalog, MODEL)


def mock_session(monkeypatch, catalog, status=200):
    session = Mock()
    reply = Mock(status_code=status)
    reply.iter_content.return_value = [json.dumps(catalog).encode()]
    # Mock does not implement magic methods; use a real context manager.
    from contextlib import nullcontext
    session.get.return_value = nullcontext(reply)
    session.post.return_value = Mock(status_code=200)
    monkeypatch.setattr(dp.requests, 'Session', lambda: session)
    return session


def test_explicit_https_proxy_and_auth(monkeypatch):
    s = mock_session(monkeypatch, FREE)
    response, close = dp.transport(CONFIG, MODEL)({'model': MODEL}, 'fixture-key', 10)
    assert s.trust_env is False and s.proxies == {'http': dp.PROXY_URL, 'https': dp.PROXY_URL}
    assert s.get.call_args.args == (CONFIG['base_url'] + '/models',)
    assert s.post.call_args.args == (CONFIG['base_url'] + '/chat/completions',)
    for call in (s.get.call_args, s.post.call_args):
        assert call.kwargs['allow_redirects'] is False
        assert call.kwargs['headers']['Authorization'] == 'Bearer fixture-key'
    assert response.status_code == 200
    close()
    s.close.assert_called_once()


@pytest.mark.parametrize('catalog,status', [({}, 200), (FREE, 302), (FREE, 429)])
def test_no_inference_when_price_or_metadata_unverified(monkeypatch, catalog, status):
    s = mock_session(monkeypatch, catalog, status)
    with pytest.raises(ValueError):
        dp.transport(CONFIG, MODEL)({'model': MODEL}, 'fixture-key', 10)
    s.post.assert_not_called()
    s.close.assert_called_once()


def test_no_anonymous_or_wrong_model(monkeypatch):
    monkeypatch.setattr(dp.requests, 'Session', lambda: pytest.fail('network'))
    for body, key in [({'model': MODEL}, ''), ({'model': 'other'}, 'fixture-key')]:
        with pytest.raises(ValueError, match='request'):
            dp.transport(CONFIG, MODEL)(body, key, 10)


class FakeDocker:
    def __init__(self):
        self.rows = {
            ('network', 'inspect', 'inside'): {'Driver': 'bridge', 'Scope': 'local', 'Internal': True, 'EnableIPv6': False, 'Containers': {'proxy': {}}},
            ('network', 'inspect', 'outside'): {'Driver': 'bridge', 'Scope': 'local', 'Internal': False, 'Containers': {'proxy': {}}},
            ('inspect', dp.PROXY_NAME): {'Id': 'proxy', 'Image': IMAGE, 'State': {'Running': True}, 'HostConfig': {'Privileged': False}, 'NetworkSettings': {'Networks': {'inside': {'IPAddress': dp.PROXY_IP}, 'outside': {}}}},
        }
        self.inspected = []
    def inspect(self, *args):
        self.inspected.append(args)
        return self.rows[args]
    def image(self, image):
        assert image == IMAGE
    def command(self, *args, **kwargs):
        # Stop before container creation; prove the new preflight did not ask
        # Docker to inspect OmniRoute or connect to an external network.
        raise RuntimeError('mock-stop-before-create')


def test_real_gateway_direct_preflight_no_omniroute():
    docker = FakeDocker()
    with pytest.raises(RuntimeError, match='mock-stop-before-create'):
        RealGatewayRun(docker, IMAGE, 'test', 't'*48, 'fixture-key', MODEL, 'inside', Path('/unused'),
                       ('app.py',), ('app.py',), 2, 20, direct=CONFIG)
    assert all('omniroute' not in a for a in docker.inspected)


@pytest.mark.parametrize('failure', ['external', 'ipv6', 'extra', 'image', 'ports', 'wrong_ip', 'extra_egress'])
def test_direct_network_fail_closed(failure):
    d = FakeDocker()
    inside = d.rows[('network', 'inspect', 'inside')]
    proxy = d.rows[('inspect', dp.PROXY_NAME)]
    if failure == 'external':
        inside['Internal'] = False
    if failure == 'ipv6':
        inside['EnableIPv6'] = True
    if failure == 'extra':
        inside['Containers']['other'] = {}
    if failure == 'image':
        proxy['Image'] = 'wrong'
    if failure == 'ports':
        proxy['HostConfig']['PortBindings'] = {'3128/tcp': [{}]}
    if failure == 'wrong_ip':
        proxy['NetworkSettings']['Networks']['inside']['IPAddress'] = '10.214.0.11'
    if failure == 'extra_egress':
        d.rows[('network', 'inspect', 'outside')]['Containers']['other'] = {}
    with pytest.raises(DockerError, match='real-direct'):
        direct_proxy(d, 'inside', IMAGE)


def test_gateway_entrypoint_uses_selected_transport(tmp_path, monkeypatch):
    monkeypatch.setattr(v2_real_gateway, 'ROOT', tmp_path)
    selected = Mock()
    monkeypatch.setattr(v2_real_gateway, 'transport', lambda config, model: selected if config == CONFIG and model == MODEL else pytest.fail('wrong config'))
    row = dict(bind='10.2.3.4', token='t'*48, key='fixture-key', run='run', model=MODEL,
               readable=['app.py'], editable=['app.py'], calls=2, seconds=30, direct=CONFIG)
    _, gateway = v2_real_gateway.configure(row)
    assert gateway.routes.developer == (MODEL,)
    # Never call the actual transport in this test.
    selected.assert_not_called()
