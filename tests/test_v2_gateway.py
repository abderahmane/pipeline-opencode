import io
import json

import pytest

from opencode_pipeline.v2_budget import Budget, Limits, Routes
from opencode_pipeline.v2_gateway import Gateway

TOKEN = 'x'*32
SSE = b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\ndata: [DONE]\n\n'


class Response:
    def __init__(self,status,chunks=(SSE,)):
        self.status_code = status
        self.chunks = chunks
        self.closed = False
    def iter_content(self,chunk_size):
        yield from self.chunks
    def close(self):
        self.closed = True


def make(tmp_path,statuses,limit=4):
    calls, responses = [], []
    b = Budget(tmp_path/'db','run',Limits(limit,60,1))
    def post(body,key,timeout):
        calls.append(body['model'])
        assert key == 'upstream-key'
        status = statuses.pop(0)
        if isinstance(status,Exception):
            raise status
        r = Response(status)
        responses.append(r)
        return r,lambda:None
    return Gateway(b,Routes(('main','main2'),('dev','dev2'),('audit',)),token=TOKEN,
                   upstream_key='upstream-key',child_role='developer',post=post),b,calls,responses


def request(g,body=None,**extra):
    raw = json.dumps(body if body is not None else {'model':'developer','messages':[],'stream':True}).encode()
    env = {'PATH_INFO':'/v1/chat/completions','REQUEST_METHOD':'POST','HTTP_AUTHORIZATION':'Bearer '+TOKEN,
           'CONTENT_LENGTH':str(len(raw)), 'wsgi.input':io.BytesIO(raw),**extra}
    status = []
    out = g(env,lambda s,h:status.append(s))
    return status,out


def test_gateway_fallback_and_stream(tmp_path):
    g,b,calls,rs = make(tmp_path,[429,200])
    status,out = request(g)
    assert b''.join(out) == SSE
    assert status == ['200 OK'] and calls == ['dev','dev2']
    assert b.summary()['calls'] == 2 and b.summary()['active'] == 0
    assert all(r.closed for r in rs)


def test_budget_before_fallback(tmp_path):
    g,b,calls,_ = make(tmp_path,[429],limit=1)
    status,out = request(g)
    assert b'budget' in b''.join(out)
    assert status == ['429 Too Many Requests'] and calls == ['dev']


@pytest.mark.parametrize('status',[401,403,500,302])
def test_no_fallback(tmp_path,status):
    g,b,calls,_ = make(tmp_path,[status])
    st,out = request(g)
    b''.join(out)
    assert st == ['502 Bad Gateway'] and calls == ['dev']


@pytest.mark.parametrize('body,extra', [({'model':'auditor','messages':[]},{}),
    ({'model':'developer','messages':[],'provider':'evil'},{}),
    (None,{'HTTP_AUTHORIZATION':'Bearer wrong'}), (None,{'PATH_INFO':'/v1/models'}),
    (None,{'CONTENT_LENGTH':'999999999'}), (None,{'HTTP_CONTENT_ENCODING':'gzip'})])
def test_reject_before_upstream(tmp_path,body,extra):
    g,b,calls,_ = make(tmp_path,[])
    status,out = request(g,body,**extra)
    b''.join(out)
    assert status[0].startswith('4') and calls == [] and b.summary()['calls'] == 0


def test_uncertain_transport_no_replay(tmp_path):
    g,b,calls,_ = make(tmp_path,[TimeoutError()])
    status,out = request(g)
    b''.join(out)
    assert status == ['502 Bad Gateway'] and calls == ['dev'] and b.summary()['active'] == 1
    status,out = request(g)
    b''.join(out)
    assert status == ['429 Too Many Requests'] and calls == ['dev']


def test_disconnect_consumes_slot(tmp_path):
    g,b,calls,rs = make(tmp_path,[200])
    _,out = request(g)
    assert next(out) == SSE
    out.close()
    assert rs[0].closed and b.summary()['active'] == 1


