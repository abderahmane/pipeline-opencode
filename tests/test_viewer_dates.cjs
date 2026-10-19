'use strict';
// Tests du lot 57 — dates visibles dans la vue Logs du viewer.
//
// Problème en conditions réelles : la liste des logs n'affichait que le nom et
// la vue contenu n'affichait aucune date ; l'opérateur ne savait ni quand le
// run avait démarré ni quand le fichier avait été écrit pour la dernière fois.
//
// Correctif vérifié ici :
//   A. Serveur — /api/log-catalog enrichit chaque entrée avec started_at du
//      run auquel appartient le fichier (historique indexé, caché par
//      signature) ; entrée orpheline sans started_at ; historique absent
//      toléré ; filtres inchangés.
//   B. Client — la liste affiche date courte et taille sous chaque nom ; un
//      bandeau #log-meta au-dessus du contenu affiche « Dernière écriture »
//      (mtime), la taille et « Run démarré » quand started_at est connu.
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
const { servedClient, harness, response, chunk, flush } = require('./viewer_refresh_harness.cjs');

const RUN_ID = 'a'.repeat(32);
const RUN_LOG = 'run-' + RUN_ID + '-issue-31-1a2b3c4d.log';
const ORPHAN_LOG = 'run-' + 'b'.repeat(32) + '-orphan-99887766.log';
const STARTED_AT = '2026-10-17T09:22:34Z';

// ---------------------------------------------------------------------------
// Partie A — serveur réel en VM : enrichissement du catalogue
// ---------------------------------------------------------------------------
const root = fs.mkdtempSync(path.join(os.tmpdir(), 'viewer-lot57-'));
const logsDir = path.join(root, 'logs');
const historyFile = path.join(root, 'history');
fs.mkdirSync(logsDir);
fs.writeFileSync(historyFile, '');
const context = { require: n => require(n), Buffer, URL,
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
      res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, body }));
    }).on('error', reject);
  });
}
async function json(route) {
  const res = await request(route);
  assert.equal(res.status, 200, route);
  return JSON.parse(res.body);
}

test('catalogue : started_at présent pour un log référencé, absent pour un orphelin', async () => {
  fs.writeFileSync(path.join(logsDir, RUN_LOG), 'contenu du run\n');
  fs.writeFileSync(path.join(logsDir, ORPHAN_LOG), 'sans historique\n');
  fs.writeFileSync(historyFile, JSON.stringify({
    run_id: RUN_ID, started_at: STARTED_AT, outcome: 'completed',
    logs: [{ name: RUN_LOG, repo: 'demo-angular', issue: 31 }],
  }) + '\n');
  const catalog = await json('/api/log-catalog');
  const runEntry = catalog.find(e => e.name === RUN_LOG);
  assert.ok(runEntry, 'log du run présent dans le catalogue');
  assert.equal(runEntry.started_at, STARTED_AT);
  assert.equal(typeof runEntry.size, 'number');
  assert.equal(typeof runEntry.modified, 'number');
  const orphan = catalog.find(e => e.name === ORPHAN_LOG);
  assert.ok(orphan, 'log orphelin présent dans le catalogue');
  assert.ok(!('started_at' in orphan), 'aucun started_at inventé pour un fichier hors historique');
});

test('catalogue filtré : started_at conservé après jointure avec les filtres', async () => {
  const catalog = await json('/api/log-catalog?issue=31');
  assert.deepEqual(catalog.map(e => e.name), [RUN_LOG]);
  assert.equal(catalog[0].started_at, STARTED_AT);
});

test('historique absent : le catalogue répond sans started_at (pas d\'erreur)', async () => {
  fs.unlinkSync(historyFile);
  const catalog = await json('/api/log-catalog');
  assert.ok(catalog.length >= 2);
  assert.ok(catalog.every(e => !('started_at' in e)));
  // Recréé vide pour le nettoyage after().
  fs.writeFileSync(historyFile, '');
});

test('page HTML : bandeau log-meta et dates de liste présents dans le client livré', async () => {
  const res = await request('/');
  assert.equal(res.status, 200);
  assert.match(res.body, /id="log-meta"/);
  assert.match(res.body, /log-when/);
  assert.match(res.body, /Dernière écriture/);
  assert.match(res.body, /Run démarré/);
});

// ---------------------------------------------------------------------------
// Partie B — client réel en DOM simulé : bandeau et liste horodatés
// ---------------------------------------------------------------------------
// servedClient est appelé une seule fois et partagé par les tests clients.
let clientSource;
before(async () => { clientSource = await servedClient(path.join(__dirname, '..')); });

const CATALOG_ENTRY = { name: RUN_LOG, size: 1536,
  modified: Date.parse('2026-10-17T09:25:40Z'), started_at: STARTED_AT };

function clientHandler(entry) {
  return url => {
    if (url.startsWith('api/log-catalog')) return response(entry ? [entry] : []);
    if (url.startsWith('api/chunk/')) return chunk('bonjour');
    return response(url.startsWith('api/history-page') ? { records: [], snapshot: 's', next_offset: null } : []);
  };
}

test('client : le bandeau affiche dernière écriture, taille et démarrage du run', async () => {
  const h = await harness(clientSource, { handler: clientHandler(CATALOG_ENTRY) });
  const meta = h.get('log-meta');
  assert.ok(!meta.hidden, 'bandeau visible quand un log est sélectionné');
  assert.match(meta.textContent, /Dernière écriture :/);
  assert.match(meta.textContent, /1,5 ko/);
  assert.match(meta.textContent, /Run démarré :/);
  // La liste affiche la ligne secondaire horodatée sous le nom.
  const btn = h.get('list').children[0];
  assert.match(btn.innerHTML, /log-name/);
  assert.match(btn.innerHTML, /log-when/);
  assert.match(btn.innerHTML, / · /);
});

test('client : sans started_at connu, le bandeau reste utile sans démarrage inventé', async () => {
  const sansDate = Object.assign({}, CATALOG_ENTRY);
  delete sansDate.started_at;
  const h = await harness(clientSource, { handler: clientHandler(sansDate) });
  const meta = h.get('log-meta');
  assert.ok(!meta.hidden);
  assert.match(meta.textContent, /Dernière écriture :/);
  assert.ok(!meta.textContent.includes('Run démarré'));
});

test('client : catalogue vide, aucun log sélectionné — bandeau caché', async () => {
  const h = await harness(clientSource, { handler: clientHandler(null) });
  const meta = h.get('log-meta');
  assert.ok(meta.hidden);
  assert.equal(meta.textContent, '');
});
