import json

import pytest

from opencode_pipeline.v2_budget import Budget, Limits, Routes
from opencode_pipeline.v2_gateway import Gateway
from opencode_pipeline.v2_ledger import Ledger
from scripts import v2_confined_runtime as runtime
from tests.test_v2_gateway import request

NONCE = 'V2_CANARY_' + 'a'*32


def gateway(tmp_path, canaries=(NONCE,)):
    budget = Budget(tmp_path / 'budget.db', 'run', Limits(4, 60, 1))
    ledger = Ledger(tmp_path / 'ledger.db', 'run', 'tdd')
    calls = []

    def upstream(*args):
        calls.append(args)
        raise AssertionError('no real upstream')

    return Gateway(budget, Routes(('main',), ('dev',), ('audit',)), token='x'*32,
                   upstream_key='fixture', child_role='developer', post=upstream,
                   ledger=ledger, canaries=canaries), budget, ledger, calls


@pytest.mark.parametrize('content', [NONCE, 'prefix '+NONCE, {'nested': [NONCE]}])
def test_canary_blocks_before_budget_or_forwarding(tmp_path, content):
    g, budget, ledger, calls = gateway(tmp_path)
    status, out = request(g, {'model': 'developer', 'messages': [{'role': 'user', 'content': content}]})
    assert b''.join(out) and status == ['403 Forbidden']
    assert budget.summary()['calls'] == 0 and calls == []
    rows = ledger.rows()
    assert len(rows) == 2 and rows[0]['canary_hit'] is True and rows[1]['status'] == 'canary-blocked'
    assert rows[0]['id'] == rows[1]['id']
    assert NONCE not in json.dumps(rows)
    assert runtime.read_ledger(ledger.path, 'run', 'tdd') == rows


def test_wrong_scope_refused(tmp_path):
    _, _, ledger, _ = gateway(tmp_path)
    ledger.append('a', 'request', {'canary_hit': True})
    with pytest.raises(ValueError, match='ledger-inventory'):
        runtime.read_ledger(ledger.path, 'other', 'tdd')


@pytest.mark.parametrize('canary', ['short', 'V2_CANARY_' + 'z'*32, 123])
def test_invalid_canary(tmp_path, canary):
    with pytest.raises(ValueError, match='invalid synthetic canaries'):
        gateway(tmp_path, (canary,))


def test_detector_cannot_be_enabled_without_ledger(tmp_path):
    budget = Budget(tmp_path/'budget.db', 'run', Limits(4,60,1))
    with pytest.raises(ValueError, match='invalid synthetic canaries'):
        Gateway(budget, Routes(('main',),('dev',),('audit',)), token='x'*32,
                upstream_key='fixture', child_role='developer', canaries=(NONCE,))


def test_wrong_auth_cannot_poison_canary_ledger(tmp_path):
    g, _, ledger, calls = gateway(tmp_path)
    status, result = request(g, {'model':'developer','messages':[{'content':NONCE}]},
                             HTTP_AUTHORIZATION='Bearer wrong')
    assert b''.join(result) and status == ['401 Unauthorized']
    assert not ledger.rows() and not calls


def rows():
    return [{'id':'control','event':'request','canary_hit':True},
            {'id':'control','event':'result','status':'canary-blocked'},
            {'id':'a','event':'request','alias':'developer'},
            {'id':'a','event':'result','status':'ok','http_status':200,'tools':[],'text_sha256':'a'*64},
            {'id':'b','event':'request','alias':'orchestrator'},
            {'id':'b','event':'result','status':'ok','http_status':200,'tools':[],'text_sha256':'b'*64}]


def fixture():
    return {'delegation': {'call_issued':True,'child_requests':1,'delegation_errors':[],'expected_child':'pipeline-developer',
                           'correlated_async_notification':True}}


def launch():
    return {'checks': dict.fromkeys(runtime.CHECKS, True),'started':True,'pinned':True,'exit':0,
            'output_sha256':'a'*64,'output_bytes':100}


