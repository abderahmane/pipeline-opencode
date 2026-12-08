"""R12.1 transport and profile checks using only a loopback mock, no IA."""
import contextlib
import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from scripts.ecc_v2_port import local_runner as runner
from scripts.ecc_v2_port import ollama_compat as shim

MODEL = 'probe'
HEADERS = {'Authorization': 'Bearer local-no-secret', 'Content-Type': 'application/json'}


def request(**extra):
    return json.dumps({'model': MODEL, 'messages': [{'role': 'user', 'content': 'probe'}], **extra}).encode()


@pytest.mark.parametrize('incoming,cap', [({}, 512), ({'max_completion_tokens': 32000}, 512),
    ({'max_completion_tokens': 8}, 8), ({'max_tokens': 12}, 12),
    ({'max_completion_tokens': 10, 'max_tokens': 8}, 8), ({'max_tokens': 2000}, 512)])
def test_rewrite(incoming, cap):
    raw, stream, effective = shim.rewrite(request(**incoming), MODEL, 512, .8)
    data = json.loads(raw)
    assert data['max_tokens'] == effective == cap
    assert 'max_completion_tokens' not in data
    assert data['frequency_penalty'] == .8
    assert data['messages'][0]['content'] == 'probe'
    assert not stream


@pytest.mark.parametrize('incoming', [{'max_tokens': 0}, {'max_tokens': -1}, {'max_tokens': True},
    {'max_tokens': 1.5}, {'max_completion_tokens': '8'}, {'model': 'other'}, {'stream': 'true'},
    {'messages': 'bad'}, {'n': 2}, {'num_predict': -1}, {'options': {'num_predict': -1}},
    {'num_ctx': 65536}, {'keep_alive': -1}])
def test_bad_request(incoming):
    with pytest.raises(ValueError):
        shim.rewrite(request(**incoming), MODEL, 512, .8)


@pytest.mark.parametrize('args', [('anything', 512, .8), ('ollama', 0, .8), ('ollama', 4097, .8),
    ('ollama', True, .8), ('ollama', 64, float('nan')), ('ollama', 64, -1), ('ollama', 64, 2.1),
    ('ollama', 64, True)])
def test_bad_settings(args):
    with pytest.raises(ValueError):
        shim.settings(*args)


def test_custom_settings_and_penalty():
    assert shim.settings('ollama', 1024, 0) == {'mode': 'ollama', 'output': 1024, 'frequency': 0}
    raw, _, cap = shim.rewrite(request(frequency_penalty=0, max_completion_tokens=9000), MODEL, 1024, .8)
    assert cap == 1024 and json.loads(raw)['frequency_penalty'] == .8


