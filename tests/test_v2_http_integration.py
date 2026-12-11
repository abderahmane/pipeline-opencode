"""Real loopback HTTP, no Docker, provider, external network or credentials."""
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from wsgiref.simple_server import make_server

import pytest
import requests

from opencode_pipeline import v2_gateway as gw
from opencode_pipeline.v2_budget import Budget, Limits, Routes

TOKEN = 'x' * 32
SSE = b'data: {"choices":[{"delta":{"content":"fixture"}}]}\r\n\r\ndata: [DONE]\r\n\r\n'


@contextmanager
def serving(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


@pytest.mark.parametrize('mode,expected', [('ok',2),('truncated',1),('redirect',1),('json',1)])
def test_http_roundtrip(monkeypatch,tmp_path,mode,expected):
    calls = []
    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append((body['model'], self.headers['Authorization']))
            if mode == 'ok' and len(calls) == 1:
                self.send_response(429)
                self.end_headers()
                return
            if mode == 'redirect':
                self.send_response(302)
                self.send_header('Location','/forbidden')
                self.end_headers()
                return
            out = (b'{"choices":[{"message":{"content":"fixture"}}]}' if mode == 'json'
                   else SSE.split(b'data: [DONE]')[0] if mode == 'truncated' else SSE)
            self.send_response(200)
            self.send_header('Content-Length',str(len(out)))
            self.end_headers()
            self.wfile.write(out)
    budget = Budget(tmp_path/'ledger','r',Limits(4,60,1))
    app = gw.Gateway(budget,Routes(('main',),('dev','backup'),('audit',)),token=TOKEN,
                     upstream_key='synthetic',child_role='developer')
    with serving(ThreadingHTTPServer(('127.0.0.1',0),Upstream)) as upstream:
        monkeypatch.setattr(gw,'UPSTREAM',upstream+'/v1/chat/completions')
        with serving(make_server('127.0.0.1',0,app)) as url:
            res = requests.post(url+'/v1/chat/completions', headers={'Authorization':'Bearer '+TOKEN},
                                json={'model':'developer','messages':[],'stream':mode!='json'},timeout=10)
            if mode == 'ok':
                assert res.status_code == 200 and res.content == SSE
            if mode == 'json':
                assert res.json()['choices']
            if mode == 'redirect':
                assert res.status_code == 502
            if mode == 'truncated':
                assert b'[DONE]' not in res.content
        # The client can receive the HTTP body before the WSGI iterator's
        # finally block finishes the ledger transaction. Wait for the server.
        assert budget.summary()['calls'] == expected
        assert budget.summary()['active'] == (1 if mode == 'truncated' else 0)
    assert len(calls) == expected and all(auth == 'Bearer synthetic' for _,auth in calls)


@pytest.mark.parametrize('payload', [b'', b'data: [DONE]\n\n', b'data: {"error":"bad"}\n\n', SSE+b'data: {"choices":[]}\n\n'])
def test_bad_sse(payload):
    with pytest.raises(gw.IncompleteResponse):
        checker = gw.ResponseCheck(True)
        checker.feed(payload)
        checker.finish()


def test_fragmented_sse_and_size(monkeypatch):
    checker = gw.ResponseCheck(True)
    for char in SSE:
        checker.feed(bytes([char]))
    checker.finish()
    monkeypatch.setattr(gw,'MAX_RESPONSE',4)
    with pytest.raises(gw.IncompleteResponse):
        gw.ResponseCheck(False).feed(b'12345')
