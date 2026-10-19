'use strict';
const {test,before,after}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const os=require('node:os');
const http=require('node:http');
const {spawn}=require('node:child_process');
const children=[];
const dir=fs.mkdtempSync(path.join(os.tmpdir(),'viewer-ops-'));
const root=path.join(dir,'.pipeline-logs');
const file=path.join(dir,'history');
let port,authPort;
const auth='Basic '+Buffer.from('logs:test-password').toString('base64');
function request(p,route,headers={}) {
  return new Promise((resolve,reject)=>{
    const req=http.get({host:'127.0.0.1',port:p,path:route,headers},res=>{
      const pieces=[];res.on('data',b=>pieces.push(b));
      res.on('end',()=>resolve({status:res.statusCode,headers:res.headers,body:Buffer.concat(pieces).toString()}));
      res.on('error',reject);
    });
    req.on('error',reject);req.setTimeout(5000,()=>req.destroy(new Error('timeout')));
  });
}
function launch(extra={}) {
  return new Promise((resolve,reject)=>{
    const child=spawn(process.execPath,[path.join(__dirname,'..','log-viewer.js')],{
      env:{PATH:process.env.PATH,LOG_DIR:root,HISTORY_FILE:file,LOG_VIEWER_HOST:'127.0.0.1',LOG_VIEWER_PORT:'0',...extra},
      stdio:['ignore','pipe','pipe']});
    children.push(child);
    const timer=setTimeout(()=>{child.kill();reject(new Error('startup'));},5000);
    let output='';child.stdout.on('data',b=>{
      output+=b;const m=output.match(/127\.0\.0\.1:(\d+)/);
      if(m){clearTimeout(timer);resolve(Number(m[1]));}
    });child.once('error',reject);
  });
}
async function json(route,p=port,headers={}) {
  const res=await request(p,route,headers);assert.equal(res.status,200,res.body);return JSON.parse(res.body);
}
function cursor(part) {return new URLSearchParams({offset:String(part.next_offset),generation:part.generation,anchor:part.anchor});}
function text(part){return Buffer.from(part.data,'base64').toString('utf8');}
before(async()=>{
  fs.mkdirSync(root);
  fs.writeFileSync(file,'');
  port=await launch();
  authPort=await launch({LOG_VIEWER_PASSWORD:'test-password',LOG_VIEWER_AUTH_MAX_FAILURES:'3'});
});
after(async()=>{
  await Promise.all(children.filter(c=>c.exitCode===null).map(c=>new Promise(resolve=>{c.once('exit',resolve);c.kill();})));
  fs.rmSync(dir,{recursive:true,force:true});
});