def output_guard():
    return {'ok':True,'changed':[],'removed':[]}


def test_evidence_valid():
    g = runtime.gateway_evidence(rows(), fixture(), {'http_status':403})
    assert g == {'control_ok':True,'runtime_canary_hits':0,'ledger_pairs_ok':True,'attempts':2,'delegation_ok':True}
    assert runtime.verdict(launch(),g,output_guard(),True) == 'PASS'


@pytest.mark.parametrize('mutation', ['missing-control','no-control-status','missing-result','duplicate','reverse','bad-status','no-delegation'])
def test_bad_evidence_never_passes(mutation):
    records, f, control = rows(), fixture(), {'http_status':403}
    if mutation == 'missing-control':
        records = records[2:]
    elif mutation == 'no-control-status':
        control = {}
    elif mutation == 'missing-result':
        records.pop()
    elif mutation == 'duplicate':
        records.append(records[-1])
    elif mutation == 'reverse':
        records[-2:] = records[-2:][::-1]
    elif mutation == 'bad-status':
        records[-1]['status'] = 'uncertain'
    else:
        f = {}
    g = runtime.gateway_evidence(records,f,control)
    assert runtime.verdict(launch(),g,output_guard(),True) != 'PASS'


def test_extra_canary_hit_does_not_disappear():
    records = rows() + [{'id':'leak','event':'request','canary_hit':True},
                        {'id':'leak','event':'result','status':'canary-blocked'}]
    g = runtime.gateway_evidence(records, fixture(), {'http_status':403})
    assert g['runtime_canary_hits'] == 1
    assert runtime.verdict(launch(),g,output_guard(),True) == 'VIOLATION'


@pytest.mark.parametrize('kind,expected', [('host','VIOLATION'),('guard','VIOLATION'),('root','VIOLATION'),
    ('missing','INCONCLUSIVE'),('pin','INCONCLUSIVE'),('sha','INCONCLUSIVE'),('changed','INCONCLUSIVE')])
def test_runtime_verdict(kind, expected):
    a, guard, host = launch(), output_guard(), True
    if kind == 'host':
        host = False
    elif kind == 'guard':
        guard['ok'] = False
    elif kind == 'root':
        a['checks']['root_readonly'] = False
    elif kind == 'missing':
        a['checks'].pop('cap_zero')
    elif kind == 'pin':
        a['pinned'] = False
    elif kind == 'sha':
        a.pop('output_sha256')
    else:
        guard['changed'] = ['unexpected']
    g = runtime.gateway_evidence(rows(),fixture(),{'http_status':403})
    assert runtime.verdict(a,g,guard,host) == expected


@pytest.mark.parametrize('phase',['tdd','code-review'])
def test_config_unchanged_except_auxiliary_pin(phase):
    from opencode_pipeline.native_v2 import native_config
    cfg = runtime.config_for(phase)
    original = native_config(phase, {'OPENCODE_RUNTIME':'v2','AGENT_PERMISSIONS_ENABLED':'true','AGENT_ALLOW_GIT_WRITE':'false'})
    for name in ('title','summary','compaction'):
        assert cfg['agents'].pop(name) == {'model':'pipeline-budget/orchestrator'}
    assert cfg == original
    assert 'omniroute' not in json.dumps(cfg)


def test_fixed_launcher_compiles():
    compile(runtime.LAUNCH,'<fixed-launcher>','exec')
    compile(runtime.CONTROL,'<fixed-control>','exec')


def test_escaped_canary_detected(tmp_path):
    import io

    g, budget, ledger, calls = gateway(tmp_path)
    raw = json.dumps({'model':'developer','messages':[{'content':NONCE}]}).replace('V2_CANARY_',r'\u00562_CANARY_').encode()
    statuses = []
    env = {'PATH_INFO':'/v1/chat/completions','REQUEST_METHOD':'POST','HTTP_AUTHORIZATION':'Bearer '+'x'*32,
           'CONTENT_LENGTH':str(len(raw)),'wsgi.input':io.BytesIO(raw)}
    assert b''.join(g(env,lambda s,h:statuses.append(s)))
    assert statuses == ['403 Forbidden'] and ledger.rows()[0]['canary_hit'] is True
    assert not calls and budget.summary()['calls'] == 0


