import json
import shutil
import subprocess

import pytest

from opencode_pipeline import v2_native_provider as native
from opencode_pipeline.v2_direct_sessions import NATIVE_WAIT


def test_native_route_is_only_official_unqualified():
    cfg = {'provider': 'opencode', 'base_url': 'https://opencode.ai/inference/openai/v1'}
    assert native.selected(cfg, runtime_unqualified=True)
    assert not native.selected(cfg, runtime_unqualified=False)
    assert not native.selected(dict(cfg, provider='other'), runtime_unqualified=True)
    assert not native.selected(dict(cfg, base_url='https://example.org'), runtime_unqualified=True)
    assert not native.selected(None, runtime_unqualified=True)


def test_native_config_preserves_model_and_scope():
    cfg = json.loads(native.configure(native.config('opencode/big-pickle', ('src/main.js',), 6, 180)))
    assert 'providers' not in cfg
    assert cfg['model'] == cfg['small_model'] == 'opencode/big-pickle'
    assert all(a['model'] == cfg['model'] for a in cfg['agents'].values())
    assert cfg['agents']['pipeline-edit']['steps'] == 6
    assert native.PLUGIN in cfg['plugins']
    assert '-opencode.tool.write' not in cfg['plugins']
    for tool in ('glob', 'grep', 'write', 'edit', 'read'):
        assert {'action': tool, 'resource': '*', 'effect': 'allow'} in cfg['permissions']
        assert {'action': 'tool.use', 'resource': tool + ':*', 'effect': 'deny'} not in cfg['policies']
    assert {'action': 'tool.use', 'resource': 'shell:*', 'effect': 'deny'} in cfg['policies']
    assert {'action':'provider.use','resource':'opencode','effect':'allow'} in cfg['policies']
    assert 'IFS= read -r OPENCODE_API_KEY' in native.stage(cfg['model'], 6, 180)
    assert 'GET /api/model' in NATIVE_WAIT
    assert NATIVE_WAIT.index('GET /api/model') < NATIVE_WAIT.index('opencode run')
    assert 'rc=70' in NATIVE_WAIT


def test_native_evidence():
    raw = b'{"event":"setup"}\n{"event":"request"}\n{"event":"response","status":200}\n'
    assert native.diagnostic(raw, calls=1, require_success=True)['successful'] == 1
    with pytest.raises(ValueError):
        native.diagnostic(raw + b'{"event":"request"}\n', calls=1)
    with pytest.raises(ValueError):
        native.diagnostic(b'{"event":"setup"}\n', calls=1, require_success=True)
    recovered = raw + b'{"event":"denied","reason":"native-protected-path"}\n'
    assert native.diagnostic(recovered, calls=1, require_success=True)['successful'] == 1
    failed = raw.replace(b'200', b'429')
    assert native.diagnostic(failed, calls=1)['http_statuses'] == [429]
    with pytest.raises(ValueError):
        native.diagnostic(failed, calls=1, require_success=True)


def test_native_guard_real_javascript(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable')
    script = r'''
import assert from 'node:assert/strict';
import {install, free} from SOURCE;
const model = {providerID:'opencode',id:'big-pickle',cost:[{input:0,output:0,cache:{read:0,write:0}}]};
const paid = {...model,id:'paid',cost:[{input:1,output:0,cache:{read:0,write:0}}]};
assert(free(model)); assert(!free(paid)); assert(!free({...model,cost:[]}));
assert(!free({...model,cost:[...model.cost,{input:0,output:1,cache:{}}]}));
async function fixture(preflight=false, models=[model,paid]) {
  const events=[], hooks={}, tools={}, removed=[], defaults=[];
  const ctx={model:{transform: async f=>f({list:()=>models,remove:(...args)=>removed.push(args),default:{set:(...args)=>defaults.push(args)}})},session:{hook:async(n,f)=>{hooks[n]=f}},tool:{hook:async(n,f)=>{tools[n]=f}}};
  await install(ctx, e=>events.push(e), {provider:'opencode',id:'big-pickle',calls:2,seconds:180,key:'secret-value',root:ROOT,preflight});
  return {events,hooks,tools,removed,defaults};
}
const req=(id='big-pickle',url='https://opencode.ai/zen/v1/chat/completions')=>({model,request:new Request(url,{method:'POST',body:JSON.stringify({model:id})})});
const f=await fixture();
assert.deepEqual(f.removed,[['opencode','paid']]);assert.deepEqual(f.defaults,[['opencode','big-pickle']]);
await assert.rejects(f.hooks['http.request'](req('paid')),/native-model-mismatch/);
await assert.rejects(f.hooks['http.request'](req('big-pickle','https://example.org/zen/v1/chat/completions')),/native-request-refused/);
for(let i=0;i<2;i++){await f.hooks['http.request'](req()); f.hooks['http.response']({model,response:{status:200}});}
await assert.rejects(f.hooks['http.request'](req()),/native-budget-exhausted/);
assert.equal(f.events.filter(x=>x.event==='request').length,2);
assert(!JSON.stringify(f.events).includes('secret-value'));
const g=await fixture(false,[{...paid,id:'big-pickle'}]);
await assert.rejects(g.hooks['http.request'](req()),/native-price-unverified/);
const h=await fixture(true); await assert.rejects(h.hooks['http.request'](req()),/native-request-refused/);
assert.equal(h.events.filter(x=>x.event==='request').length,0);
const tool=(tool,input={})=>f.tools['execute.before']({tool,input});
for(const name of ['glob','grep']) assert.doesNotThrow(()=>tool(name,{pattern:'**/*'}));
assert.doesNotThrow(()=>tool('write',{filePath:'src/new.js'}));
assert.doesNotThrow(()=>tool('read',{filePath:'absent.js'}));
assert.doesNotThrow(()=>tool('read',{filePath:'/usr/share/doc'}));
for (const name of ['/proc/self/environ','/home/agent/data/auth.json','/tmp/r1221-native-guard/index.js','../outside','/.env']) assert.throws(()=>tool('read',{path:name}),/native-protected-path/);
assert.throws(()=>tool('write',{path:'/usr/share/doc/new.js'}),/native-protected-path/);
assert.throws(()=>tool('write',{path:'.env'}),/native-protected-path/);
assert.throws(()=>tool('shell',{command:'env'}),/native-tool-protected/);
assert.throws(()=>tool('glob',{pattern:'../../proc/*/environ'}),/native-protected-path/);
assert.throws(()=>tool('glob',{pattern:'/proc/*/environ'}),/native-protected-path/);
'''.replace('SOURCE', json.dumps(native.SOURCE.as_uri())).replace('ROOT', json.dumps(str(tmp_path)))
    r = subprocess.run([node, '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr
