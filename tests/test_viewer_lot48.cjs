'use strict';
// Tests du lot 48 (LOT 42 utilisateur) — champ `sec` agrégé dans les statistiques du viewer.
//
// Le champ `sec` (lot 46) porte la durée MESURÉE des contrôles de sécurité d'un run
// ({count, total_ms, by_kind}). Le viewer l'agrège comme l'IA (`ai`) : rien n'est
// inventé — un run sans sec ne compte pas, un sec malformé est ignoré, la carte
// d'affichage reste à '—' tant qu'aucun contrôle n'a été mesuré.
const { test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const vm = require('node:vm');
const { servedClient, response, flush } = require('./viewer_refresh_harness.cjs');

// ---------------------------------------------------------------------------
// Partie A — serveur réel en VM : agrégation et index
// ---------------------------------------------------------------------------
const root = fs.mkdtempSync(path.join(os.tmpdir(), 'viewer-lot48-'));
const logsDir = path.join(root, 'logs');
const historyFile = path.join(root, 'history');
fs.mkdirSync(logsDir);
fs.writeFileSync(historyFile, '');
let now = Date.now();
class Clock extends Date { static now() { return now; } }
const context = { require: n => require(n), Buffer, URL,
  Date: Clock,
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
async function json(route) { const res = await request(route); return { status: res.status, body: JSON.parse(res.body) }; }
function writeHistory(records) {
  fs.writeFileSync(historyFile, records.map(r => JSON.stringify(r)).join('\n') + (records.length ? '\n' : ''));
}

const ISO = h => new Date(now - h * 3600 * 1000).toISOString();
function goodRun(i, extras = {}) {
  return { run_id: 'r' + i, started_at: ISO(12), finished_at: ISO(11), duration_sec: 3600,
    dry_run: false, target_issue: 7, outcome: 'completed', branch_name: 'feat_x_7',
    tasks_total: 1, tasks_ok: 1, tasks_ko: 0,
    repo_results: [{ repo_name: 'repo-a', status: 'mr_created', mr_url: null, fix_attempts: 0, modified_tests: [] }],
    error: null, logs: [], ...extras };
}

test('sec agrégé comme ai : un run avec mesures, un sans — rien d\'inventé', async () => {
  writeHistory([
    goodRun(1, { sec: { count: 3, total_ms: 1250.6, by_kind: { gitleaks_ms: 900.1, agentshield_ms: 350.5 } } }),
    goodRun(2),
  ]);
  const stats = await json('/api/stats?days=7');
  assert.equal(stats.body.total_runs, 2);
  assert.equal(stats.body.sec_runs, 1, 'un seul run porte des mesures');
  assert.equal(stats.body.total_sec_scans, 3);
  assert.equal(stats.body.total_sec_ms, 1251, 'total arrondi au ms entier');
  // L'index (history-page) transporte les compteurs bornés pour les stats.
  const page = await json('/api/history-page?limit=10');
  const withSec = page.body.records.find(r => r.run_id === 'r1');
  const withoutSec = page.body.records.find(r => r.run_id === 'r2');
  assert.equal(withSec.sec.count, 3);
  assert.equal(withSec.sec.total_ms, 1250.6);
  assert.ok(!('sec' in withoutSec), 'un run sans sec n\'en reçoit pas');
});

test('aucun sec mesuré : compteurs à zéro, aucune durée inventée', async () => {
  writeHistory([goodRun(3)]);
  const stats = await json('/api/stats?days=7');
  assert.equal(stats.body.sec_runs, 0);
  assert.equal(stats.body.total_sec_scans, 0);
  assert.equal(stats.body.total_sec_ms, 0);
});

test('sec malformé (chaîne, tableau, nombre) : ignoré sans crash', async () => {
  writeHistory([
    goodRun(4, { sec: 'corrompu' }),
    goodRun(5, { sec: [1, 2] }),
    goodRun(6, { sec: 42 }),
  ]);
  const stats = await json('/api/stats?days=7');
  assert.equal(stats.body.total_runs, 3);
  assert.equal(stats.body.sec_runs, 0);
  assert.equal(stats.body.total_sec_ms, 0);
});

// ---------------------------------------------------------------------------
// Partie B — client réel (source servie) en DOM simulé : carte honnête
// ---------------------------------------------------------------------------
let client;
before(async () => { client = await servedClient(path.join(__dirname, '..')); });

async function clientHarness() {
  const elements = new Map();
  const element = () => ({ textContent: '', innerHTML: '', hidden: false, className: 'view active',
    value: '', children: [], dataset: {}, scrollTop: 0, clientHeight: 1, scrollHeight: 1,
    appendChild(x) { this.children.push(x); } });
  const get = id => { if (!elements.has(id)) elements.set(id, element()); return elements.get(id); };
  const ctx = vm.createContext({
    TextDecoder, atob, AbortController, setTimeout, clearTimeout,
    window: { addEventListener() {} },
    document: { hidden: false, addEventListener() {}, getElementById: get,
      createElement: element, querySelectorAll: () => [] },
    location: { search: '', pathname: '/' }, history: { replaceState() {} },
    URL, URLSearchParams, setInterval() {}, fetch: async () => response({ total_runs: 0 }),
  });
  vm.runInContext(client, ctx);
  await flush();
  return { run: code => vm.runInContext(code, ctx) };
}

test('secStatsText : honnête sans données, lisible avec, « (partiel) » si couverture incomplète', async () => {
  const h = await clientHarness();
  assert.equal(h.run('secStatsText({})'), '—');
  assert.equal(h.run('secStatsText({ sec_runs: 0, total_sec_scans: 0, total_sec_ms: 0 })'), '—');
  assert.equal(h.run('secStatsText({ sec_runs: 1, total_runs: 1, total_sec_scans: 1, total_sec_ms: 900 })'),
    '1 scan · 1s');
  assert.equal(h.run('secStatsText({ sec_runs: 2, total_runs: 2, total_sec_scans: 7, total_sec_ms: 3400 })'),
    '7 scans · 3s');
  assert.equal(h.run('secStatsText({ sec_runs: 1, total_runs: 3, total_sec_scans: 2, total_sec_ms: 900 })'),
    '2 scans · 1s (partiel)');
});
