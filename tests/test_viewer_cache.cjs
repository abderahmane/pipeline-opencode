'use strict';
const {test,before,after}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),os=require('node:os');
const vm=require('node:vm'),http=require('node:http');
const root=fs.mkdtempSync(path.join(os.tmpdir(),'viewer-cache-'));
const logs=path.join(root,'logs'),history=path.join(root,'history');
fs.mkdirSync(logs);fs.writeFileSync(history,'');
const counts={read:0,dir:0};
const instrumentedFs=new Proxy(fs,{get(target,key){
  if(key==='readSync') return (...a)=>{counts.read++;return target.readSync(...a);};
  if(key==='readdirSync') return (...a)=>{counts.dir++;return target.readdirSync(...a);};
  return target[key];
}});
let now=Date.now();
class Clock extends Date {static now(){return now;}}
const context={require:n=>n==='fs'?instrumentedFs:require(n),Buffer,URL,Date:Clock,
  // on() : handlers SIGINT/SIGTERM (lot 83) — sans effet en VM.
  process:{env:{LOG_DIR:logs,HISTORY_FILE:history,LOG_VIEWER_HOST:'127.0.0.1',LOG_VIEWER_PORT:'0'},on(){}},
  console:{log(){},error(){}}};
let server,port;
before(async()=>{
  const text=fs.readFileSync(path.join(__dirname,'..','log-viewer.js'),'utf8');
  vm.runInNewContext(text+'\nthis.exposed={server,statsCache,metadataIndex};',context);
  server=context.exposed.server;
  await new Promise(resolve=>server.listening?resolve():server.once('listening',resolve));
  port=server.address().port;
});
after(async()=>{await new Promise(r=>server.close(r));fs.rmSync(root,{recursive:true,force:true});});
function request(route) {
  return new Promise((resolve,reject)=>{
    http.get({host:'127.0.0.1',port,path:route},res=>{
      let body='';res.on('data',b=>body+=b);res.on('end',()=>resolve({status:res.statusCode,body}));
    }).on('error',reject);
  });
}
async function json(route){const res=await request(route);assert.equal(res.status,200,res.body);return JSON.parse(res.body);}
function rows(records){fs.writeFileSync(history,records.map(r=>JSON.stringify(r)).join('\n')+'\n');}
function row(i,extras={}){return {run_id:'r'+i,started_at:new Date(now).toISOString(),outcome:'completed',
  tasks_ok:i,tasks_ko:0,repo_results:[{repo_name:'r'+i,status:'no_changes'}],
  logs:[{name:`${i}.log`,repo:'r'+i,issue:i}],...extras};}

