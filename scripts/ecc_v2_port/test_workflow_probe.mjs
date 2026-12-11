import assert from 'node:assert/strict';
import {test} from 'node:test';
import {registerWorkflowProbe} from './workflow_probe.mjs';
test('uses the actual named command and waits for its linked child; rejects replay',async()=>{
 let tool;const records=[], calls=[];
 const ctx={tool:{transform:async f=>f({add:t=>tool=t})},session:{
   create:async a=>{calls.push(['create',a]);return {id:'root'};},
   switchModel:async a=>calls.push(['switch',a]),command:async a=>calls.push(['command',a]),
   list:async a=>{calls.push(['list',a]);return {data:[{id:'child'}]};},wait:async a=>calls.push(['wait',a])}};
 await registerWorkflowProbe(ctx,r=>records.push(r));
 assert.equal((await tool.execute({name:'plan'})).content,'ECC command admitted: plan');
 assert.deepEqual(calls.find(c=>c[0]==='command')[1],{sessionID:'root',name:'plan',text:'ECC_R104_COMMAND_plan'});
 assert.deepEqual(calls.find(c=>c[0]==='wait')[1],{sessionID:'child'});
 assert.equal(records.at(-1).childID,'child');
 await assert.rejects(tool.execute({name:'plan'}));await assert.rejects(tool.execute({name:'unknown'}));await assert.rejects(tool.execute({name:'tdd',text:'arbitrary'}));
});
