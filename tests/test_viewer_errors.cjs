'use strict';
const { test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');
const { spawn } = require('node:child_process');

let child, client, port;
const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'viewer-ui-'));
const runA = 'a'.repeat(32);
const runB = 'b'.repeat(32);
const fileA = 'run-' + runA + '-issue9-12345678-12345678.log';
const fileB = 'run-' + runB + '-issue9-12345678-12345678.log';

function get(route) {
  return new Promise((resolve, reject) => {
    http.get({ host: '127.0.0.1', port, path: route }, res => {
      let body = '';
      res.on('data', b => body += b);
      res.on('end', () => resolve({ status: res.statusCode, body }));
    }).on('error', reject);
  });
}
before(async () => {
  fs.mkdirSync(path.join(dir, '.pipeline-logs'));
  fs.writeFileSync(path.join(dir, '.pipeline-logs', fileA), 'first');
  fs.writeFileSync(path.join(dir, '.pipeline-logs', fileB), 'second');
  fs.writeFileSync(path.join(dir, '.pipeline-logs', '9.log'), 'legacy');
  fs.writeFileSync(path.join(dir, 'history'), JSON.stringify({run_id:runA, logs:[{name:fileA}], repo_results:[]}) + '\n');
  child = spawn(process.execPath, [path.join(__dirname, '..', 'log-viewer.js')], {
    env: {PATH:process.env.PATH, DATA_DIR:dir, HISTORY_FILE:path.join(dir,'history'),
      LOG_VIEWER_PORT:'0', LOG_VIEWER_HOST:'127.0.0.1'}, stdio:['ignore','pipe','pipe'],
  });
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Startup timeout')), 5000);
    child.once('error', reject);
    let output = '';
    child.stdout.on('data', b => {
      output += b;
      const match = output.match(/127\.0\.0\.1:(\d+)/);
      if (match) { port = Number(match[1]); clearTimeout(timer); resolve(); }
    });
  });
  const html = await get('/');
  assert.equal(html.status, 200);
  client = html.body.match(/<script[^>]*>([\s\S]*?)<\/script>/)[1];
});
after(async () => {
  if (child && child.exitCode === null) {
    await new Promise(resolve => { child.once('exit', resolve); child.kill(); });
  }
  fs.rmSync(dir, {recursive:true, force:true});
});

function response(data, status=200, text='fresh output') {
  if (data && typeof data==='object' && !Array.isArray(data) && !('records' in data) && !('total_runs' in data)) {
    data={generation:'g',anchor:'a'.repeat(64),next_offset:Buffer.byteLength(text),reset:true,more:false,data:Buffer.from(text).toString('base64'),...data};
  }
  return {ok:status>=200 && status<300, status, json:async()=>data, text:async()=>text};
}
function dom() {
  const elements = new Map();
  function element() {
    const obj = {textContent:'', innerHTML:'', className:'view active', hidden:false,
      children:[], scrollTop:0, clientHeight:1, scrollHeight:1,
      appendChild(el) { this.children.push(el); }, onclick:null};
    return obj;
  }
  return {elements, get(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  }, element};
}
async function flush() { for (let i=0;i<5;i++) await new Promise(resolve => setImmediate(resolve)); }
async function harness(options={}) {
  const d = dom();
  let handler = options.handler || (url => response(url.startsWith('api/logs') ? [] : url.startsWith('api/history') ? [] : {}));
  const calls = [], timers = [];
  const ctx = vm.createContext({
    TextDecoder, atob, AbortController, setTimeout, clearTimeout,
    window:{addEventListener(){}},
    document: {hidden:false, addEventListener(){}, getElementById:id=>d.get(id), createElement:()=>d.element(), querySelectorAll:()=>[]},
    location:{search:options.search || '', pathname:'/prefix/'}, history:{replaceState(...args){ calls.push(['replace',args[2]]); }},
    URL, URLSearchParams, setInterval(fn){timers.push(fn);},
    fetch:async (url, config) => {calls.push([url,config]); let res=await handler(url,config);
      if(res.ok && url.startsWith('api/history-page') && res.json) {
        const original=res.json;
        res={...res,json:async()=>{const x=await original();return Array.isArray(x)?{records:x,snapshot:'snap',next_offset:null}:x;}};
      }
      if(res.ok && url.startsWith('api/log-catalog') && res.json) {
        const original=res.json;
        res={...res,json:async()=>{const x=await original();return Array.isArray(x)?x.map(e=>typeof e==='string'?{name:e}:e):x;}};
      }
      return res;},
  });
  vm.runInContext(client, ctx);
  await flush();
  return {d, ctx, calls, timers, setHandler(h){handler=h;},
    run:code=>vm.runInContext(code,ctx)};
}

