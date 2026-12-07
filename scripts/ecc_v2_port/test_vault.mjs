import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {test} from 'node:test';
import {spawnSync} from 'node:child_process';
import {openVault} from './vault.mjs';
const pkg=process.env.ECC_TEST_EXPORT;
function fixture(fn){return ()=>{const r=fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(),'ecc-vault-')));try{for(const n of ['a','b','state'])fs.mkdirSync(path.join(r,n));return fn(r);}finally{fs.rmSync(r,{recursive:true,force:true});}};}
test('original ECC vault saves and restores across a new process, isolated projects',{skip:!pkg},fixture(r=>{
 const project=path.join(r,'a'), state=path.join(r,'state');const vault=openVault(pkg,project,state);
 const saved=vault.save({title:'Verified lesson',body:'R105_VAULT_PERSISTENCE_MARKER'});assert.equal(saved.scope,'project');assert.equal(saved.trust,'unreviewed');
 const moduleURL=new URL('./vault.mjs',import.meta.url).href;
 const q=spawnSync(process.execPath,['--input-type=module','-e',`import {openVault} from ${JSON.stringify(moduleURL)}; console.log(JSON.stringify(openVault(process.argv[1],process.argv[2],process.argv[3]).search({query:'R105_VAULT_PERSISTENCE_MARKER'})))`,pkg,project,state],{encoding:'utf8'});
 assert.equal(q.status,0,q.stderr);const res=JSON.parse(q.stdout);assert.equal(res.results[0].id,saved.id);assert.match(res.results[0].excerpt,/R105_VAULT_PERSISTENCE_MARKER/);
 assert.deepEqual(openVault(pkg,path.join(r,'b'),state).search({query:'R105_VAULT_PERSISTENCE_MARKER'}).results,[]);
 assert.deepEqual(fs.readdirSync(project),[]);
}));
test('vault refuses secret-shaped text, custom scope, unsafe links and incomplete results',{skip:!pkg},fixture(r=>{
 const project=path.join(r,'a'),state=path.join(r,'state'),vault=openVault(pkg,project,state);
 assert.throws(()=>vault.save({title:'No',body:'sk-'+'a'.repeat(24)}),/suspected secret/);
 assert.throws(()=>vault.save({title:'No',body:'text',scope:'user'}));assert.throws(()=>vault.search({query:'x',scope:'user'}));
 const dir=path.join(state,fs.readdirSync(state)[0]);fs.rmSync(dir,{recursive:true});fs.symlinkSync(path.join(r,'b'),dir);
 assert.throws(()=>openVault(pkg,project,state),/link/);
}));
test('vault refuses tampered ECC source',{skip:!pkg},fixture(r=>{
 const dest=path.join(r,'package');fs.cpSync(pkg,dest,{recursive:true});fs.appendFileSync(path.join(dest,'scripts/lib/memory-vault.js'),'\n// altered\n');assert.throws(()=>openVault(dest,path.join(r,'a'),path.join(r,'state')), /source mismatch/);
}));
