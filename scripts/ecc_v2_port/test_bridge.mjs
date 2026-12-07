import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {execFileSync} from 'node:child_process';
import {test} from 'node:test';
import {createPlugin,names} from './bridge.mjs';
const fixture=()=>{
  const root=fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(),'ecc-contract-')));
  fs.writeFileSync(path.join(root,'example.js'),'const answer = 1;\n');
  fs.writeFileSync(path.join(root,'package.json'),JSON.stringify({name:'fixture',dependencies:{'fixture-dependency':'1.0.0'},devDependencies:{jest:'1.0.0'}}));
  fs.writeFileSync(path.join(root,'package-lock.json'),'{}');
  fs.writeFileSync(path.join(root,'pyproject.toml'),'');
  fs.mkdirSync(path.join(root,'coverage'));fs.writeFileSync(path.join(root,'coverage','coverage-summary.json'),JSON.stringify({total:{lines:{total:10,covered:9}}}));
  fs.mkdirSync(path.join(root,'src'));fs.writeFileSync(path.join(root,'src','main.js'),'export const x=1;');
  for(const args of [['init','-q'],['add','.'],['-c','user.name=Fixture','-c','user.email=f@invalid','commit','-qm','fixture commit']])execFileSync('git',args,{cwd:root});
  return root;
};
async function setup(root,options={}){
  const hooks={},tools={},records=[];let emit,stop;
  const domain=d=>({hook:async(n,fn)=>{hooks[d+':'+n]=fn;}});
  const ctx={location:{directory:root},tool:{...domain('tool'),transform:async f=>f({add:d=>{assert(!tools[d.name]);tools[d.name]=d;}})},
    shell:domain('shell'),session:domain('session'),permission:domain('permission'),
    event:{subscribe({signal}){return {async *[Symbol.asyncIterator](){while(!signal.aborted){const e=await new Promise(resolve=>{emit=resolve;stop=()=>resolve(null);signal.addEventListener('abort',stop,{once:true});});signal.removeEventListener('abort',stop);if(e)yield e;}}};}}};
  const cleanup=await createPlugin(root,r=>records.push(r),options).setup(ctx);
  return {hooks,tools,records,cleanup,emit:async e=>{emit(e);await new Promise(r=>setImmediate(r));}};
}
const withFixture=fn=>async()=>{const root=fixture();let p;try{p=await setup(root);await fn(root,p);}finally{p?.cleanup();fs.rmSync(root,{recursive:true,force:true});}};
const cases={
  'check-coverage':[{'threshold':80},v=>JSON.parse(v).passed===true],
  'dependency-analyzer':[{},v=>JSON.parse(v).dependencies.some(d=>d.name==='fixture-dependency')],
  'format-code':[{filePath:'example.js'},v=>JSON.parse(v).command.includes('prettier')],
  'git-summary':[{includeDiff:false},v=>JSON.parse(v).log.includes('fixture commit')],
  'lint-check':[{},v=>JSON.parse(v).command.includes('eslint')],
  'run-tests':[{},v=>JSON.parse(v).command==='npm run test'],
  'security-audit':[{type:'code'},v=>JSON.parse(v).checks.some(c=>c.name==='Code Security')],
  'changed-files':[{format:'json'},v=>JSON.parse(v).changed===false],
};
for(const [name,[args,check]] of Object.entries(cases))test('ECC tool '+name,withFixture(async(root,p)=>{
  assert.deepEqual(Object.keys(p.tools).sort(),names); const result=await p.tools[name].execute(args,{sessionID:'s1'});assert(check(result.content),result.content);
}));
test('successful edit tracked, console warning, isolation by session, failed write ignored',withFixture(async(root,p)=>{
  const input={path:path.join(root,'example.js')};const e={tool:'edit',sessionID:'s1',id:'c1',input};
  await p.hooks['tool:execute.before'](e);fs.writeFileSync(input.path,'console.log(2)\n');await p.hooks['tool:execute.after']({...e,status:'completed'});
  const list=async s=>JSON.parse((await p.tools['changed-files'].execute({format:'json'},{sessionID:s})).content);
  assert.deepEqual((await list('s1')).files,[{path:'example.js',changeType:'modified'}]);assert.equal((await list('s2')).changed,false);
  const bad={tool:'write',sessionID:'s1',id:'c2',input:{path:path.join(root,'new.js')}};await p.hooks['tool:execute.before'](bad);await p.hooks['tool:execute.after']({...bad,status:'error'});
  assert.equal((await list('s1')).files.length,1);assert(p.records.some(r=>r.event==='console-warning'));
  await p.emit({type:'session.execution.succeeded',data:{sessionID:'s1'}});assert(p.records.some(r=>r.event==='session-audit'&&r.count===1));
  await p.emit({type:'session.deleted',data:{sessionID:'s1'}});assert.equal((await list('s1')).changed,false);
}));
test('shell environment and permission preservation',withFixture(async(root,p)=>{
  const shell={env:{KEEP:'yes'}};await p.hooks['shell:create.before'](shell);assert.equal(shell.env.KEEP,'yes');assert.equal(shell.env.ECC_VERSION,'2.2.3');assert.equal(shell.env.PACKAGE_MANAGER,'npm');assert.equal(shell.env.PRIMARY_LANGUAGE,'python');
  for(const effect of ['allow','ask','deny']){const e={action:'shell',effect};await p.hooks['permission:evaluate'](e);assert.equal(e.effect,effect);}
}));
test('compaction appends guidance without replacing original content',withFixture(async(root,p)=>{
  const e={sessionID:'s1',system:[{type:'text',text:'original'}]};await p.hooks['session:compaction'](e);assert.equal(e.system[0].text,'original');assert.match(e.system[1].text,/ECC Context/);
}));
test('invalid input, path traversal, symlink and command suggestions rejected',withFixture(async(root,p)=>{
  for(const v of [{filePath:'../x.js'},{filePath:'example.js;echo x'},{filePath:'example.js',unknown:true},{}])await assert.rejects(p.tools['format-code'].execute(v,{sessionID:'s1'}));
  fs.symlinkSync('/etc/passwd',path.join(root,'link.js'));await assert.rejects(p.tools['format-code'].execute({filePath:'link.js'},{sessionID:'s1'}));
  await assert.rejects(p.tools['run-tests'].execute({pattern:'x;id'},{sessionID:'s1'}));
}));
test('foreign plugin location refused',async()=>{const root=fixture();try{await assert.rejects(createPlugin(root,()=>{}).setup({location:{directory:'/tmp'}}));}finally{fs.rmSync(root,{recursive:true,force:true});}});
test('strict post-edit quality hooks report requests without running hidden commands',async()=>{
 const root=fixture();let p;
 try{
  p=await setup(root,{profile:'strict'});const f=path.join(root,'example.ts');fs.writeFileSync(f,'let n=1;\n');
  const e={tool:'edit',sessionID:'s1',id:'c1',input:{path:f}};await p.hooks['tool:execute.before'](e);fs.writeFileSync(f,'let n=2;\n');await p.hooks['tool:execute.after']({...e,status:'completed'});
  assert.deepEqual(p.records.filter(r=>r.event==='quality-required').map(r=>r.kind),['format','typecheck']);assert.equal(fs.readFileSync(f,'utf8'),'let n=2;\n');
 }finally{p?.cleanup();fs.rmSync(root,{recursive:true,force:true});}
});