test('HTTP réel : nouveaux noms et legacy restent accessibles et manifest est renvoyé', async () => {
  assert.equal((await get('/api/log/' + fileA)).body, 'first');
  assert.equal((await get('/api/log/9.log')).body, 'legacy');
  const records = JSON.parse((await get('/api/history')).body);
  assert.equal(records[0].logs[0].name,fileA);
});

for (const [status,fragment] of [[401,'Accès refusé'],[403,'Accès refusé'],[404,'absent ou supprimé'],
  [413,'1 MiB'],[500,'Serveur indisponible'],[503,'Serveur indisponible'],[400,'HTTP 400']]) {
  test('contenu HTTP '+status+' : message sûr et bouton Réessayer', async () => {
    const h=await harness();
    h.setHandler(()=>response({},status,'<script>private proxy details</script>'));
    h.run("current='9.log'");
    await h.run('refreshContent()');
    const panel=h.d.get('content-error');
    assert.ok(panel.textContent.includes(fragment));
    assert.equal(panel.hidden,false);
    assert.equal(h.d.get('content').textContent,'');
    assert.ok(!panel.textContent.includes('private proxy'));
    assert.equal(panel.children.at(-1).textContent,'Réessayer');
    h.setHandler(()=>response({},200,'restored'));
    await panel.children.at(-1).onclick();
    assert.equal(h.d.get('content').textContent,'restored');
    assert.equal(panel.hidden,true);
  });
}
for (const [scope,code,fragment] of [
  ['list','refreshList()', 'Accès refusé'],
  ['stats','refreshStats()', 'Enregistrement historique trop volumineux'],
  ['history','refreshHistory()', 'Serveur indisponible'],
]) {
  test('erreur '+scope+' affichée et récupérable indépendamment',async()=>{
    const h=await harness();
    h.setHandler(url=>url.startsWith('api/stats')?response({},413):response([],scope==='list'?401:503));
    await h.run(code); await flush();
    const panel=h.d.get(scope+'-error');
    assert.ok(panel.textContent.includes(fragment));
    h.setHandler(url=>response(url.startsWith('api/stats')?{}:[]));
    await panel.children.at(-1).onclick(); await flush();
    assert.equal(panel.hidden,true);
  });
}
test('panne réseau pas de rejet non géré ni contenu ancien trompeur',async()=>{
  const h=await harness();
  h.d.get('content').textContent='stale';
  h.run("current='9.log'");
  h.setHandler(()=>{throw new Error('<SECRET>');});
  await h.run('refreshContent()');
  assert.equal(h.d.get('content').textContent,'');
  assert.match(h.d.get('content-error').textContent,/problème réseau/);
  assert.ok(!h.d.get('content-error').textContent.includes('SECRET'));
});
test('réponse JSON invalide affiche erreur',async()=>{
  const h=await harness();
  h.setHandler(()=>({ok:true,status:200,json:async()=>{throw new SyntaxError('secret');}}));
  await h.run('refreshHistory()');await flush();
  assert.match(h.d.get('history-error').textContent,/Réponse invalide/);
});
test('liste invalide affiche message sans être rendue',async()=>{
  const h=await harness();
  h.setHandler(()=>response({evil:'<img>'}));
  await h.run('refreshList()');
  assert.match(h.d.get('list-error').textContent,/Liste de logs invalide/);
});
test('filtre run ne sélectionne pas un autre run',async()=>{
  const h=await harness({search:'?run='+runA,handler:url=>response(url.startsWith('api/log-catalog')?[fileB,fileA,'9.log']:[],200,'a')});
  assert.equal(h.d.get('list').children.length,1);
  // Rendu du nom : span dédié (suivi d'une ligne secondaire date/size depuis le lot 57).
  assert.ok(h.d.get('list').children[0].innerHTML.includes('<span class="log-name">'+fileA+'</span>'));
  assert.equal(h.run('current'),fileA);
});
test('filtre run vide ne sélectionne aucun log étranger',async()=>{
  const h=await harness({search:'?run='+runA,handler:url=>response(url.startsWith('api/log-catalog')?[fileB]:[])});
  assert.equal(h.run('current'),null);
  assert.match(h.d.get('current').textContent,/Aucun log disponible pour ce run/);
});
test('historique liens safe et labels échappés ; legacy sans lien inventé',async()=>{
  const h=await harness();
  const rendered=h.run('recordLogsHtml('+JSON.stringify({logs:[
    {name:fileA,repo:'<img src=x onerror=1>'},{name:'../secret.log'},{name:'<script>.log'}]})+')');
  assert.ok(rendered.includes('?log='+fileA));
  assert.ok(rendered.includes('&lt;img'));
  assert.ok(!rendered.includes('<img'));
  assert.ok(!rendered.includes('../secret'));
  assert.match(h.run('recordLogsHtml({run_id:"legacy"})'),/ancien run/);
});
test('chemin relatif API conservant préfixe reverse proxy',async()=>{
  const h=await harness();
  await h.run('refreshHistory()');await flush();
  const urls=h.calls.filter(c=>typeof c[0]==='string').map(c=>c[0]);
  assert.ok(urls.every(u=>!u.startsWith('/')));
  assert.ok(urls.some(u=>u.startsWith('api/history-page?')));
});
test('suppression de fichier sélectionné efface contenu et explique',async()=>{
  const h=await harness();
  h.run("current='9.log'");
  h.d.get('content').textContent='old';
  h.setHandler(()=>response([]));
  await h.run('refreshList()');
  assert.equal(h.d.get('content').textContent,'');
  assert.match(h.d.get('content-error').textContent,/absent ou supprimé/);
});
test('requêtes concurrentes de contenu non doublées',async()=>{
  const h=await harness();
  let resolve,count=0;
  h.setHandler(()=>{count++;return new Promise(r=>resolve=r);});
  h.run("current='9.log'");
  const pending=h.run('refreshContent()');
  await h.run('refreshContent()');
  assert.equal(count,1);
  resolve(response({},200,'ok'));
  await pending;
  assert.equal(h.run("busy.size"),0);
});
test('ancienne réponse ne remplace pas nouvelle sélection',async()=>{
  const h=await harness();
  let resolve;
  h.setHandler(url=>url.includes('/9.log?')?new Promise(r=>resolve=r):response({},200,'new'));
  h.run("current='9.log'");
  const pending=h.run('refreshContent()');
  h.run("current='10.log'");
  resolve(response({},200,'old'));
  await pending;await flush();
  assert.equal(h.d.get('content').textContent,'new');
});test('pause arrête requêtes et reprise garde curseur sans télécharger ancien contenu',async()=>{
  const h=await harness();
  h.run("current='9.log'");
  await h.run('refreshContent()');
  const count=h.calls.length;
  h.d.get('pause').onclick();
  assert.equal(h.run('paused'),true);
  await h.run('refreshContent()');
  assert.equal(h.calls.length,count);
  h.setHandler(()=>response({reset:false,data:Buffer.from('extra').toString('base64'),next_offset:20}));
  h.d.get('pause').onclick();await flush();
  assert.equal(h.run('paused'),false);
  assert.ok(h.calls.at(-1)[0].includes('offset='));
  assert.ok(h.d.get('content').textContent.endsWith('extra'));
});
test('log inchangé ne duplique pas affichage',async()=>{
  const h=await harness();
  h.run("current='9.log'");
  await h.run('refreshContent()');
  const before=h.d.get('content').textContent;
  h.setHandler(()=>response({reset:false,data:'',next_offset:before.length}));
  await h.run('refreshContent()');
  assert.equal(h.d.get('content').textContent,before);
});
test('reset de génération remplace et non concatène la fenêtre',async()=>{
  const h=await harness();
  h.run("current='9.log'");
  await h.run('refreshContent()');
  h.setHandler(()=>response({reset:true,generation:'new'},200,'new text'));
  await h.run('refreshContent()');
  assert.equal(h.d.get('content').textContent,'new text');
});
test('fenêtre affichage reste bornée',async()=>{
  const h=await harness();
  h.run("current='9.log'");
  h.setHandler(()=>response({},200,'x'.repeat(1024*1024+100)));
  await h.run('refreshContent()');
  assert.ok(h.run('logText.length')<1024*1024+100);
  assert.match(h.d.get('content').textContent,/affichage tronqué/);
});
test('recherche dans fenêtre échappe HTML et surligne texte seulement',async()=>{
  const h=await harness();
  h.run("logText='<img src=x onerror=alert(1)> test TEST';");
  h.d.get('log-search').value='test';
  h.d.get('log-search').oninput();
  assert.ok(h.d.get('content').innerHTML.includes('<mark>test</mark>'));
  assert.ok(h.d.get('content').innerHTML.includes('<mark>TEST</mark>'));
  assert.ok(!h.d.get('content').innerHTML.includes('<img'));
  assert.match(h.d.get('search-count').textContent,/2 occurrence/);
  h.d.get('log-search').value='<img';
  h.d.get('log-search').oninput();
  assert.ok(h.d.get('content').innerHTML.includes('<mark>&lt;img</mark>'));
});
test('recherche vide restitue texte original sans HTML actif',async()=>{
  const h=await harness();
  h.run("logText='<b>literal</b>';");
  h.d.get('log-search').value='';
  h.d.get('log-search').oninput();
  assert.equal(h.d.get('content').textContent,'<b>literal</b>');
});
test('download adresse relative du fichier réellement sélectionné',async()=>{
  const h=await harness();
  h.run("current='9.log'");
  await h.run('refreshContent()');
  assert.equal(h.d.get('download').href,'api/download/9.log');
  assert.equal(h.d.get('download').hidden,false);
});
test('métriques mémoire OOM Shield effectivement affichées',async()=>{
  const h=await harness();
  h.setHandler(()=>response({total_runs:1,max_memory_peak_bytes:2097152,avg_memory_peak_bytes:1048576,total_tests_oom:3,
    shield_runs:4,total_shield_critical:5,total_shield_high:6,total_shield_blocked:7,success_rate:100}));
  await h.run('refreshStats()');
  const html=h.d.get('stats-cards').innerHTML;
  for(const label of ['Pic mémoire max','Pic mémoire moyen','Tests OOM','Runs AgentShield','Shield critiques','Shield élevés','Shield bloqués']) {
    assert.ok(html.includes(label));
  }
  assert.ok(html.includes('2.00 MiB'));assert.ok(html.includes('1.00 MiB'));
});
test('filtres appliqués aux demandes liste histoire stats',async()=>{
  const h=await harness();
  h.d.get('filter-issue').value='9';h.d.get('filter-repo').value='backend';
  h.setHandler(url=>response(url.startsWith('api/stats')?{total_runs:0}:[]));
  h.d.get('filter-apply').onclick();await flush();
  for(const prefix of ['api/log-catalog?','api/history-page?','api/stats?']) {
    const call=h.calls.findLast(c=>typeof c[0]==='string'&&c[0].startsWith(prefix));
    assert.ok(call[0].includes('issue=9'));assert.ok(call[0].includes('repo=backend'));
  }
});
test('pagination suivante conserve snapshot puis première page efface curseur',async()=>{
  const h=await harness();
  h.setHandler(url=>response(url.startsWith('api/history')?{records:[],snapshot:'s',next_offset:50}:{total_runs:0}));
  await h.run('refreshHistory()');await flush();
  h.d.get('page-next').onclick();await flush();
  const url=h.calls.findLast(c=>typeof c[0]==='string'&&c[0].startsWith('api/history-page'))[0];
  assert.ok(url.includes('offset=50'));assert.ok(url.includes('snapshot=s'));
  h.d.get('page-first').onclick();await flush();
  const first=h.calls.findLast(c=>typeof c[0]==='string'&&c[0].startsWith('api/history-page'))[0];
  assert.ok(first.includes('offset=0'));assert.ok(!first.includes('snapshot='));
});
test('historique mutation409 message explicite, première page récupérable',async()=>{
  const h=await harness();
  h.setHandler(url=>response({},url.startsWith('api/history')?409:200));
  await h.run('refreshHistory()');await flush();
  assert.match(h.d.get('history-error').textContent,/première page/);
  h.setHandler(url=>response(url.startsWith('api/history')?{records:[],snapshot:'next',next_offset:null}:{total_runs:0}));
  h.d.get('page-first').onclick();await flush();
  assert.equal(h.d.get('history-error').hidden,true);
});
test('limitation auth429 indiquée et pas confondue avec serveur absent',async()=>{
  const h=await harness();h.run("current='9.log'");
  h.setHandler(()=>response({},429));
  await h.run('refreshContent()');
  assert.match(h.d.get('content-error').textContent,/Trop de tentatives/);
});
test('pause pendant réponse tardive ne modifie pas affichage ni curseur',async()=>{
  const h=await harness();
  h.run("current='9.log'");
  let resolve;h.setHandler(()=>new Promise(r=>resolve=r));
  const pending=h.run('refreshContent()');
  h.d.get('pause').onclick();
  resolve(response({},200,'late'));
  await pending;
  assert.equal(h.d.get('content').textContent,'');
  assert.equal(h.run('logCursor'),null);
});
test('UTF8 deux chunks via DOM conserve caractère accentué',async()=>{
  const h=await harness();h.run("current='9.log'");
  h.setHandler(()=>response({reset:true,data:Buffer.from([0xc3]).toString('base64'),next_offset:1}));
  await h.run('refreshContent()');
  h.setHandler(()=>response({reset:false,data:Buffer.from([0xa9]).toString('base64'),next_offset:2}));
  await h.run('refreshContent()');
  assert.equal(h.d.get('content').textContent,'é');
});