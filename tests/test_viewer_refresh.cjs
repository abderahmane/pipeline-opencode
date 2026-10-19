'use strict';
const {test,before}=require('node:test');
const assert=require('node:assert/strict'), path=require('node:path');
const {servedClient,harness,response,chunk,flush}=require('./viewer_refresh_harness.cjs');
let client;
before(async()=>{client=await servedClient(path.join(__dirname,'..'));});
async function setup(){const h=await harness(client);h.run("current='9.log'");return h;}

for(const mode of ['fetch','json']) {
  test('délai10s couvre '+mode+' bloqué, libère ticket, abort et Réessayer',async()=>{
    const h=await setup();
    h.setHandler(()=>mode==='fetch'?new Promise(()=>{}):{ok:true,status:200,json:()=>new Promise(()=>{})});
    const pending=h.run('refreshContent()');await flush();
    assert.equal(h.run("busy.has('content')"),true);
    const signal=h.calls.at(-1).config.signal;
    await h.tick(9999);assert.equal(signal.aborted,false);
    await h.tick(1);await pending;
    assert.equal(signal.aborted,true);assert.equal(h.run('busy.size'),0);
    assert.match(h.get('content-error').textContent,/Délai dépassé/);
    h.setHandler(()=>chunk('recovered'));
    await h.get('content-error').children.at(-1).onclick();
    assert.equal(h.get('content').textContent,'recovered');assert.equal(h.deadlines.size,0);
    await h.close();
  });
}
test('réponse tardive après timeout ne remplace pas la réponse récupérée',async()=>{
  const h=await setup();let resolve;
  h.setHandler(()=>new Promise(r=>resolve=r));
  const p=h.run('refreshContent()');await flush();await h.tick(10000);await p;
  h.setHandler(()=>chunk('recovered'));await h.run('refreshContent()');
  resolve(chunk('late'));await flush();
  assert.equal(h.get('content').textContent,'recovered');await h.close();
});
test('sélection annule vieux fetch ignorante abort, sans bloquer nouvelle sélection',async()=>{
  const h=await setup();let resolve;
  h.setHandler(url=>url.includes('/9.log?')?new Promise(r=>resolve=r):url.startsWith('api/chunk')?chunk('new log'):response([{name:'10.log'}]));
  const p=h.run('refreshContent()');await flush();
  const oldSignal=h.calls.at(-1).config.signal;
  h.run("selectLog('10.log')");await flush();await p;
  assert.equal(oldSignal.aborted,true);assert.equal(h.get('content').textContent,'new log');
  resolve(chunk('old log'));await flush();
  assert.equal(h.get('content').textContent,'new log');await h.close();
});
test('fin du vieux ticket ne libère pas le verrou du nouveau contenu',async()=>{
  const h=await setup();
  h.setHandler(()=>new Promise(()=>{}));
  const old=h.run('refreshContent()');await flush();
  h.run("current='10.log'");
  const next=h.run('refreshContent()');await flush();await old;
  assert.equal(h.run("busy.has('content')"),true);
  await h.hidden(true);await next;
  assert.equal(h.run('busy.size'),0);
});
test('filtres annulent liste/historique/stats et anciennes erreurs ne réapparaissent pas',async()=>{
  const h=await setup(), late=[];
  h.setHandler(()=>new Promise((resolve,reject)=>late.push({resolve,reject})));
  const list=h.run('refreshList()'),history=h.run('refreshHistory()');await flush();
  const previous=h.calls.slice(-3).map(c=>c.config.signal);
  h.setHandler(url=>response(url.startsWith('api/stats')?{total_runs:42}:url.startsWith('api/history')?
    {records:[],snapshot:'filtered',next_offset:null}:[]));
  h.get('filter-repo').value='backend';h.get('filter-apply').onclick();
  await flush();await Promise.all([list,history]);
  assert.ok(previous.every(s=>s.aborted));
  for(const item of late)item.reject(new Error('private details'));await flush();
  assert.equal(h.get('history-error').hidden,true);
  assert.ok(h.get('stats-cards').innerHTML.includes('42'));
  assert.ok(h.calls.slice(-3).every(c=>c.url.includes('repo=backend')));
  await h.close();
});
test('nouvelle période stats remplace demande ancienne sans attendre10s',async()=>{
  const h=await setup();let resolve;
  h.setHandler(()=>new Promise(r=>resolve=r));
  const old=h.run('refreshStats()');await flush();const signal=h.calls.at(-1).config.signal;
  h.setHandler(()=>response({total_runs:30}));h.run('statsDays=30');
  await h.run('refreshStats()');await old;
  assert.equal(signal.aborted,true);assert.match(h.get('stats-cards').innerHTML,/30j/);
  resolve(response({total_runs:7}));await flush();
  assert.match(h.get('stats-cards').innerHTML,/30j/);await h.close();
});
test('changement de page annule historique ancien et conserve nouveau snapshot',async()=>{
  const h=await setup();let resolve;
  h.setHandler(url=>url.startsWith('api/history')?new Promise(r=>resolve=r):response({total_runs:0}));
  const old=h.run('refreshHistory()');await flush();
  h.setHandler(url=>response(url.startsWith('api/history')?{records:[],snapshot:'new',next_offset:null}:{total_runs:0}));
  h.run("historyOffset=50;historySnapshot='old'");
  await h.run('refreshHistory()');await old;
  resolve(response({records:[],snapshot:'late',next_offset:100}));await flush();
  assert.equal(h.run('historySnapshot'),'new');assert.equal(h.run('historyNext'),null);await h.close();
});
test('pause annule demande, sans erreur et sans perdre curseur précédent',async()=>{
  const h=await setup();h.setHandler(()=>chunk('first'));await h.run('refreshContent()');
  const offset=h.run('logCursor.next_offset');
  h.setHandler(()=>new Promise(()=>{}));const p=h.run('refreshContent()');await flush();
  const signal=h.calls.at(-1).config.signal;h.get('pause').onclick();await p;
  assert.equal(signal.aborted,true);assert.equal(h.run('logCursor.next_offset'),offset);
  assert.equal(h.get('content-error').hidden,true);
  h.setHandler(()=>chunk('extra',{reset:false,next_offset:10}));h.get('pause').onclick();await flush();
  assert.equal(h.get('content').textContent,'firstextra');await h.close();
});
test('onglet initialement masqué ne lance aucune requête',async()=>{
  const h=await harness(client,{hidden:true});assert.equal(h.calls.length,0);
  await h.poll();assert.equal(h.calls.length,0);
  await h.hidden(false);assert.ok(h.calls.length>0);await h.close();
});
test('masquage annule4panneaux et ne transforme pas annulation en erreur',async()=>{
  const h=await setup();h.setHandler(()=>new Promise(()=>{}));
  const list=h.run('refreshList()'), content=h.run('refreshContent()'), history=h.run('refreshHistory()');
  await flush();const signals=h.calls.slice(-4).map(c=>c.config.signal);
  await h.hidden(true);await Promise.all([list,content,history]);
  assert.ok(signals.every(s=>s.aborted));assert.equal(h.run('busy.size'),0);
  assert.equal(h.run('failures.size'),0);
  const count=h.calls.length;await h.poll();await h.tick(30000);
  assert.equal(h.calls.length,count);
});
test('visibilité restaure vue active seulement, pause utilisateur et curseur conservés',async()=>{
  const h=await setup();h.setHandler(url=>url.startsWith('api/chunk')?chunk('first'):response([{name:'9.log'}]));
  await h.run('refreshContent()');h.get('pause').onclick();await h.hidden(true);
  const count=h.calls.length;await h.hidden(false);
  assert.equal(h.run('paused'),true);assert.equal(h.run('logText'),'first');
  assert.ok(h.calls.slice(count).every(c=>c.url.startsWith('api/log-catalog')));
  h.setHandler(url=>response(url.startsWith('api/history')?{records:[],snapshot:'s',next_offset:null}:{total_runs:0}));
  h.run("switchView('history')");await flush();await h.hidden(true);
  const start=h.calls.length;await h.hidden(false);
  assert.ok(h.calls.slice(start).every(c=>c.url.startsWith('api/history')||c.url.startsWith('api/stats')));
  await h.close();
});
test('navigation vers Historique annule log en cours et supprime polling logs',async()=>{
  const h=await setup();
  h.setHandler(url=>url.startsWith('api/chunk')?new Promise(()=>{}):response(url.startsWith('api/history')?
    {records:[],snapshot:'s',next_offset:null}:{total_runs:0}));
  const p=h.run('refreshContent()');await flush();const signal=h.calls.at(-1).config.signal;
  h.run("switchView('history')");await p;await flush();
  assert.equal(signal.aborted,true);const count=h.calls.length;
  await h.poll();
  assert.ok(h.calls.slice(count).every(c=>!c.url.startsWith('api/chunk')&&!c.url.startsWith('api/log-catalog')));
  await h.close();
});
test('backoff exponentiel2/4/8/16/30s puis succès réinitialise le panneau',async()=>{
  const h=await setup();h.setHandler(()=>{throw new Error('SECRET');});
  for(const wait of [2000,4000,8000,16000,30000,30000]){
    await h.run('refreshContent(false)');
    const count=h.calls.length;
    await h.tick(wait-1);await h.run('refreshContent(false)');assert.equal(h.calls.length,count);
    await h.tick(1);
  }
  h.setHandler(()=>chunk('recovered'));await h.run('refreshContent(false)');
  assert.equal(h.run("retryStates.has('content')"),false);await h.close();
});
test('retry manuel contourne backoff réseau mais pas Retry-After serveur',async()=>{
  const h=await setup();h.setHandler(()=>response({},503,{'Retry-After':'60'}));
  await h.run('refreshContent()');const count=h.calls.length;
  await h.get('content-error').children.at(-1).onclick();assert.equal(h.calls.length,count);
  await h.tick(59999);await h.run('refreshContent()');assert.equal(h.calls.length,count);
  await h.tick(1);h.setHandler(()=>chunk('recovered'));
  await h.get('content-error').children.at(-1).onclick();assert.equal(h.get('content').textContent,'recovered');
  await h.close();
});
for(const value of ['bad-value','-10']) {
  test('Retry-After invalide ignoré et pas de blocage infini : '+value,async()=>{
    const h=await setup();h.setHandler(()=>response({},429,{'Retry-After':value}));
    await h.run('refreshContent()');assert.equal(h.run("retryStates.get('content').serverUntil-Date.now()"),0);
    await h.close();
  });
}
test('Retry-After date et grande durée valides plafonnés5min',async()=>{
  const h=await setup();
  h.setHandler(()=>response({},503,{'Retry-After':new Date(Date.parse('2026-10-10T15:41:00Z')).toUTCString()}));
  await h.run('refreshContent()');assert.equal(h.run("retryStates.get('content').serverUntil-Date.now()"),60000);
  await h.tick(60000);h.setHandler(()=>response({},503,{'Retry-After':'999999999999999999999999999999999999999999'}));
  await h.run('refreshContent()');assert.equal(h.run("retryStates.get('content').serverUntil-Date.now()"),300000);
  await h.close();
});
test('backoff indépendant : panne contenu ne bloque ni catalogue ni stats',async()=>{
  const h=await setup();h.setHandler(()=>response({},500));await h.run('refreshContent()');
  h.setHandler(url=>response(url.startsWith('api/stats')?{total_runs:1}:[{name:'9.log'}]));
  const count=h.calls.length;await h.run('refreshList(false)');await h.run('refreshStats(false)');await flush();
  assert.ok(h.calls.slice(count).some(c=>c.url.startsWith('api/stats')));
  assert.ok(!h.calls.slice(count).some(c=>c.url.startsWith('api/chunk')));
  await h.close();
});
test('succès et annulation nettoient timers et ne laissent aucune promesse rejetée non gérée',async()=>{
  const h=await setup();h.setHandler(()=>chunk('ok'));await h.run('refreshContent()');
  assert.equal(h.deadlines.size,0);
  h.setHandler(()=>new Promise(()=>{}));const p=h.run('refreshContent()');await flush();
  await h.windowEvent('pagehide');await p;assert.equal(h.deadlines.size,0);assert.equal(h.run('busy.size'),0);
  await h.close();
});
test('pagehide suspend polling même document visible ; pageshow reprend sans doublon',async()=>{
  const h=await setup();
  h.setHandler(url=>url.startsWith('api/chunk')?chunk('ok'):response([{name:'9.log'}]));
  await h.windowEvent('pagehide');const count=h.calls.length;
  await h.poll();assert.equal(h.calls.length,count);
  await h.windowEvent('pageshow');assert.ok(h.calls.length>count);
  const resumed=h.calls.length;await h.windowEvent('pageshow');assert.equal(h.calls.length,resumed);
  await h.close();
});