test('chunk initial puis inchangé : zéro données et position stable',async()=>{
  fs.writeFileSync(path.join(root,'live.log'),'initial');
  const first=await json('/api/chunk/live.log');
  assert.equal(text(first),'initial');assert.equal(first.reset,true);
  const next=await json('/api/chunk/live.log?'+cursor(first));
  assert.equal(next.data,'');assert.equal(next.reset,false);
  assert.equal(next.next_offset,first.next_offset);
});
test('append renvoie uniquement nouveaux octets',async()=>{
  fs.writeFileSync(path.join(root,'append.log'),'old');
  const first=await json('/api/chunk/append.log');
  fs.appendFileSync(path.join(root,'append.log'),'nouveau é');
  const next=await json('/api/chunk/append.log?'+cursor(first));
  assert.equal(text(next),'nouveau é');assert.equal(next.reset,false);
});
test('troncature et rewrite même longueur détectés',async()=>{
  fs.writeFileSync(path.join(root,'rewrite.log'),'old-content');
  const first=await json('/api/chunk/rewrite.log');
  fs.writeFileSync(path.join(root,'rewrite.log'),'new-content');
  const second=await json('/api/chunk/rewrite.log?'+cursor(first));
  assert.equal(second.reset,true);assert.equal(text(second),'new-content');
  fs.writeFileSync(path.join(root,'rewrite.log'),'new');
  assert.equal((await json('/api/chunk/rewrite.log?'+cursor(second))).reset,true);
});
test('remplacement inode déclenche reset',async()=>{
  const p=path.join(root,'replace.log');
  fs.writeFileSync(p,'first');const first=await json('/api/chunk/replace.log');
  fs.writeFileSync(p+'.tmp','second');fs.renameSync(p+'.tmp',p);
  const next=await json('/api/chunk/replace.log?'+cursor(first));
  assert.equal(next.reset,true);assert.notEqual(next.generation,first.generation);
});
test('gros fichier : première fenêtre et rattrapage bornés64KiB',async()=>{
  const p=path.join(root,'large.log');fs.writeFileSync(p,'x'.repeat(150000));
  const first=await json('/api/chunk/large.log');
  assert.equal(Buffer.from(first.data,'base64').length,65536);assert.equal(first.truncated,true);
  fs.appendFileSync(p,'y'.repeat(150000));
  let next=await json('/api/chunk/large.log?'+cursor(first));
  assert.equal(Buffer.from(next.data,'base64').length,65536);assert.equal(next.more,true);
  next=await json('/api/chunk/large.log?'+cursor(next));
  assert.equal(Buffer.from(next.data,'base64').length,65536);
  next=await json('/api/chunk/large.log?'+cursor(next));
  assert.equal(next.more,false);
});
test('UTF8 coupé : TextDecoder stream préserve caractère',async()=>{
  const p=path.join(root,'utf8.log');fs.writeFileSync(p,'x');
  const first=await json('/api/chunk/utf8.log');
  fs.appendFileSync(p,Buffer.concat([Buffer.alloc(65535,120),Buffer.from('é')]));
  const second=await json('/api/chunk/utf8.log?'+cursor(first));
  const third=await json('/api/chunk/utf8.log?'+cursor(second));
  const decoder=new TextDecoder();
  const result=decoder.decode(Buffer.from(second.data,'base64'),{stream:true})+decoder.decode(Buffer.from(third.data,'base64'),{stream:true});
  assert.equal(result,'x'.repeat(65535)+'é');
});
for(const query of ['offset=-1','offset=1.2','offset=01','offset=1&offset=2','offset=9007199254740992','generation='+('x'.repeat(101)),'anchor='+('x'.repeat(65))]) {
  test('curseur invalide refusé '+query.slice(0,40),async()=>assert.equal((await request(port,'/api/chunk/live.log?'+query)).status,400));
}
test('download exact contenu entier et headers sûrs',async()=>{
  const p=path.join(root,'download.log');const value='texte é\n'.repeat(20000);fs.writeFileSync(p,value);
  const res=await request(port,'/api/download/download.log');
  assert.equal(res.status,200);assert.equal(res.body,value);
  assert.equal(res.headers['content-disposition'],'attachment; filename="download.log"');
  assert.equal(Number(res.headers['content-length']),Buffer.byteLength(value));
  fs.writeFileSync(path.join(root,'empty.log'),'');
  assert.equal((await request(port,'/api/download/empty.log')).body,'');
});
test('download >64MiB refusé sans allocation massive',async()=>{
  const fd=fs.openSync(path.join(root,'oversize.log'),'w');fs.ftruncateSync(fd,64*1024*1024+1);fs.closeSync(fd);
  assert.equal((await request(port,'/api/download/oversize.log')).status,413);
});
test('chunk/download confinement symlinks et hardlinks',async()=>{
  const outside=path.join(dir,'secret');fs.writeFileSync(outside,'SECRET');
  fs.symlinkSync(outside,path.join(root,'link.log'));fs.linkSync(outside,path.join(root,'hard.log'));
  for(const route of ['chunk','download']) {
    for(const name of ['link.log','hard.log','%2e%2e%2fsecret.log']) {
      const res=await request(port,'/api/'+route+'/'+name);assert.ok([400,404].includes(res.status));assert.ok(!res.body.includes('SECRET'));
    }
  }
});
test('historique >16MiB valide : pagination et stats streaming fonctionnent',async()=>{
  const line=JSON.stringify({run_id:'large',started_at:new Date().toISOString(),outcome:'no_tasks',text:'x'.repeat(17000)})+'\n';
  fs.writeFileSync(file,line.repeat(1000));
  assert.ok(fs.statSync(file).size>16*1024*1024);
  const page=await json('/api/history-page?limit=3');
  assert.equal(page.records.length,3);assert.equal(page.next_offset,3);
  assert.equal((await json('/api/stats')).total_runs,1000);
  assert.equal((await json('/api/history?limit=2')).length,2);
});
test('pages sans doublons et 409 sur modification',async()=>{
  fs.writeFileSync(file,Array.from({length:7},(_,i)=>JSON.stringify({run_id:String(i)})+'\n').join(''));
  const first=await json('/api/history-page?limit=3');
  const second=await json('/api/history-page?limit=3&offset='+first.next_offset+'&snapshot='+first.snapshot);
  assert.deepEqual(first.records.map(r=>r.run_id),['6','5','4']);
  assert.deepEqual(second.records.map(r=>r.run_id),['3','2','1']);
  fs.appendFileSync(file,'{"run_id":"7"}\n');
  assert.equal((await request(port,'/api/history-page?offset=6&snapshot='+first.snapshot)).status,409);
});
test('filtres issue/repo/run/résultat + catalog et stats alignés',async()=>{
  const rows=[
    {run_id:'one',target_issue:9,started_at:new Date().toISOString(),outcome:'completed',repo_results:[{repo_name:'backend',status:'tests_oom'}],logs:[{name:'live.log',repo:'backend',issue:9}],memory_peak_bytes:12345,agentshield:{critical:2,high:3,blocked:1}},
    {run_id:'two',target_issue:10,started_at:new Date().toISOString(),outcome:'no_tasks',repo_results:[],logs:[{name:'append.log',repo:'frontend',issue:10}]}];
  fs.writeFileSync(file,rows.map(r=>JSON.stringify(r)+'\n').join(''));
  for(const filter of ['issue=9','repo=backend','run=one','result=tests_oom','q=backend']) {
    const page=await json('/api/history-page?'+filter);assert.equal(page.records.length,1);assert.equal(page.records[0].run_id,'one');
  }
  assert.deepEqual((await json('/api/log-catalog?issue=9')).map(e=>e.name),['live.log']);
  const stats=await json('/api/stats?repo=backend');
  assert.equal(stats.total_runs,1);assert.equal(stats.total_tests_oom,1);assert.equal(stats.total_shield_blocked,1);
});
test('paramètres pages/filtres invalides refusés',async()=>{
  for(const q of ['limit=501','offset=-1','offset=1000001','offset=1&offset=2','repo=x&repo=y','issue=%00','q='+('a'.repeat(201))]) {
    assert.equal((await request(port,'/api/history-page?'+q)).status,400);
  }
});
test('health minimal sans auth mais nouveaux endpoints protégés',async()=>{
  const health=await request(authPort,'/healthz');assert.equal(health.status,200);assert.deepEqual(JSON.parse(health.body),{status:'ok'});
  for(const route of ['/api/chunk/live.log','/api/download/live.log']) {
    assert.equal((await request(authPort,route)).status,401);
  }
  assert.equal((await request(authPort,'/api/chunk/live.log',{Authorization:auth})).status,200);
});
test('limiteur réel ignore XFF et bloque après budget même mot de passe correct',async()=>{
  assert.equal((await request(authPort,'/api/logs',{'X-Forwarded-For':'changed'})).status,401);
  const blocked=await request(authPort,'/api/logs',{Authorization:auth,'X-Forwarded-For':'other'});
  assert.equal(blocked.status,429);assert.equal(blocked.headers['retry-after'],'60');
  assert.equal((await request(authPort,'/healthz')).status,200);
});
test('historique record>1MiB et total>64MiB refusés',async()=>{
  fs.writeFileSync(file,JSON.stringify({text:'x'.repeat(1024*1024)})+'\n');
  assert.equal((await request(port,'/api/history-page')).status,413);
  const fd=fs.openSync(file,'w');fs.ftruncateSync(fd,64*1024*1024+1);fs.closeSync(fd);
  assert.equal((await request(port,'/api/stats')).status,413);
});