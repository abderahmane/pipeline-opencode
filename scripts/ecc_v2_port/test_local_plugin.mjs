import assert from 'node:assert/strict';
import {test} from 'node:test';
import {delegate,compactAdvice,MAX_ADVICE_BYTES,waitBudget} from './local_plugin.mjs';

function fixture(){
  const calls=[],events=[];
  const ctx={session:{
    create:async a=>{calls.push(['create',a]);return {id:'parent'};},
    switchModel:async a=>calls.push(['switch',a]),
    command:async a=>calls.push(['command',a]),
    list:async a=>{calls.push(['list',a]);return {data:[{id:'child'}]};},
    wait:async a=>calls.push(['wait',a]),
    context:async a=>{calls.push(['context',a]);return [{type:'user',text:'Private instructions'}, {type:'assistant',finish:'stop',content:[{type:'text',text:'Review advice'}]}, {type:'idle',outcome:'succeeded'}];}
  }};
  return {ctx,calls,events,tool:delegate(ctx,e=>events.push(e),'coder:7b')};
}
test('actual command API contract, linked child and bounded native context',async()=>{
  const {tool,calls,events}=fixture();
  const result=JSON.parse((await tool.execute({name:'plan',task:'inspect app.py'})).content);
  assert.equal(result.advice,'Review advice');
  assert.deepEqual(Object.keys(result).sort(),['advice','notice']);
  assert.match(result.notice,/not an approval/);
  assert.deepEqual(calls.find(c=>c[0]==='command')[1],{sessionID:'parent',name:'plan',text:'inspect app.py'});
  assert.deepEqual(calls.find(c=>c[0]==='switch')[1],{sessionID:'parent',model:{providerID:'local-ecc',id:'coder:7b'}});
  assert.deepEqual(calls.find(c=>c[0]==='wait')[1],{sessionID:'child'});
  assert.deepEqual(events,[{event:'child-request',name:'plan'},{event:'child-waited',name:'plan'}]);
  await assert.rejects(tool.execute({name:'plan',task:'repeat'}));
});
test('reject arbitrary agent, empty or oversized task and extra fields',async()=>{
  const {tool,calls}=fixture();
  for(const input of [{name:'unknown',task:'x'},{name:'plan',task:''},{name:'plan',task:'x'.repeat(8193)},{name:'plan',task:'x',other:true}])await assert.rejects(tool.execute(input));
  assert.equal(calls.length,0);
});
test('wait failure is not a completion',async()=>{
  const {ctx,tool,events}=fixture();ctx.session.wait=async()=>{throw Error('timeout');};
  await assert.rejects(tool.execute({name:'security',task:'review'}));
  assert.deepEqual(events,[{event:'child-request',name:'security'}]);
});
test('missing context and ambiguous children fail closed',async()=>{
  const a=fixture();delete a.ctx.session.context;
  await assert.rejects(a.tool.execute({name:'code-review',task:'review'}));
  assert.deepEqual(a.events,[{event:'child-request',name:'code-review'}]);
  const b=fixture();b.ctx.session.list=async()=>({data:[{id:'child1'},{id:'child2'}]});
  await assert.rejects(b.tool.execute({name:'tdd',task:'review'}));
  assert.deepEqual(b.events,[{event:'child-request',name:'tdd'}]);
});

test('real context schema: only final visible assistant advice reaches parent',()=>{
  const context=[{type:'user',text:'PRIVATE_TASK',id:'session-id'},
    {type:'assistant',finish:'tool-calls',content:[{type:'text',text:'EARLIER'}, {type:'tool',output:'RAW_OUTPUT'}]},
    {type:'assistant',finish:'stop',id:'private-id',model:{id:'private-model'},content:[
      {type:'reasoning',text:'REASONING'}, {type:'text',text:'Risk A'}, {type:'text',text:'Finding B'}]},
    {type:'idle',outcome:'succeeded'}];
  const result=compactAdvice(context);
  assert.equal(result.advice,'Risk A\nFinding B');
  for(const text of ['PRIVATE_TASK','EARLIER','RAW_OUTPUT','REASONING','private-id','private-model'])assert.ok(!JSON.stringify(result).includes(text));
});
test('refuse absent, failed, partial and oversized advice without silently truncating',()=>{
  const assistant=(text,finish='stop')=>({type:'assistant',finish,content:[{type:'text',text}]});
  for(const context of [[],[assistant('')],[assistant('x','length')],[assistant('x'),{type:'idle',outcome:'failed'}],
    [assistant('é'.repeat(MAX_ADVICE_BYTES/2+1))],[{type:'user',text:'x'.repeat(65537)},assistant('ok')],
    [assistant('ok'),{type:'assistant',finish:'stop',content:[{type:'reasoning',text:'x'}]}]])assert.throws(()=>compactAdvice(context));
  assert.equal(compactAdvice([assistant('x'.repeat(MAX_ADVICE_BYTES))]).advice.length,MAX_ADVICE_BYTES);
});
test('bad specialist result cannot emit child-waited',async()=>{
  const {ctx,tool,events}=fixture();ctx.session.context=async()=>[{type:'assistant',finish:'length',content:[{type:'text',text:'partial'}]}];
  await assert.rejects(tool.execute({name:'security',task:'review'}));
  assert.deepEqual(events,[{event:'child-request',name:'security'}]);
});

test('explicit wait budget, never above the native attempt ceiling',()=>{
  for(const n of ['1000','90000','900000','7200000'])assert.equal(waitBudget(n),Number(n));
  for(const n of [undefined,'','0','999','7200001','1e6','NaN','-1'])assert.throws(()=>waitBudget(n));
});
test('actual delegate uses configured timeout',async()=>{
  const {ctx,events}=fixture();
  const original=AbortSignal.timeout;
  const observed=[];
  // Verify construction without waiting for the timeout in real time.
  AbortSignal.timeout=(ms)=>{observed.push(ms);return original(ms);};
  try{await delegate(ctx,e=>events.push(e),'coder:7b',false,900000).execute({name:'plan',task:'inspect'});}
  finally{AbortSignal.timeout=original;}
  assert.deepEqual(observed,[2000,900000,5000]);
});
