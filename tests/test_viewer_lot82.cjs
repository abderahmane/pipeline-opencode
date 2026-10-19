'use strict';
// Tests du lot 82 — reliquats audit côté viewer.
//
//   VIE-08 : la page servie porte une Content-Security-Policy avec un nonce
//            UNIQUE par page, cohérent avec la balise <script nonce="...">.
//   VIE-07 : le tri des événements ne peut plus produire un comparateur NaN —
//            un horodatage illisible est traité comme absent (fin de liste,
//            ordre d'émission stable), l'ordre chronologique est garanti.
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
const { servedClient, harness, response } = require('./viewer_refresh_harness.cjs');

// ---------------------------------------------------------------------------
// Partie A — serveur réel en VM : CSP + nonce par page
// ---------------------------------------------------------------------------
const root = fs.mkdtempSync(path.join(os.tmpdir(), 'viewer-lot82-'));
const logsDir = path.join(root, 'logs');
const historyFile = path.join(root, 'history');
fs.mkdirSync(logsDir);
fs.writeFileSync(historyFile, '');
const context = { require: n => require(n), Buffer, URL, Date,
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

test('VIE-08 : la page porte une CSP stricte avec un nonce de script', async () => {
  const page = await request('/');
  assert.equal(page.status, 200);
  const csp = page.headers['content-security-policy'];
  assert.ok(csp, 'en-tête Content-Security-Policy présent');
  assert.match(csp, /default-src 'none'/);
  assert.match(csp, /script-src 'nonce-[^']+'/);
  assert.match(csp, /style-src 'unsafe-inline'/, 'les styles inline sont la limite assumée');
  assert.match(csp, /connect-src 'self'/);
  assert.match(csp, /base-uri 'none'/);
  assert.match(csp, /frame-ancestors 'none'/);
  assert.match(csp, /form-action 'none'/);
  // le nonce de l'en-tête est EXACTEMENT celui de la balise script
  const nonceEntete = csp.match(/script-src 'nonce-([^']+)'/)[1];
  const balise = page.body.match(/<script nonce="([^"]+)">/);
  assert.ok(balise, 'la balise script porte un nonce');
  assert.equal(balise[1], nonceEntete, 'le nonce de la balise = le nonce de l\'en-tête');
  // plus aucune balise script SANS nonce
  assert.doesNotMatch(page.body, /<script>/, 'aucun script inline sans nonce');
});

test('VIE-08 : le nonce change à chaque page (jamais réutilisable)', async () => {
  const un = await request('/');
  const deux = await request('/');
  const n1 = un.headers['content-security-policy'].match(/nonce-([^';]+)'/)[1];
  const n2 = deux.headers['content-security-policy'].match(/nonce-([^';]+)'/)[1];
  assert.notEqual(n1, n2, 'deux pages successives portent des nonces différents');
});

// ---------------------------------------------------------------------------
// Partie B — client réel en DOM simulé : tri des événements sans NaN
// ---------------------------------------------------------------------------
let client;
before(async () => { client = await servedClient(path.join(__dirname, '..')); });
const harnessLot82 = () => harness(client, { handler: url =>
  url.startsWith('api/stats') ? response({ total_runs: 0 }) : response({ records: [], snapshot: 's', next_offset: null }) });

test('VIE-07 : les événements sont triés chronologiquement', async () => {
  const h = await harnessLot82();
  const rec = { started_at: '2026-01-01T00:00:01Z',
    phases: [{ phase: 'built', at: '2026-01-01T00:00:03Z' }, { phase: 'started', at: '2026-01-01T00:00:02Z' }],
    finished_at: '2026-01-01T00:00:04Z' };
  const ev = JSON.parse(h.run('JSON.stringify(eventsFromRecord(' + JSON.stringify(rec) + '))'));
  assert.deepEqual(ev.map(e => e.type), ['run_started', 'stage', 'stage', 'run_finished']);
  assert.equal(ev[1].status, 'started');   // émis en 2e mais daté avant
  assert.equal(ev[2].status, 'built');     // émis en 1er mais daté après
  await h.close();
});

test('VIE-07 : un horodatage illisible va EN FIN de liste, même émis en premier', async () => {
  const h = await harnessLot82();
  const rec = { phases: [{ phase: 'a', at: 'pas-une-date' }, { phase: 'b', at: '2026-01-01T00:00:02Z' }] };
  const ev = JSON.parse(h.run('JSON.stringify(eventsFromRecord(' + JSON.stringify(rec) + '))'));
  assert.deepEqual(ev.map(e => e.status), ['b', 'a'],
    'l\'événement daté passe AVANT l\'événement illisible (l\'ancien comparateur NaN laissait l\'ordre d\'émission)');
  await h.close();
});

test('VIE-07 : plusieurs illisibles et sans horodatage gardent l\'ordre d\'émission', async () => {
  const h = await harnessLot82();
  const rec = { phases: [
    { phase: 'a', at: 'x' }, { phase: 'b', at: 'y' },
    { phase: 'c', at: '2026-01-01T00:00:02Z' }, { phase: 'd' } ] };
  const ev = JSON.parse(h.run('JSON.stringify(eventsFromRecord(' + JSON.stringify(rec) + '))'));
  assert.deepEqual(ev.map(e => e.status), ['c', 'a', 'b', 'd'],
    'daté d\'abord, puis les illisibles/absents dans l\'ordre d\'émission (sort stable, jamais NaN)');
  await h.close();
});