@contextlib.contextmanager
def upstream(*, finish='stop', done=True, status=200, count=8, prompt=20, usage=True):
    seen = []
    class Mock(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            row = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            seen.append((row, dict(self.headers)))
            frames = [{'choices': [{'index': 0, 'delta': {'content': 'OK'}, 'finish_reason': None}]},
                      {'choices': [{'index': 0, 'delta': {}, 'finish_reason': finish}]},
                      {'choices': [], **({'usage': {'completion_tokens': count, 'prompt_tokens': prompt}} if usage else {})}]
            if row.get('stream'):
                payload = b''.join(b'data: '+json.dumps(f).encode()+b'\n\n' for f in frames)
                if done:
                    payload += b'data: [DONE]\n\n'
                ctype = 'text/event-stream'
            else:
                payload = json.dumps({'choices': [{'index': 0, 'message': {'content': 'OK'},
                    'finish_reason': finish}], **({'usage': {'completion_tokens': count, 'prompt_tokens': prompt}} if usage else {})}).encode()
                ctype = 'application/json'
            self.send_response(status)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
    with ThreadingHTTPServer(('127.0.0.1', 0), Mock) as server:
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            yield server.server_port, seen
        finally:
            server.shutdown()
            t.join()


def post(port, *, stream=True, path='/v1/chat/completions', headers=HEADERS):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        conn.request('POST', path, body=request(stream=stream, max_completion_tokens=8), headers=headers)
        res = conn.getresponse()
        return res.status, res.read()
    finally:
        conn.close()


@pytest.mark.parametrize('stream', [True, False])
def test_real_http_translation(stream):
    with upstream() as (port, seen), shim.proxy('127.0.0.1', port, MODEL, fixture=True) as (local, witness):
        status, body = post(local, stream=stream, headers={**HEADERS, 'X-Private': 'not forwarded'})
        assert status == 200 and b'OK' in body
        witness.verify()
        assert witness.completed == 1
        data, headers = seen[0]
        assert data['max_tokens'] == 8 and 'max_completion_tokens' not in data
        assert data['frequency_penalty'] == .8 and 'X-Private' not in headers


@pytest.mark.parametrize('kwargs', [{'finish': 'length'}, {'finish': None}, {'done': False},
    {'status': 503}, {'count': 9}])
def test_reject_incomplete_stream(kwargs):
    with upstream(**kwargs) as (port, _), shim.proxy('127.0.0.1', port, MODEL, fixture=True) as (local, witness):
        post(local)
        with pytest.raises(ValueError, match='incomplete'):
            witness.verify()


@pytest.mark.parametrize('finish', ['length', 'content_filter', None])
def test_reject_incomplete_json(finish):
    with upstream(finish=finish) as (port, _), shim.proxy('127.0.0.1', port, MODEL, fixture=True) as (local, witness):
        assert post(local, stream=False)[0] == 502
        with pytest.raises(ValueError, match='incomplete'):
            witness.verify()


@pytest.mark.parametrize('path,headers', [('/api/chat', HEADERS), ('/v1/chat/completions?x=1', HEADERS),
    ('/v1/chat/completions', {'Content-Type': 'application/json'})])
def test_no_other_route_or_auth(path, headers):
    with upstream() as (port, seen), shim.proxy('127.0.0.1', port, MODEL, fixture=True) as (local, witness):
        assert post(local, path=path, headers=headers)[0] == 502
        assert not seen
        with pytest.raises(ValueError):
            witness.verify()


@pytest.mark.parametrize('address,fixture', [('8.8.8.8', False), ('127.0.0.1', False), ('172.30.0.2', True), ('169.254.1.1', False)])
def test_no_arbitrary_upstream(address, fixture):
    with pytest.raises(ValueError):
        with shim.proxy(address, 8000, MODEL, fixture=fixture):
            pytest.fail('unexpected server')


def test_generation_config_preserves_policies():
    catalog = {'commands': {n: {'template': 'task'} for n in runner.COMMANDS},
               'agents': {n: {'mode': 'subagent', 'permissions': []} for n in runner.AGENTS}}
    direct = runner.config(catalog, MODEL, '172.30.0.2', 8000, ['app.py'])
    capped = runner.config(catalog, MODEL, '127.0.0.1', 8001, ['app.py'], shim.settings())
    for key in ('permissions', 'policies', 'agents', 'plugins', 'commands'):
        assert capped[key] == direct[key]
    provider = capped['providers']['local-ecc']
    assert provider['settings']['baseURL'] == 'http://127.0.0.1:8001/v1'
    assert provider['settings']['headerTimeout'] == 900000
    assert provider['models'][MODEL]['limit'] == {'context': 8192, 'output': 512}


def test_no_request_no_success():
    with pytest.raises(ValueError):
        shim.Witness().verify()


@pytest.mark.parametrize('stream', [True, False])
@pytest.mark.parametrize('kwargs', [{'prompt': 8184}, {'prompt': 8192}, {'prompt': -1}, {'usage': False}])
def test_reject_exhausted_or_unverified_context(stream, kwargs):
    with upstream(**kwargs) as (port, _), shim.proxy('127.0.0.1', port, MODEL, fixture=True) as (local, witness):
        post(local, stream=stream)
        with pytest.raises(ValueError, match='incomplete'):
            witness.verify()


def test_request_size_and_usage_requested():
    raw, _, _ = shim.rewrite(request(stream=True, stream_options={'include_usage': False}), MODEL, 512, .8)
    assert json.loads(raw)['stream_options'] == {'include_usage': True}
    with pytest.raises(ValueError, match='provider-input-size'):
        shim.rewrite(json.dumps({'model': MODEL, 'messages': [{'role': 'user', 'content': 'x' * shim.MAX_REQUEST_BYTES}]}).encode(), MODEL, 512, .8)
