import assert from 'node:assert/strict';
import {test} from 'node:test';
import {sessionMemory} from './memory.mjs';
const backend=()=>{const map=new Map();return {map,get:async k=>map.get(k),set:async(k,v)=>map.set(k,structuredClone(v)),remove:async k=>map.delete(k)};};
test('restoration across instances, isolated project and session',async()=>{
 const b=backend(), a=sessionMemory(b,'/fixture/a');
 await a.record('s1','src/a.js','added');await a.record('s1','src/a.js','modified');
 assert.deepEqual([...await sessionMemory(b,'/fixture/a').load('s1')],[['src/a.js','added']]);
 assert.equal((await a.load('s2')).size,0);assert.equal((await sessionMemory(b,'/fixture/b').load('s1')).size,0);
 await a.remove('s1');assert.equal((await a.load('s1')).size,0);
});
test('concurrent updates serialized without loss',async()=>{
 const a=sessionMemory(backend(),'/fixture');await Promise.all(Array.from({length:20},(_,i)=>a.record('s1',`src/${i}.js`,'modified')));assert.equal((await a.load('s1')).size,20);
});
test('unsafe entries and corrupt stored data refused',async()=>{
 const b=backend(),a=sessionMemory(b,'/fixture');
 for(const p of ['../x','/etc/passwd','.env','a/../b','node_modules/x','a\\b','a\n'])await assert.rejects(a.record('s1',p,'modified'));
 await a.record('s1','a.js','modified');b.map.set([...b.map.keys()][0],{version:1,files:[['../x','modified']]});await assert.rejects(a.load('s1'));
});
