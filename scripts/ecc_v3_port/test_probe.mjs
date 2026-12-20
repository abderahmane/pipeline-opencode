import assert from 'node:assert/strict';
import {test} from 'node:test';
import {commandProbe,validateContext} from './probe.mjs';

const model={providerID:'ecc-fixture',id:'probe'};
function fixture(child=true){
  const spec={command:'plan',argument:'fixed',expected:'Plan fixed',marker:'TARGET',agent:child?'planner':'v3-ecc-parent',child};
  const calls=[],events=[];
  const context=[{type:'user',text:'Plan fixed'},
    {type:'assistant',agent:spec.agent,model,finish:'stop',content:[{type:'text',text:'TARGET'}]},
    {type:'idle',outcome:'succeeded'}];
  const ctx={session:{
    create:async()=>({id:'root'}),
    switchModel:async a=>calls.push(['model',a]),
    command:async a=>calls.push(['command',a]),
    list:async()=>({data:child?[{id:'child'}]:[]}),
    wait:async a=>calls.push(['wait',a]),
    context:async a=>{calls.push(['context',a]);return context;}
  }};
  return {spec,calls,events,context,ctx,tool:commandProbe(ctx,spec,e=>events.push(e))};
}
for(const child of [true,false])test(`fixed native ${child?'child':'root'} session`,async()=>{
  const {tool,calls,events,spec}=fixture(child);
  assert.deepEqual(await tool.execute({}),{content:'V3_PROBE_OK'});
  assert.deepEqual(calls.find(c=>c[0]==='command')[1],{sessionID:'root',name:'plan',text:'fixed'});
  assert.deepEqual(calls.find(c=>c[0]==='context')[1],{sessionID:child?'child':'root'});
  assert.deepEqual(events,[{event:'v3-command',root:'root',target:child?'child':'root',agent:spec.agent,command:'plan'}]);
  await assert.rejects(tool.execute({}));
});
test('no operator commands, no arbitrary inputs',async()=>{
  const {tool,calls}=fixture();
  for(const input of [null,[],{name:'other'},'shell'])await assert.rejects(tool.execute(input));
  assert.equal(calls.length,0);
});
test('ambiguity and interrupted waits cannot emit witnesses',async()=>{
  const a=fixture();a.ctx.session.list=async()=>({data:[{id:'child'},{id:'extra'}]});
  await assert.rejects(a.tool.execute({}));assert.deepEqual(a.events,[]);
  const b=fixture();b.ctx.session.wait=async()=>{throw Error('timeout');};
  await assert.rejects(b.tool.execute({}));assert.deepEqual(b.events,[]);
});
test('exact native command, agent, model, terminal and content required',()=>{
  const {spec,context}=fixture();
  validateContext(context,spec);
  for(const alter of [
    rows=>rows[0].text='wrong',rows=>rows[1].agent='other',rows=>rows[1].model={...model,id:'other'},
    rows=>rows[1].finish='length',rows=>rows[1].content.push({type:'tool'}),
    rows=>rows[1].content[0].text='wrong',rows=>rows[2].outcome='failed',rows=>rows.pop(),
    rows=>rows.splice(1,0,{...rows[1]})]){
    const copy=structuredClone(context);alter(copy);assert.throws(()=>validateContext(copy,spec));
  }
});