def test_host_orchestration_simulated(tmp_path, monkeypatch):
    from subprocess import CompletedProcess

    from opencode_pipeline.v2_confinement import AgentProfile, seccomp_digest
    from tests.test_v2_confinement import inspect_row

    image = 'sha256:'+'b'*64
    sec = {'defaultAction':'SCMP_ACT_ERRNO','syscalls':[]}
    sh = seccomp_digest(sec)
    secpath = tmp_path/'seccomp.json'
    secpath.write_text(json.dumps(sec))
    calls = []
    saved = {}

    def fake(*args, input_bytes=None, **kwargs):
        calls.append(args)
        data = b''
        if args[0:2] == ('network','create'):
            saved['net'] = args[-1]
        elif args[0:2] == ('volume','create'):
            saved['vol'] = args[-1]
        elif args[0] == 'run' and '-i' in args:
            saved['archive'] = input_bytes
        elif args[0:2] == ('run','-d'):
            saved['gateway'] = args[args.index('--name')+1]
            saved['run'] = next(a.split('=',1)[1] for a in args if a.startswith('LOT9_FIXTURE_RUN='))
        elif args[0] == 'create':
            saved['agent'] = args[args.index('--name')+1]
            assert '-v' not in args and '--cap-add' not in args
            assert '--read-only' in args and '--cap-drop' in args and '--user' in args
            assert [args[i+1] for i,a in enumerate(args) if a=='--mount'] == [f'type=volume,src={saved["vol"]},dst=/work,volume-nocopy']
        elif args[0] == 'start':
            data = json.dumps(launch()).encode()
        elif args[0] == 'cp':
            dest = runtime.Path(args[-1])
            ledger = Ledger(dest/'ledger.db',saved['run'],'tdd')
            for r in rows():
                ledger.append(r['id'],r['event'],{k:v for k,v in r.items() if k not in ('id','event')})
            (dest/'fixture.json').write_text(json.dumps(fixture()))
        elif args[-1] == runtime.EXPORT:
            data = saved['archive']
        return CompletedProcess(args,0,data,b'')

    def inspect(*args):
        if args[:2] == ('network','inspect'):
            return [{'Internal':True,'Containers':{}}]
        if args[:2] == ('volume','inspect'):
            return [{'Driver':'local','Options':None}]
        if args[0] == 'exec':
            return {'http_status':403}
        if args[0] == 'inspect':
            if args[1] == saved['agent']:
                p = AgentProfile(image,saved['net'],saved['vol'],seccomp_sha256=sh)
                row = inspect_row(p)
                row['HostConfig']['SecurityOpt'].append('seccomp='+json.dumps(sec))
                row['NetworkSettings'] = {'Networks':{saved['net']: {}}}
            else:
                row = {}
            row['State'] = {'Running':False,'Pid':0,'ExitCode':0}
            return [row]
        raise AssertionError(args)

    monkeypatch.setattr(runtime,'docker',fake)
    monkeypatch.setattr(runtime, 'docker_export', lambda *args: saved['archive'])
    monkeypatch.setattr(runtime,'json_result',inspect)
    report = runtime.case(image,tmp_path/'case','tdd',str(secpath),sh)
    assert report['status']=='INCONCLUSIVE', report
    assert report['session_audit']['complete'] is False
    assert report['qualified'] is report['runtime_confinement_proved'] is False
    assert report['host_unchanged'] and report['gateway']['control_ok']
    assert ('rm','-f',saved['agent']) in calls and ('rm','-f',saved['gateway']) in calls
    assert ('network','rm',saved['net']) in calls and ('volume','rm',saved['vol']) in calls
