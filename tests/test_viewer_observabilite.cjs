'use strict';
// Tests du lot 45 — observabilité et amélioration du viewer.
//
// Les 11 scénarios obligatoires du lot, chacun mappé à un test (ou un groupe) :
//   1. Historique vide .................. test 'historique vide'
//   2. Historique ancien ................ test 'historique ancien'
//   3. Ligne JSONL tronquée ............. test 'ligne JSONL tronquée'
//   4. Événement incomplet .............. test 'événement incomplet'
//   5. Tâche sans coût connu ............ test 'sans coût connu' (API + client)
//   6. Timeout et reprise ............... test 'timeout et reprise' (API + client)
//   7. Filtrage combiné ................. test 'filtrage combiné' (+ 400 paramètre invalide)
//   8. Grand nombre d'événements ........ test 'grand historique' (correction + cache)
//   9. Contenu HTML hostile ............. test 'contenu HTML hostile' (rendu client)
//  10. Secret factice (stdout/stderr/messages) test 'secret factice' (masquage à l'affichage)
//  11. Régression du viewer ............. la suite complète (141 tests) + liens MR re-vérifiés
//
// Conventions des suites existantes : serveur réel en VM (test_viewer_cache),
// client réel en DOM simulé (viewer_refresh_harness), zéro dépendance npm.
const { test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const vm = require('node:vm');
const { servedClient, harness, response, flush } = require('./viewer_refresh_harness.cjs');

// ---------------------------------------------------------------------------
// Partie A — serveur réel en VM : filtres, période, étapes, modèles, bornes
// ---------------------------------------------------------------------------
const root = fs.mkdtempSync(path.join(os.tmpdir(), 'viewer-lot45-'));
const logsDir = path.join(root, 'logs');
const historyFile = path.join(root, 'history');
fs.mkdirSync(logsDir);
fs.writeFileSync(historyFile, '');
const counts = { read: 0 };
const instrumentedFs = new Proxy(fs, { get(target, key) {
  if (key === 'readSync') return (...a) => { counts.read++; return target.readSync(...a); };
  return target[key];
}});
let now = Date.now();
class Clock extends Date { static now() { return now; } }
const context = { require: n => n === 'fs' ? instrumentedFs : require(n), Buffer, URL,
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
const PHASES_FULL = ['started','tasks_selected','branches_ready','agent_started','agent_finished',
  'status_to_test_confirmed','tests_attempted','tests_validated','push_attempted','pushed','mr_created']
  .map((phase, i) => ({ phase, at: ISO(10 - i * 0.1), repo: phase.startsWith('agent') ? undefined : 'repo-a', issue: phase.startsWith('agent') ? 7 : undefined }));

function goodRun(i, extras = {}) {
  return { run_id: 'r' + i, started_at: ISO(12), finished_at: ISO(11), duration_sec: 3600,
    dry_run: false, target_issue: 7, outcome: 'completed', branch_name: 'feat_x_7',
    tasks_total: 1, tasks_ok: 1, tasks_ko: 0,
    repo_results: [{ repo_name: 'repo-a', status: 'mr_created', mr_url: 'https://gitlab.example/g/r/-/merge_requests/' + i, fix_attempts: 0, modified_tests: [] }],
    error: null, logs: [], ...extras };
}

test('historique vide : page et statistiques propres, rien inventé', async () => {
  writeHistory([]);
  const page = await json('/api/history-page?limit=50');
  assert.equal(page.status, 200);
  assert.equal(page.body.records.length, 0);
  assert.equal(page.body.next_offset, null);
  assert.equal(page.body.snapshot.length, 64, 'snapshot stable d\'un fichier vide');
  const stats = await json('/api/stats?days=7');
  assert.equal(stats.body.total_runs, 0);
  assert.equal(stats.body.success_rate, null);
  assert.equal(stats.body.total_cost, null);
  assert.equal(stats.body.cost_records, 0);
});

test('historique ancien : lisible, étapes déduites honnêtement, aucun modèle inventé', async () => {
  const old = { run_id: 'ancien', started_at: ISO(48), finished_at: ISO(47), duration_sec: 3600,
    outcome: 'completed', branch_name: 'feat_1', tasks_total: 1, tasks_ok: 1, tasks_ko: 0,
    repo_results: [{ repo_name: 'repo-a', status: 'mr_created', mr_url: null }], error: null };
  writeHistory([old]);
  const page = await json('/api/history-page?limit=10');
  assert.equal(page.status, 200);
  assert.equal(page.body.records.length, 1);
  assert.equal(page.body.records[0].run_id, 'ancien');
  // Filtre étape : déduit des statuts (tests_attempted, push_attempted, mr_created).
  assert.equal((await json('/api/history-page?stage=mr_created')).body.records.length, 1);
  assert.equal((await json('/api/history-page?stage=started')).body.records.length, 0,
    'un run ancien sans phases ne prétend pas avoir des phases');
  // Filtre modèle : aucun champ ai → aucune correspondance (pas d'invention).
  assert.equal((await json('/api/history-page?model=glm-flash/glm-5.3-flash')).body.records.length, 0);
  const stats = await json('/api/stats?days=7');
  assert.equal(stats.body.total_runs, 1);
  assert.equal(stats.body.total_ai_calls, 0);
});

test('ligne JSONL tronquée : ignorée, le reste reste lisible', async () => {
  writeHistory([goodRun(1)]);
  fs.appendFileSync(historyFile, '{"run_id":"coupe","outcome":"com');
  const page = await json('/api/history-page?limit=10');
  assert.equal(page.body.records.map(r => r.run_id).join(','), 'r1');
});

test('événement incomplet : champs manquants tolérés partout', async () => {
  const broken = { run_id: 'troué', started_at: null, finished_at: null, duration_sec: null,
    outcome: 'error', branch_name: null, tasks_total: null, tasks_ok: null, tasks_ko: null,
    repo_results: null, error: null, logs: null };
  writeHistory([broken]);
  const page = await json('/api/history-page?limit=10');
  assert.equal(page.body.records.length, 1);
  // Le filtre période exclut honnêtement un run sans date (plutôt que de le garder).
  assert.equal((await json('/api/history-page?from=2020-01-01&to=2040-01-01')).body.records.length, 0);
  const stats = await json('/api/stats?days=30');
  assert.equal(stats.body.total_runs, 0, 'sans horodatage, le run n\'entre pas dans une fenêtre de temps');
});

test('sans coût connu : aucun coût affiché, aucun total inventé', async () => {
  writeHistory([goodRun(2, { ai: { calls: 3, retries: 0, failed: 0, timeouts: 0, total_sec: 42.5,
    by_action: { dev: { calls: 3, failed: 0, timeouts: 0, total_sec: 42.5, models: ['glm-flash/glm-5.3-flash'] } } } })]);
  const stats = await json('/api/stats?days=7');
  assert.equal(stats.body.total_cost, null);
  assert.equal(stats.body.cost_records, 0);
  assert.equal(stats.body.total_ai_timeouts, 0);
  assert.equal(stats.body.total_ai_sec, 42.5);
  const dump = JSON.stringify(stats.body);
  assert.ok(!dump.includes('"cost_usd"') && !dump.includes('estimated_cost'));
});

test('timeout et reprise : événements corrélés par tentative et étape retrouvée', async () => {
  const archive = { run_id: 'a'.repeat(32), attempt_id: '111111111111', attempt_no: 1,
    started_at: ISO(72), finished_at: ISO(70), duration_sec: null, dry_run: false,
    target_issue: 7, outcome: 'interrupted', branch_name: 'feat_resume_issue7', issues: [7],
    tasks_total: 0, tasks_ok: 0, tasks_ko: 0, repo_results: [], logs: [],
    error: 'run précédent interrompu (tentative n°1) : dernière étape confirmée = pushed',
    interrupted: { reason: 'fichier d\'état présent au démarrage (run précédent tué avant sa fin)',
      malformed: false, last_confirmed_phase: 'pushed', pending: { push_attempted: ['repo-a'] }, reconciliation: [] } };
  const reprise = goodRun(3, {
    attempt_id: '222222222222', attempt_no: 2, phases: PHASES_FULL,
    ai: { calls: 2, retries: 1, failed: 1, timeouts: 1, total_sec: 95,
      by_action: { dev: { calls: 2, failed: 1, timeouts: 1, total_sec: 95, models: ['glm-flash/glm-5.3-flash'] } } } });
  writeHistory([archive, reprise]);
  // Corrélation : les deux tentatives se retrouvent par issue.
  const both = await json('/api/history-page?issue=7&limit=10');
  assert.equal(both.body.records.map(r => r.attempt_no).join(','), '2,1');
  // L'archive interrompue expose l'étape 'pushed' (dernière confirmée)…
  assert.equal((await json('/api/history-page?stage=pushed&limit=10')).body.records.length, 2);
  // …et le filtre modèle ne retient que la reprise.
  const modelOnly = await json('/api/history-page?model=glm-flash/glm-5.3-flash&limit=10');
  assert.equal(modelOnly.body.records.map(r => r.run_id).join(','), 'r3');
  // Timeouts visibles dans les statistiques.
  const stats = await json('/api/stats?days=7');
  assert.equal(stats.body.total_ai_timeouts, 1);
});

test('filtrage combiné : période + repo + résultat + étape + modèle + issue', async () => {
  const inWindow = goodRun(10, { started_at: ISO(5), finished_at: ISO(4), target_issue: 11,
    repo_results: [{ repo_name: 'repo-b', status: 'tests_failed', mr_url: null, fix_attempts: 2, modified_tests: [] }],
    ai: { calls: 1, retries: 0, failed: 0, timeouts: 0, total_sec: 8,
      by_action: { dev: { calls: 1, failed: 0, timeouts: 0, total_sec: 8, models: ['glm-flash/glm-5.3-flash'] } } } });
  const tooOld = goodRun(11, { started_at: ISO(500), finished_at: ISO(499) });
  const otherRepo = goodRun(12, { started_at: ISO(5) });
  writeHistory([inWindow, tooOld, otherRepo]);
  const from = new Date(now - 24 * 3600 * 1000).toISOString().slice(0, 10);
  const to = new Date(now + 24 * 3600 * 1000).toISOString().slice(0, 10);
  const page = await json('/api/history-page?from=' + from + '&to=' + to + '&repo=repo-b&result=tests_failed&stage=tests_attempted&model=glm-flash/glm-5.3-flash&issue=11&limit=10');
  assert.equal(page.body.records.map(r => r.run_id).join(','), 'r10');
  // Paramètre de période invalide : 400, jamais un résultat approximatif.
  assert.equal((await request('/api/history-page?from=hier')).status, 400);
  assert.equal((await request('/api/history-page?from=2026-13-45')).status, 400);
});

test('grand historique : filtres corrects, index réutilisé, aucun ralentissement excessif', async () => {
  const many = [];
  for (let i = 0; i < 2000; i++) {
    many.push(goodRun(1000 + i, { started_at: ISO(i % 60), finished_at: ISO(i % 60 - 1),
      repo_results: [{ repo_name: 'repo-' + (i % 2 ? 'a' : 'b'), status: i % 3 ? 'mr_created' : 'tests_failed', mr_url: null }],
      ai: i % 2 ? { calls: 1, retries: 0, failed: 0, timeouts: 0, total_sec: 1,
        by_action: { dev: { calls: 1, failed: 0, timeouts: 0, total_sec: 1, models: ['modele/m-' + (i % 10)] } } } : undefined }));
  }
  writeHistory(many);
  const t0 = Date.now();
  const page = await json('/api/history-page?model=modele/m-3&stage=mr_created&repo=repo-a&limit=50');
  const elapsed = Date.now() - t0;
  assert.ok(page.body.records.length === 50 && page.body.next_offset !== null, 'pagination des résultats filtrés');
  assert.ok(page.body.records.every(r => r.ai && r.repo_results[0].repo_name === 'repo-a'), 'filtres réellement appliqués');
  assert.ok(elapsed < 3000, 'première requête filtrée en ' + elapsed + ' ms');
  // Deuxième demande identique de statistiques : zéro relecture du fichier (cache).
  counts.read = 0;
  const s1 = await json('/api/stats?days=30&model=modele/m-3');
  const firstReads = counts.read;
  const s2 = await json('/api/stats?days=30&model=modele/m-3');
  const secondReads = counts.read - firstReads;
  assert.deepEqual(s1.body, s2.body);
  assert.equal(secondReads, 0, 'le cache des statistiques évite la relecture');
  assert.equal(s1.body.total_runs, many.filter(r => r.ai && r.ai.by_action.dev.models[0] === 'modele/m-3').length);
});

// Un enregistrement avec un grand nombre d'événements (200 phases, borne run_state).
test('grand nombre d événements dans UN enregistrement : borné et affichable', async () => {
  const phases = [];
  for (let i = 0; i < 200; i++) phases.push({ phase: 'agent_started', at: ISO(9 - i * 0.001), issue: i % 5, repo: null, detail: null });
  writeHistory([goodRun(9, { phases })]);
  const page = await json('/api/history-page?limit=10');
  assert.equal(page.body.records[0].phases.length, 200);
  assert.equal(page.status, 200);
});

// ---------------------------------------------------------------------------
// Partie B — client réel en DOM simulé : rendu, échappement, masquage, détail
// ---------------------------------------------------------------------------
let client;
before(async () => { client = await servedClient(path.join(__dirname, '..')); });

function dom() {
  const elements = new Map();
  const element = () => ({ textContent: '', innerHTML: '', hidden: false, className: 'view active',
    value: '', children: [], dataset: {}, scrollTop: 0, clientHeight: 1, scrollHeight: 1,
    appendChild(x) { this.children.push(x); } });
  return { elements, get(id) { if (!elements.has(id)) elements.set(id, element()); return elements.get(id); }, element };
}
async function clientHarness(options = {}) {
  const d = dom();
  const calls = [], timers = [];
  let handler = options.handler || (url => response(url.startsWith('api/stats') ? { total_runs: 0, cost_records: 0 } :
    url.startsWith('api/history-page') ? { records: [], snapshot: 's', next_offset: null } : []));
  const ctx = vm.createContext({
    TextDecoder, atob, AbortController, setTimeout, clearTimeout,
    window: { addEventListener() {} },
    document: { hidden: false, addEventListener() {}, getElementById: id => d.get(id),
      createElement: () => d.element(), querySelectorAll: () => [] },
    location: { search: options.search || '', pathname: '/' }, history: { replaceState() {} },
    URL, URLSearchParams, setInterval(fn) { timers.push(fn); },
    fetch: async (url, config) => { calls.push([url, config]);
      let res = await handler(url, config);
      if (res.ok && url.startsWith('api/history-page') && res.json) {
        const original = res.json;
        res = { ...res, json: async () => { const x = await original();
          return Array.isArray(x) ? { records: x, snapshot: 'snap', next_offset: null } : x; } };
      }
      return res; },
  });
  vm.runInContext(client, ctx);
  await flush();
  return { d, ctx, calls, setHandler(h) { handler = h; }, run: code => vm.runInContext(code, ctx) };
}
const pageResponse = records => response({ records, snapshot: 's', next_offset: null });

test('contenu HTML hostile : échappé dans les lignes ET le panneau détail', async () => {
  const hostile = goodRun(20, {
    branch_name: '<script>alert(1)</script>',
    repo_results: [{ repo_name: '<img src=x onerror=alert(2)>', status: 'mr_created', mr_url: 'javascript:alert(3)', fix_attempts: 0, modified_tests: [] }],
    error: '<iframe src=//evil.example></iframe> échec',
    phases: [{ phase: 'agent_started', at: ISO(1), issue: 7, repo: null, detail: '<svg onload=alert(4)>' }],
  });
  const h = await clientHarness({ handler: url => url.startsWith('api/history-page')
    ? (url.includes('issue=7') ? pageResponse([hostile]) : pageResponse([hostile]))
    : url.startsWith('api/stats') ? response({ total_runs: 1, cost_records: 0 }) : response([]) });
  await h.run('refreshHistory()'); await flush();
  const rows = h.d.get('history-rows').innerHTML;
  assert.ok(rows.includes('&lt;script&gt;'));
  assert.ok(rows.includes('&lt;img'));
  assert.ok(!rows.includes('<script>'));
  assert.ok(!rows.includes('<img'));
  assert.ok(!rows.includes('href="javascript:'));
  // Panneau détail : même discipline d'échappement (chronologie + causes).
  h.run('toggleRunDetail(0)'); await flush();
  const detail = h.d.get('history-rows').innerHTML;
  assert.ok(detail.includes('&lt;svg'));
  assert.ok(detail.includes('&lt;iframe'));
  assert.ok(!detail.includes('<svg'));
  assert.ok(!detail.includes('<iframe'));
});

test('secret factice dans stdout, stderr et messages d erreur : jamais affiché', async () => {
  const secretLog = [
    'stdout: jeton GitLab glpat-FAKEFAKE12FAKE34 exposé',
    'stderr: AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE',
    'Authorization: Bearer faketokenvalue1234567890',
    'env: GITLAB_TOKEN=superfaketokenvalue',
  ].join('\n');
  const leaky = goodRun(21, { error: 'git push a échoué avec GITLAB_TOKEN=superfaketokenvalue' });
  const h = await clientHarness({ handler: url => url.startsWith('api/history-page')
    ? pageResponse([leaky]) : url.startsWith('api/stats') ? response({ total_runs: 1, cost_records: 0 }) : response([]) });
  // Affichage du log (stdout/stderr) : formes de jetons masquées.
  h.run("logText=" + JSON.stringify(secretLog) + ";renderLogText();");
  const shown = h.d.get('content').textContent;
  for (const needle of ['glpat-FAKEFAKE12FAKE34', 'AKIAIOSFODNN7EXAMPLE', 'faketokenvalue1234567890', 'superfaketokenvalue'])
    assert.ok(!shown.includes(needle), 'le secret ne doit pas s\'afficher : ' + needle);
  assert.ok(shown.includes('glpat-***') && shown.includes('GITLAB_TOKEN=***'));
  assert.ok(shown.includes('Bearer ***') || shown.includes('Authorization: ***'));
  // Message d'erreur du run, affiché dans le panneau détail : masqué aussi.
  await h.run('refreshHistory()'); await flush();
  h.run('toggleRunDetail(0)'); await flush();
  const detail = h.d.get('history-rows').innerHTML;
  assert.ok(!detail.includes('superfaketokenvalue'));
  assert.ok(detail.includes('GITLAB_TOKEN=***'));
});

test('détail d un run : chronologie, durées réelles, causes classées, coût honnête, tentatives', async () => {
  const run = goodRun(22, {
    attempt_id: '333333333333', attempt_no: 2,
    phases: [
      { phase: 'started', at: ISO(10), issue: null, repo: null, detail: null },
      { phase: 'tasks_selected', at: ISO(9.9), issue: 7, repo: null, detail: null },
      { phase: 'agent_started', at: ISO(9.8), issue: 7, repo: null, detail: null },
      { phase: 'agent_finished', at: ISO(9.3), issue: 7, repo: null, detail: null },
      { phase: 'tests_attempted', at: ISO(9), repo: 'repo-a', detail: null },
      { phase: 'tests_finished', at: ISO(8.5), repo: 'repo-a', detail: 'tests en échec' },
      { phase: 'push_attempted', at: ISO(8), repo: 'repo-a', detail: null },
      { phase: 'pushed', at: ISO(7.5), repo: 'repo-a', detail: null },
    ],
    repo_results: [{ repo_name: 'repo-a', status: 'tests_failed', mr_url: null, fix_attempts: 2, modified_tests: ['tests/x.spec.ts'] }],
    outcome: 'error', tasks_ok: 0, tasks_ko: 1,
    ai: { calls: 4, retries: 1, failed: 1, timeouts: 1, total_sec: 120,
      by_action: { dev: { calls: 2, failed: 0, timeouts: 0, total_sec: 80, models: ['glm-flash/glm-5.3-flash'] },
                   fix: { calls: 2, failed: 1, timeouts: 1, total_sec: 40, models: ['glm-flash/glm-5.3-flash'] } } },
    stopped_reason: null,
  });
  const other = goodRun(23, { attempt_no: 1, outcome: 'interrupted', error: 'tentative précédente' });
  const h = await clientHarness({ handler: url => {
    if (url.startsWith('api/history-page?issue=7')) return pageResponse([run, other]);
    if (url.startsWith('api/history-page')) return pageResponse([run]);
    if (url.startsWith('api/stats')) return response({ total_runs: 2, cost_records: 0 });
    return response([]);
  }});
  await h.run('refreshHistory()'); await flush();
  h.run('toggleRunDetail(0)'); await flush();
  const detail = h.d.get('history-rows').innerHTML;
  // Corrélation demandée : identifiant de tâche et de tentative.
  assert.ok(detail.includes('333333333333') && detail.includes('tentative'));
  assert.ok(detail.includes('7'));
  // Chronologie : événements normalisés avec horodatages réels.
  assert.ok(detail.includes('début') && detail.includes('Push tenté') && detail.includes('Poussé'));
  assert.ok(detail.includes('échec de test') && detail.includes('2 tentative(s) de correction'));
  // Durées par étape issues des horodatages réels (0.5 h = 30 min par tranche).
  assert.ok(detail.includes('30min') || detail.includes('30min 0s'), 'durées calculées depuis les horodatages');
  // Causes classées : technique ≠ sécurité.
  assert.ok(detail.includes('Erreurs techniques') && detail.includes('tests en échec'));
  assert.ok(!detail.includes('Blocages de sécurité'));
  // Coût : honnête quand il n'existe pas.
  assert.ok(detail.includes('Coût : non mesuré'));
  // Tentatives : chargement paresseux par issue, y compris l'interruption.
  await flush(); await flush();
  assert.ok(detail.includes('interrompu') || h.d.get('history-rows').innerHTML.includes('interrompu'));
  // Les temps IA mesurés apparaissent avec leur action.
  assert.ok(detail.includes('IA Génération') && detail.includes('IA Correction'));
});

test('coût présent ET marqué estimation : affiché avec son drapeau, jamais comme exact', async () => {
  const priced = goodRun(30, { cost: 0.42, cost_unit: 'EUR', cost_estimated: true });
  const h = await clientHarness({ handler: url => url.startsWith('api/history-page')
    ? pageResponse([priced]) : url.startsWith('api/stats') ? response({ total_runs: 1, cost_records: 1, total_cost: 0.42, total_cost_estimated: true }) : response([]) });
  await h.run('refreshHistory()'); await flush();
  h.run('toggleRunDetail(0)'); await flush();
  const detail = h.d.get('history-rows').innerHTML;
  assert.ok(detail.includes('0.42') && detail.includes('estimation'));
  const cards = h.d.get('stats-cards').innerHTML;
  assert.ok(cards.includes('0.42') && cards.includes('estimation'));
});

test('régression : liens MR sûrs, badge tentative, pagination et panneau non-open par défaut', async () => {
  const mr = goodRun(31, { attempt_no: 3,
    repo_results: [{ repo_name: 'repo-a', status: 'mr_created', mr_url: 'https://gitlab.example/g/r/-/merge_requests/31', fix_attempts: 0, modified_tests: [] }] });
  const h = await clientHarness({ handler: url => url.startsWith('api/history-page')
    ? (url.includes('issue=') && !url.includes('limit=50') ? pageResponse([mr]) : pageResponse([mr]))
    : url.startsWith('api/stats') ? response({ total_runs: 1, cost_records: 0 }) : response([]) });
  await h.run('refreshHistory()'); await flush();
  const rows = h.d.get('history-rows').innerHTML;
  assert.ok(rows.includes('href="https://gitlab.example/g/r/-/merge_requests/31"'));
  assert.ok(rows.includes('rel="noopener noreferrer"'));
  assert.ok(rows.includes('tentative n°3'));
  assert.ok(!rows.includes('detail-row'), 'aucun panneau détail ouvert sans clic');
  // Un clic ouvre, un second ferme.
  h.run('toggleRunDetail(0)'); await flush();
  assert.ok(h.d.get('history-rows').innerHTML.includes('detail-row'));
  h.run('toggleRunDetail(0)'); await flush();
  assert.ok(!h.d.get('history-rows').innerHTML.includes('detail-row'));
});