def test_captured_real_request_bodies(tmp_path):
    import tarfile
    from pathlib import Path

    evidence = Path(__file__).parents[1] / "docs/v2/evidence/lot9/2026-12-05/wp1-user-capture.tar.gz"
    with tarfile.open(evidence) as archive:
        stream = archive.extractfile("./contract.json")
        assert stream is not None
        capture = json.load(stream)
    for run in capture["runs"]:
        child = "developer" if run["phase"] == "tdd" else "auditor"
        seen = []
        budget = Budget(tmp_path / f'{child}.db', child, Limits(20, 60, 1))

        def post(body, key, timeout, seen=seen):
            seen.append(body)
            return Response(200), lambda: None

        gateway = Gateway(budget, Routes(('main',), ('dev',), ('audit',)), token=TOKEN,
                          upstream_key='upstream-key', child_role=child, post=post)
        for record in run["requests"]:
            body = record["body"]
            status, result = request(gateway, body)
            assert b''.join(result) == SSE
            assert status == ['200 OK']
        assert len(seen) == 5
        assert {b['model'] for b in seen} == {'main', 'dev' if child == 'developer' else 'audit'}


def test_gateway_strips_caller_identity(tmp_path):
    seen = []
    budget = Budget(tmp_path / 'identity.db', 'identity', Limits(4, 60, 1))

    def post(body, key, timeout):
        seen.append(body)
        return Response(200), lambda: None

    gateway = Gateway(budget, Routes(('main',), ('dev',), ('audit',)), token=TOKEN,
                      upstream_key='upstream-key', child_role='developer', post=post)
    status, result = request(gateway, {'model': 'developer', 'messages': [], 'stream': True, 'user': 'evil'})
    assert b''.join(result) == SSE
    assert status == ['200 OK'] and 'user' not in seen[0]


def test_gateway_duplicate_json_rejected(tmp_path):
    gateway, _, calls, _ = make(tmp_path, [])
    raw = b'{"model":"auditor","model":"developer","messages":[]}'
    status, result = request(gateway, CONTENT_LENGTH=str(len(raw)), **{'wsgi.input': io.BytesIO(raw)})
    b''.join(result)
    assert status == ['400 Bad Request'] and calls == []


@pytest.mark.parametrize('complete', [True, False])
def test_buffered_pilot_seals_before_client_receives_stream(tmp_path, complete):
    from opencode_pipeline.v2_gateway import IncompleteResponse
    from opencode_pipeline.v2_ledger import Ledger, digest

    budget = Budget(tmp_path / 'budget', 'run', Limits(4, 60, 1))
    ledger = Ledger(tmp_path / 'ledger', 'run', 'tdd')
    chunks = (b'data: {"choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":null}]}\n\n',
              b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
              b'data: [DONE]\n\n')
    response = Response(200, chunks if complete else chunks[:-1])
    g = Gateway(budget, Routes(('main',), ('dev',), ('audit',)), token=TOKEN,
                upstream_key='upstream-key', child_role='developer', ledger=ledger,
                post=lambda *_: (response, lambda: None))
    g.buffered_responses = True
    status, out = request(g)
    if complete:
        assert next(out) == b''.join(chunks)
        # Client receives the full response and disconnects immediately.
        assert ledger.rows()[-1]['status'] == 'ok'
        assert ledger.rows()[-1]['text_sha256'] == digest('hello')
        assert budget.summary()['active'] == 0
        budget.cancel()
        out.close()
        assert status == ['200 OK']
    else:
        with pytest.raises(IncompleteResponse):
            next(out)
        assert status == []
        assert ledger.rows()[-1]['status'] == 'uncertain'
        assert budget.summary()['active'] == 1
    assert response.closed


def test_buffered_pilot_nonstream_seals_before_delivery(tmp_path):
    from opencode_pipeline.v2_ledger import Ledger, digest

    budget = Budget(tmp_path / 'budget', 'run', Limits(4, 60, 1))
    ledger = Ledger(tmp_path / 'ledger', 'run', 'tdd')
    raw = b'{"choices":[{"index":0,"message":{"content":"hello"},"finish_reason":"stop"}]}'
    response = Response(200, (raw,))
    g = Gateway(budget, Routes(('main',), ('dev',), ('audit',)), token=TOKEN,
                upstream_key='upstream-key', child_role='developer', ledger=ledger,
                post=lambda *_: (response, lambda: None))
    g.buffered_responses = True
    status, out = request(g, {'model': 'developer', 'messages': [], 'stream': False})
    assert next(out) == raw
    assert ledger.rows()[-1]['status'] == 'ok'
    assert ledger.rows()[-1]['text_sha256'] == digest('hello')
    assert budget.summary()['active'] == 0
    out.close()
    assert status == ['200 OK'] and response.closed
