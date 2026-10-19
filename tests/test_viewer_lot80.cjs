'use strict';
// Tests du lot 80 — les sept constats opérateur sur le visualiseur, fermés.
//
//   1. Coût invisible dans /api/stats SANS filtre de recherche : le résumé
//      interne (index des métadonnées) ne transportait pas le champ cost — le
//      chemin streaming (recherche q) le voyait, pas le chemin index.
//   2. stage=mr_created renvoyait les lignes mr_failed : l'étape était ajoutée
//      pour les deux statuts.
//   3. La liste des tentatives pouvait rester vide POUR DE BON : ouvrir une
//      deuxième issue annulait le chargement de la première, et l'annulation
//      était gravée dans le cache comme un résultat vide.
//   4. Tentatives incomplètes (première page de 50 seulement) et mémoire du
//      navigateur jamais vidée.
//   5. Dates mal contrôlées : 2026-02-30 accepté (le moteur JS roule vers le
//      2 mars) et « Invalid Date » affiché pour une date illisible.
//   6. Test de cache floconneux : corrigé dans test_viewer_cache.cjs (données
//      séparées + remplacement atomique comme le producteur réel).
//   7. Limite du banc d'essai (vrai code client, DOM simulé) : documentée
//      honnêtement dans le README — ce fichier n'en prouve pas plus.
//
// Conventions des suites existantes : serveur réel en VM, client réel en DOM
// simulé (viewer_refresh_harness), zéro dépendance npm.
const { test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const vm = require('node:vm');
const { servedClient, harness, response, flush } = require('./viewer_refresh_harness.cjs');

// ---------------------------------------------------------------------------
// Partie A — serveur réel en VM : coût, étapes, périodes strictes
// ---------------------------------------------------------------------------
const root = fs.mkdtempSync(path.join(os.tmpdir(), 'viewer-lot80-'));
const logsDir = path.join(root, 'logs');
const historyFile = path.join(root, 'history');
fs.mkdirSync(logsDir);
fs.writeFileSync(historyFile, '');
let now = Date.now();
class Clock extends Date { static now() { return now; } }
const context = { require: n => require(n), Buffer, URL, Date: Clock,
  // on() : enregistrement des handlers SIGINT/SIGTERM (lot 83) — sans effet en VM.
  process: { env: { LOG_DIR: logsDir, HISTORY_FILE: historyFile, LOG_VIEWER_HOST: '127.0.0.1', LOG_VIEWER_PORT: '0' }, on() {} },
  console: { log() {}, error() {} } };
let server, port;
before(async () => {
  const text = fs.readFileSync(path.join(__dirname, '..', 'log-viewer.js'), 'utf8');
  vm.runInNewContext(text + '\nthis.exposed={server};', context);
  server = context.exposed.server;
  await new Promise(resolve => server.listening ? resolve() : server.once('listening', resolve));
  port = server.address().port;
});
after(async () => { await new Promise(r => server.close(r)); fs.rmSync(root, { recursive: true, force: true }); });

function request(route) {
  return new Promise((resolve, reject) => {
    http.get({ host: '127.0.0.1', port, path: route }, res => {
      let body = ''; res.on('data', b => body += b);
      res.on('end', () => resolve({ status: res.statusCode, body }));
    }).on('error', reject);
  });
}
async function json(route) {
  const res = await request(route);
  assert.equal(res.status, 200, route);
  return { status: res.status, body: JSON.parse(res.body) };
}
function writeHistory(records) {
  fs.writeFileSync(historyFile, records.map(r => JSON.stringify(r)).join('\n') + (records.length ? '\n' : ''));
}
function goodRun(id, extras = {}) {
  return { run_id: id, started_at: new Date(now - 3600 * 1000).toISOString(),
    finished_at: new Date(now - 3500 * 1000).toISOString(), duration_sec: 100,
    outcome: 'completed', branch_name: 'b', tasks_ok: 1, tasks_ko: 0,
    repo_results: [{ repo_name: 'repo-a', status: 'mr_created', mr_url: null }], logs: [], ...extras };
}

test('coût : visible dans les statistiques SANS filtre de recherche, même réponse qu\'avec', async () => {
  writeHistory([goodRun('priced', { cost: 0.42, cost_unit: 'EUR', cost_estimated: true }), goodRun('free')]);
  const without = await json('/api/stats?days=7');
  const withQ = await json('/api/stats?days=7&q=priced');
  assert.equal(without.body.cost_records, 1, 'le coût entre par le chemin index');
  assert.equal(without.body.total_cost, 0.42);
  assert.equal(without.body.total_cost_estimated, true);
  assert.deepEqual(
    { records: without.body.cost_records, total: without.body.total_cost, est: without.body.total_cost_estimated },
    { records: withQ.body.cost_records, total: withQ.body.total_cost, est: withQ.body.total_cost_estimated },
    'les deux chemins (index et streaming) donnent le même coût');
  // L'index (history-page) transporte le coût pour l'affichage, sans l'inventer.
  const page = await json('/api/history-page?limit=10');
  const priced = page.body.records.find(r => r.run_id === 'priced');
  const free = page.body.records.find(r => r.run_id === 'free');
  assert.equal(priced.cost, 0.42);
  assert.equal(priced.cost_estimated, true);
  assert.ok(!('cost' in free), 'un run sans coût n\'en reçoit pas');
});

test('stage=mr_created ne retient plus une MR échouée ; l\'échec reste atteignable', async () => {
  writeHistory([
    goodRun('okmr', { repo_results: [{ repo_name: 'repo-a', status: 'mr_created', mr_url: null }] }),
    goodRun('komr', { repo_results: [{ repo_name: 'repo-a', status: 'mr_failed', mr_url: null }] }),
  ]);
  const stage = await json('/api/history-page?stage=mr_created&limit=10');
  assert.deepEqual(stage.body.records.map(r => r.run_id), ['okmr'],
    'seule la MR réellement créée porte l\'étape mr_created');
  // L'échec reste vu par l'étape réellement franchie et par le filtre de résultat.
  const pushed = await json('/api/history-page?stage=push_attempted&limit=10');
  assert.deepEqual(pushed.body.records.map(r => r.run_id).sort(), ['komr', 'okmr']);
  const byResult = await json('/api/history-page?result=mr_failed&limit=10');
  assert.deepEqual(byResult.body.records.map(r => r.run_id), ['komr']);
  // Les statistiques n'ont jamais compté l'échec comme une MR créée.
  const stats = await json('/api/stats?days=7');
  assert.equal(stats.body.total_mr_created, 1);
});

test('périodes : une date impossible est refusée sans roulement de jour', async () => {
  writeHistory([goodRun('mars', { started_at: '2026-03-01T10:00:00Z' })]);
  for (const cas of ['from=2026-02-30', 'to=2026-02-30', 'from=2026-02-30T00:00:00Z',
    'from=2026-02-29', 'from=2026-02-28T25:00:00Z', 'from=2026-02-28T00:60:00Z',
    'from=2026-02-28T12:00:00+24:00', 'from=2026-13-45']) {
    const res = await request('/api/history-page?' + cas + '&limit=10');
    assert.equal(res.status, 400, cas + ' doit être refusé');
  }
  // Formes valides toujours acceptées : 29 février d'une année bissextile,
  // décalage horaire realiste ; la période reste exacte après durcissement.
  await json('/api/history-page?from=2024-02-29&limit=10');
  await json('/api/history-page?from=2026-03-02T00:00:00%2B05:30&limit=10');
  const window = await json('/api/history-page?from=2026-02-28&to=2026-03-01');
  assert.deepEqual(window.body.records.map(r => r.run_id), ['mars']);
  // Les statistiques appliquent la même discipline.
  assert.equal((await request('/api/stats?days=7&from=2026-02-30')).status, 400);
  assert.equal((await request('/api/stats?days=7&from=2026-02-28')).status, 200);
});

// ---------------------------------------------------------------------------
// Partie B — client réel en DOM simulé : tentatives fiables, dates affichées
// ---------------------------------------------------------------------------
let client;
before(async () => { client = await servedClient(path.join(__dirname, '..')); });

const attemptOf = (issue, n) => ({ run_id: 'run' + issue + '-' + n, attempt_no: n,
  started_at: new Date(now - n * 60000).toISOString(), outcome: 'completed', error: null });
const pageResponse = (records, next = null, snapshot = 's') =>
  response({ records, snapshot, next_offset: next });
function viewerHarness(handler) {
  return harness(client, { handler: url => {
    if (url.startsWith('api/stats')) return response({ total_runs: 1, cost_records: 0 });
    return handler ? handler(url) : pageResponse([]);
  }});
}

test('ouvrir une deuxième issue annule la première SANS graver une liste vide', async () => {
  const runA = goodRun('runA', { target_issue: 11 });
  const runB = goodRun('runB', { target_issue: 12 });
  let release11;
  const h = await viewerHarness(url => {
    if (url.startsWith('api/history-page?issue=11')) return new Promise(r => { release11 = r; });
    if (url.startsWith('api/history-page?issue=12')) return pageResponse([attemptOf(12, 1)]);
    if (url.startsWith('api/history-page')) return pageResponse([runA, runB]);
    return response([]);
  });
  await h.run('refreshHistory()'); await flush();
  h.run('toggleRunDetail(0)'); await flush();            // détail A : tentatives 11 en attente
  assert.equal(h.run('attemptsLoading.has(11)'), true);
  h.run('toggleRunDetail(1)'); await flush();            // détail B : ANNULE le chargement 11
  const signaux11 = h.calls.filter(c => c.url.includes('issue=11')).map(c => c.config.signal);
  assert.equal(signaux11[0].aborted, true, 'l\'ancien chargement est bien annulé');
  assert.equal(h.run('attemptsCache.has(11)'), false, 'une annulation ne grave jamais une liste vide');
  await flush();
  assert.equal(h.run('attemptsLoading.has(11)'), true,
    'la première issue se recharge après l\'annulation (succès de la deuxième)');
  release11(pageResponse([attemptOf(11, 1), attemptOf(11, 2)]));
  await flush();
  assert.equal(h.run('attemptsCache.get(11).length'), 2, 'la liste finit par se remplir');
  assert.equal(h.run('attemptsCache.get(12).length'), 1);
  await h.close();
});

test('les tentatives paginent au-delà de la première page de 50', async () => {
  const runA = goodRun('runA', { target_issue: 7 });
  const page = (first, count, next) =>
    pageResponse(Array.from({ length: count }, (_, i) => attemptOf(7, first + i)), next, 'snap' + first);
  const h = await viewerHarness(url => {
    if (url.startsWith('api/history-page?issue=7')) return url.includes('offset=50') ? page(51, 20, null) : page(1, 50, 50);
    if (url.startsWith('api/history-page')) return pageResponse([runA]);
    return response([]);
  });
  await h.run('refreshHistory()'); await flush();
  h.run('toggleRunDetail(0)'); await flush();
  assert.equal(h.run('attemptsCache.get(7).length'), 70, 'les pages se suivent jusqu\'à l\'épuisement');
  const demandes = h.calls.filter(c => c.url.includes('issue=7')).map(c => c.url);
  assert.ok(demandes[1].includes('offset=50'), 'la suite part de next_offset');
  assert.ok(demandes[1].includes('snapshot=snap1'), 'le snapshot suit la pagination');
  await h.close();
});

test('borne de tentatives : arrêt explicite à 2000, annoncé honnêtement à l\'écran', async () => {
  const runA = goodRun('runA', { target_issue: 9 });
  const h = await viewerHarness(url => {
    if (url.startsWith('api/history-page?issue=9')) {
      const offset = Number(new URL(url, 'http://x').searchParams.get('offset') || 0);
      return pageResponse(Array.from({ length: 50 }, (_, i) => attemptOf(9, offset + i + 1)), offset + 50);
    }
    if (url.startsWith('api/history-page')) return pageResponse([runA]);
    return response([]);
  });
  await h.run('refreshHistory()'); await flush();
  h.run('toggleRunDetail(0)'); await flush();
  assert.equal(h.run('attemptsCache.get(9).length'), 2000, 'la boucle s\'arrête à la borne');
  assert.equal(h.calls.filter(c => c.url.includes('issue=9')).length, 40, '40 pages de 50, pas une de plus');
  assert.ok(h.get('history-rows').innerHTML.includes('Affichage limité aux 2000'),
    'la borne est dite, pas subie en silence');
  await h.close();
});

test('mémoire bornée : LRU d\'issues et vidange quand l\'historique change', async () => {
  const h = await viewerHarness(null);
  for (let i = 0; i < 60; i++) h.run('rememberAttempts(' + (1000 + i) + ',[{run_id:"r' + i + '"}])');
  assert.equal(h.run('attemptsCache.size'), 50, 'LRU : 50 issues maximum en mémoire');
  assert.equal(h.run('attemptsCache.has(1000)'), false, 'la plus ancienne est évacuée');
  assert.equal(h.run('attemptsCache.has(1059)'), true, 'la plus récente reste');
  h.run('attemptsCache.set(77,[{run_id:"x"}])');
  await h.run('refreshHistory()'); await flush();        // snapshot « s » ≠ « » : historique changé
  assert.equal(h.run('attemptsCache.size'), 0, 'un historique qui change vide les résumés de tentatives');
  await h.close();
});

test('échec des tentatives : message honnête, nouvel essai après la fenêtre, jamais de liste vide', async () => {
  const runA = goodRun('runA', { target_issue: 13 });
  const h = await viewerHarness(url => {
    if (url.startsWith('api/history-page?issue=13')) return response({}, 500);
    if (url.startsWith('api/history-page')) return pageResponse([runA]);
    return response([]);
  });
  await h.run('refreshHistory()'); await flush();
  h.run('toggleRunDetail(0)'); await flush(); await flush();
  h.run('toggleRunDetail(0)'); h.run('toggleRunDetail(0)'); await flush();   // re-rendu après l'échec
  assert.ok(h.get('history-rows').innerHTML.includes('momentanément indisponibles'),
    'l\'échec est dit au lieu d\'un « Chargement » éternel');
  assert.equal(h.run('attemptsCache.has(13)'), false, 'un échec ne grave pas de liste vide');
  const requetes = h.calls.filter(c => c.url.includes('issue=13')).length;
  h.run('toggleRunDetail(0)'); h.run('toggleRunDetail(0)'); await flush();
  assert.equal(h.calls.filter(c => c.url.includes('issue=13')).length, requetes,
    'pas de martèlement pendant la fenêtre d\'attente');
  await h.tick(10001);
  h.run('toggleRunDetail(0)'); h.run('toggleRunDetail(0)'); await flush();
  assert.ok(h.calls.filter(c => c.url.includes('issue=13')).length > requetes,
    'un nouvel essai part après la fenêtre');
  await h.close();
});

test('une date illisible s\'affiche « — », jamais « Invalid Date »', async () => {
  const h = await viewerHarness(null);
  assert.equal(h.run('fmtDate("pas une date")'), '—');
  assert.equal(h.run('fmtDate(null)'), '—');
  assert.equal(h.run('fmtDate(undefined)'), '—');
  const row = h.run('rowHtml({started_at:"bogus"})');
  assert.ok(!row.includes('Invalid Date'), 'l\'interface ne montre pas d\'erreur brute anglaise');
  assert.ok(row.includes('—'));
  assert.ok(!h.run('attemptsHtml([{run_id:"r1",started_at:"bogus"}])').includes('Invalid Date'));
  assert.ok(!h.run('eventsHtml({phases:[{phase:"started",at:"bogus"}]})').includes('Invalid Date'));
  await h.close();
});