test('catalogue partagé /logs et /catalog : un seul readdir et contrôle de metadata',async()=>{
  fs.writeFileSync(path.join(logs,'1.log'),'a');
  const before=counts.dir;
  assert.ok((await json('/api/logs')).includes('1.log'));
  assert.equal((await json('/api/log-catalog')).find(e=>e.name==='1.log').size,1);
  await json('/api/logs');
  assert.equal(counts.dir-before,1);
});
test('création/suppression invalide sans attendre TTL',async()=>{
  fs.writeFileSync(path.join(logs,'new.log'),'x');
  assert.ok((await json('/api/logs')).includes('new.log'));
  fs.unlinkSync(path.join(logs,'new.log'));
  assert.ok(!(await json('/api/logs')).includes('new.log'));
});
test('taille fichier modifiée rafraîchie après 1s sans caches des octets',async()=>{
  await json('/api/log-catalog');
  fs.appendFileSync(path.join(logs,'1.log'),'fresh');
  now+=1001;
  assert.equal((await json('/api/log-catalog')).find(e=>e.name==='1.log').size,6);
  const part=await json('/api/chunk/1.log');
  assert.equal(Buffer.from(part.data,'base64').toString(),'afresh');
});
test('stats identiques sans nouvelle lecture disque, filtres partagent index',async()=>{
  rows([row(1),row(2)]);counts.read=0;
  assert.equal((await json('/api/stats')).total_runs,2);
  const reads=counts.read;
  assert.ok(reads>0);
  assert.equal((await json('/api/stats')).total_runs,2);
  assert.equal((await json('/api/stats?repo=r2')).total_tasks_ok,2);
  assert.equal((await json('/api/stats?issue=1')).total_tasks_ok,1);
  await json('/api/log-catalog?repo=r1');
  assert.equal(counts.read,reads);
});
test('append historique invalide index et résultats immédiatement',async()=>{
  fs.appendFileSync(history,JSON.stringify(row(3))+'\n');
  assert.equal((await json('/api/stats')).total_runs,3);
  assert.equal((await json('/api/stats?run=r3')).total_tasks_ok,3);
});
test('replace inode détecté même taille/mtime conservés',async()=>{
  const previous=fs.statSync(history);
  const temp=history+'.tmp';
  fs.writeFileSync(temp,JSON.stringify(row(8))+'\n');
  fs.utimesSync(temp,previous.atime,previous.mtime);
  fs.renameSync(temp,history);
  assert.equal((await json('/api/stats')).total_runs,1);
  assert.equal((await json('/api/stats')).total_tasks_ok,8);
});
test('réécriture même longueur : données propres au test, remplacement atomique (lot 80)',async()=>{
  // Lot 80 : l'ancienne forme de ce test réécrivait EN PLACE un fichier de la
  // même taille que celui laissé par le test précédent (row(8) partagé) — quand
  // la résolution de mtime ne montrait pas la réécriture, la signature du
  // fichier semblait inchangée et l'ancien résumé restait servi (flocon réel).
  // Deux durcissements, comme demandé :
  //   1. des données SÉPARÉES du test précédent (row(18), jamais row(8)) ;
  //   2. le remplacement ATOMIQUE du producteur réel (history.py : temp dans le
  //      même dossier puis os.replace) — un nouvel inode est détecté même si
  //      taille et mtime ne disent rien.
  rows([row(18)]);
  await json('/api/stats');
  const previous=fs.statSync(history);
  const temp=history+'.tmp';
  fs.writeFileSync(temp,(JSON.stringify(row(18)).replace('"tasks_ok":18','"tasks_ok":19'))+'\n');
  fs.utimesSync(temp,previous.atime,previous.mtime);   // pire cas : mtime recopié
  fs.renameSync(temp,history);
  assert.equal((await json('/api/stats')).total_tasks_ok,19);
});
test('expiration stats recalcule temps, sans relire metadata',async()=>{
  rows([row(1,{started_at:new Date(now-7*86400*1000+500).toISOString()})]);
  assert.equal((await json('/api/stats')).total_runs,1);
  const reads=counts.read;
  now+=1001;
  assert.equal((await json('/api/stats')).total_runs,0);
  assert.equal(counts.read,reads);
});
test('q retrouve champs non conservés dans index, pas de faux négatif',async()=>{
  rows([row(1,{notes:'hidden needle text'})]);
  await json('/api/stats');
  assert.equal((await json('/api/stats?q=needle')).total_runs,1);
  assert.equal((await json('/api/stats?q=absent')).total_runs,0);
});
test('LRU stats reste plafonné à 32 requêtes distinctes',async()=>{
  for(let i=0;i<50;i++) await json('/api/stats?repo=repo'+i);
  assert.ok(context.exposed.statsCache.size<=32);
});
test('index trop volumineux : fallback streaming complet sans omission',async()=>{
  const records=Array.from({length:10100},(_,i)=>row(i));
  rows(records);
  assert.equal((await json('/api/stats')).total_runs,10100);
  const reads=counts.read;
  assert.equal((await json('/api/stats?run=r10099')).total_runs,1);
  assert.ok(counts.read>reads);
});
test('historique absent puis présent, pas de cache négatif permanent',async()=>{
  fs.unlinkSync(history);
  assert.equal((await json('/api/stats')).total_runs,0);
  rows([row(1)]);
  assert.equal((await json('/api/stats')).total_runs,1);
});
test('cache chaud ne permet pas de lire fichier remplacé par lien',async()=>{
  const target=path.join(root,'secret');
  fs.writeFileSync(target,'secret');
  await json('/api/log-catalog');
  fs.unlinkSync(path.join(logs,'1.log'));fs.symlinkSync(target,path.join(logs,'1.log'));
  assert.equal((await request('/api/chunk/1.log')).status,404);
  assert.equal((await request('/api/download/1.log')).status,404);
  assert.ok(!(await json('/api/logs')).includes('1.log'));
});
test('historique remplacé par symlink refusé malgré index chaud',async()=>{
  await json('/api/stats');
  fs.unlinkSync(history);fs.symlinkSync(path.join(root,'secret'),history);
  assert.equal((await request('/api/stats')).status,404);
  fs.unlinkSync(history);rows([row(4)]);
  assert.equal((await json('/api/stats')).total_tasks_ok,4);
});
test('invalidation respecte résultat OOM et métriques AgentShield',async()=>{
  rows([row(1,{memory_peak_bytes:4096,agentshield:{critical:2,high:3,blocked:1},
    repo_results:[{repo_name:'r1',status:'tests_oom'}]})]);
  const stats=await json('/api/stats?result=tests_oom');
  assert.equal(stats.total_tests_oom,1);
  assert.equal(stats.max_memory_peak_bytes,4096);
  assert.equal(stats.total_shield_critical,2);
  assert.equal(stats.total_shield_high,3);
});