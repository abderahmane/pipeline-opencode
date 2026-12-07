import assert from 'node:assert/strict';
import {test} from 'node:test';
import {delegate} from './local_plugin.mjs';

function fixture(){
  const calls=[],events=[];
  const ctx={session:{
    create:async a=>{calls.push(['create',a]);return {id:'parent'};},
    switchModel:async a=>calls.push(['switch',a]),
    command:async a=>calls.push(['command',a]),
    list:async a=>{calls.push(['list',a]);return {data:[{id:'child'}]};},
    wait:async a=>calls.push(['wait',a]),
    context:async a=>{calls.push(['context',a]);return [{role:'assistant',text:'Review advice'}];}
  }};
  return {ctx,calls,events,tool:delegate(ctx,e=>events.push(e),'coder:7b')};
}
test('actual command API contract, linked child and bounded native context',async()=>{
  const {tool,calls,events}=fixture();
  const result=JSON.parse((await tool.execute({name:'plan',task:'inspect app.py'})).content);
  assert.equal(result.context[0].text,'Review advice');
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
