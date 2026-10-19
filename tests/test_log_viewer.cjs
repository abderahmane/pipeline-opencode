'use strict';
// Tests HTTP réels, fichiers temporaires, sans dépendance npm ni service externe.
const { test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const vm = require('node:vm');
const { spawn } = require('node:child_process');

const script = path.resolve(__dirname, '..', 'log-viewer.js');
const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'viewer-tests-'));
const logDir = path.join(dir, '.pipeline-logs');
const historyFile = path.join(dir, 'history.jsonl');
const password = 'only-for-tests:é&!';
const children = [];
let viewer;
let authViewer;

function request(port, url, options = {}) {
  return new Promise((resolve, reject) => {
    const req = http.request({
      hostname: '127.0.0.1', port, path: url,
      method: options.method || 'GET',
      headers: options.headers || {},
    }, res => {
      const chunks = [];
      res.on('data', b => chunks.push(b));
      res.on('end', () => resolve({
        status: res.statusCode, headers: res.headers,
        body: Buffer.concat(chunks).toString('utf8'),
      }));
    });
    req.on('error', reject);
    req.setTimeout(3000, () => req.destroy(new Error('HTTP timeout')));
    req.end();
  });
}

function launch(overrides = {}) {
  return new Promise((resolve, reject) => {
    // Ne transmet pas les identifiants PromptQL/GitLab ou le reste de l'env.
    const child = spawn(process.execPath, [script], {
      env: {
        PATH: process.env.PATH,
        LOG_DIR: logDir, HISTORY_FILE: historyFile,
        LOG_VIEWER_PORT: '0', LOG_VIEWER_HOST: '127.0.0.1',
        ...overrides,
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    children.push(child);
    let output = '';
    let error = '';
    child.stderr.on('data', b => { error += b; });
    const timer = setTimeout(() => {
      child.kill(); reject(new Error('startup timeout: ' + error));
    }, 5000);
    child.stdout.on('data', b => {
      output += b;
      const match = /http:\/\/[^:\s]+:(\d+)/.exec(output);
      if (match) {
        clearTimeout(timer);
        resolve({ child, port: Number(match[1]) });
      }
    });
    child.once('error', e => { clearTimeout(timer); reject(e); });
    child.once('exit', code => {
      clearTimeout(timer);
      if (!/http:\/\//.test(output)) reject(new Error('exit ' + code + ': ' + error));
    });
  });
}

before(async () => {
  fs.mkdirSync(logDir);
  fs.writeFileSync(path.join(logDir, '42.log'), 'test log\n');
  fs.writeFileSync(path.join(logDir, '23.log'), 'older\n');
  fs.utimesSync(path.join(logDir, '23.log'), 100000, 100000);
  fs.writeFileSync(path.join(logDir, 'private.txt'), 'secret');
  fs.writeFileSync(path.join(logDir, '.hidden.log'), 'secret');
  fs.writeFileSync(path.join(logDir, 'not a valid.log'), 'secret');
  fs.mkdirSync(path.join(logDir, 'folder.log'));
  const sibling = path.join(dir, '.pipeline-logs-secret');
  fs.mkdirSync(sibling);
  fs.writeFileSync(path.join(sibling, 'x.log'), 'SECRET');
  fs.symlinkSync(path.join(sibling, 'x.log'), path.join(logDir, 'link.log'));
  fs.symlinkSync(path.join(logDir, '42.log'), path.join(logDir, 'internal-link.log'));
  fs.symlinkSync('/does/not/exist', path.join(logDir, 'dangling.log'));
  fs.linkSync(path.join(sibling, 'x.log'), path.join(logDir, 'hardlink.log'));
  fs.writeFileSync(historyFile, [
    JSON.stringify({
      started_at: new Date().toISOString(), outcome: 'completed', tasks_ok: 1,
      tasks_ko: 0, duration_sec: 10, branch_name: 'safe-branch',
      repo_results: [{ repo_name: 'r', status: 'no_changes' }],
    }),
    '{corrupt', 'null', '[]', '{"repo_results":[null]}',
    JSON.stringify({
      started_at: new Date().toISOString(), outcome: 'error', tasks_ok: 0,
      tasks_ko: 1, duration_sec: 20, branch_name: 'latest', repo_results: [],
    }),
  ].join('\n'));
  viewer = await launch();
  authViewer = await launch({ LOG_VIEWER_PASSWORD: password });
});

after(async () => {
  await Promise.all(children.map(child => new Promise(resolve => {
    if (child.exitCode !== null || child.signalCode !== null) return resolve();
    child.once('exit', resolve);
    child.kill('SIGTERM');
  })));
  fs.rmSync(dir, { recursive: true, force: true });
});

test('page et deep-link fonctionnent en loopback', async () => {
  const response = await request(viewer.port, '/?log=42.log');
  assert.equal(response.status, 200);
  assert.match(response.body, /OpenCode/);
  assert.equal(response.headers['cache-control'], 'no-store');
  assert.equal(response.headers['x-content-type-options'], 'nosniff');
});

test('liste triée : seulement fichiers .log réguliers sans liens', async () => {
  const response = await request(viewer.port, '/api/logs');
  assert.equal(response.status, 200);
  assert.deepEqual(JSON.parse(response.body), ['42.log', '23.log']);
});

test('lecture normale du log', async () => {
  const response = await request(viewer.port, '/api/log/42.log');
  assert.equal(response.status, 200);
  assert.equal(response.body, 'test log\n');
});

const rejectedPaths = [
  ['/api/log/', 400],
  ['/api/log/%E0%A4%A', 400],
  ['/api/log/%', 400],
  ['/api/log/..%2F.pipeline-logs-secret%2Fx.log', 400],
  ['/api/log/..%5Cx.log', 400],
  ['/api/log/%2Fetc%2Fpasswd', 400],
  ['/api/log/%252e%252e%252fx.log', 400],
  ['/api/log/42.log%00', 400],
  ['/api/log/private.txt', 400],
  ['/api/log/.hidden.log', 400],
  ['/api/log/absent.log', 404],
  ['/api/log/folder.log', 404],
  ['/api/log/link.log', 404],
  ['/api/log/internal-link.log', 404],
  ['/api/log/dangling.log', 404],
  ['/api/log/hardlink.log', 404],
  ['/api/log/' + 'a'.repeat(201) + '.log', 400],
];
for (const [url, expected] of rejectedPaths) {
  test('refuse et survit : ' + url, async () => {
    assert.equal((await request(viewer.port, url)).status, expected);
    const next = await request(viewer.port, '/api/log/42.log');
    assert.equal(next.status, 200);
    assert.equal(viewer.child.exitCode, null);
  });
}

test('fichier FIFO ne bloque pas le serveur', async () => {
  const { execFileSync } = require('node:child_process');
  const fifo = path.join(logDir, 'pipe.log');
  execFileSync('mkfifo', [fifo]);
  try {
    assert.equal((await request(viewer.port, '/api/log/pipe.log')).status, 404);
    assert.equal((await request(viewer.port, '/api/log/42.log')).status, 200);
  } finally { fs.unlinkSync(fifo); }
});

test('historique : récent en premier et JSON corrompu ignoré', async () => {
  const response = await request(viewer.port, '/api/history?limit=1');
  assert.equal(response.status, 200);
  const rows = JSON.parse(response.body);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].branch_name, 'latest');
  assert.equal(JSON.parse((await request(viewer.port, '/api/history')).body).length, 2);
});

test('statistiques conservent les résultats attendus', async () => {
  const response = await request(viewer.port, '/api/stats?days=7');
  assert.equal(response.status, 200);
  const stats = JSON.parse(response.body);
  assert.equal(stats.days, 7);
  assert.equal(stats.total_runs, 2);
  assert.equal(stats.avg_duration_sec, 15);
  assert.equal(stats.success_rate, 100);
});

for (const [param, max, api] of [
  ['limit', 500, 'history'], ['days', 3650, 'stats'],
]) {
  test('paramètres ' + param + ' invalides rejetés', async () => {
    for (const invalid of ['0', '-1', '', 'abc', '1.5', '1e2', '5abc', '01',
      String(max + 1), '99999999999999999999']) {
      assert.equal((await request(viewer.port,
        '/api/' + api + '?' + param + '=' + invalid)).status, 400, invalid);
    }
    assert.equal((await request(viewer.port,
      '/api/' + api + '?' + param + '=1&' + param + '=2')).status, 400);
    assert.equal((await request(viewer.port,
      '/api/' + api + '?' + param + '=' + max)).status, 200);
  });
}

test('auth obligatoire pour HTML et tous les endpoints si mot de passe configuré', async () => {
  for (const url of ['/', '/api/logs', '/api/log/42.log', '/api/history', '/api/stats']) {
    const denied = await request(authViewer.port, url);
    assert.equal(denied.status, 401);
    assert.match(denied.headers['www-authenticate'], /^Basic /);
    assert.equal((await request(authViewer.port, url, { headers: {
      Authorization: 'Basic ' + Buffer.from('logs:' + password).toString('base64'),
    } })).status, 200);
  }
});

test('auth : mauvais user/token/format refusés, secret absent des réponses', async () => {
  for (const token of [
    'Basic ' + Buffer.from('logs:wrong').toString('base64'),
    'Basic ' + Buffer.from('other:' + password).toString('base64'),
    'Bearer abc', 'Basic !!!', 'Basic',
  ]) {
    const response = await request(authViewer.port, '/', { headers: { Authorization: token } });
    assert.equal(response.status, 401);
    assert.ok(!response.body.includes(password));
  }
});

test('non-loopback sans mot de passe : refuse de démarrer', async () => {
  await assert.rejects(launch({ LOG_VIEWER_HOST: '0.0.0.0' }), /PASSWORD requis/);
});

test('non-loopback avec mot de passe : fonctionne et exige auth', async () => {
  const exposed = await launch({ LOG_VIEWER_HOST: '0.0.0.0', LOG_VIEWER_PASSWORD: password });
  assert.equal((await request(exposed.port, '/')).status, 401);
});

test('port invalide : refuse de démarrer', async () => {
  await assert.rejects(launch({ LOG_VIEWER_PORT: 'invalid' }), /PORT invalide/);
});

test('méthodes et routes inconnues', async () => {
  const response = await request(viewer.port, '/api/logs', { method: 'POST' });
  assert.equal(response.status, 405);
  assert.equal(response.headers.allow, 'GET');
  assert.equal((await request(viewer.port, '/unknown')).status, 404);
});

test('Host malformé ne contrôle pas le parsing', async () => {
  assert.equal((await request(viewer.port, '/api/logs', {
    headers: { Host: '[invalid' },
  })).status, 200);
});

test('erreur disque interne => 500 générique puis serveur récupérable', async () => {
  const isolated = await launch({ HISTORY_FILE: logDir });
  assert.equal((await request(isolated.port, '/api/history')).status, 404);
  const configFile = path.join(dir, 'log-root-file');
  fs.writeFileSync(configFile, 'x');
  const broken = await launch({ LOG_DIR: configFile });
  const response = await request(broken.port, '/api/logs');
  assert.equal(response.status, 500);
  assert.equal(response.body, 'erreur interne');
  assert.ok(!response.body.includes(dir));
  assert.equal((await request(broken.port, '/')).status, 200);
});

test('gros log : mémoire bornée, derniers 8 MiB et avertissement', async () => {
  const largeDir = path.join(dir, 'large');
  fs.mkdirSync(largeDir);
  const file = path.join(largeDir, 'big.log');
  fs.writeFileSync(file, Buffer.alloc(9 * 1024 * 1024, 97));
  fs.appendFileSync(file, 'TAIL');
  const instance = await launch({ LOG_DIR: largeDir });
  const response = await request(instance.port, '/api/log/big.log');
  assert.equal(response.status, 200);
  assert.match(response.body, /^\[log tronqué/);
  assert.ok(response.body.endsWith('TAIL'));
  assert.ok(Buffer.byteLength(response.body) < 8 * 1024 * 1024 + 100);
});

test('historique surdimensionné : 413 et serveur reste disponible', async () => {
  const largeFile = path.join(dir, 'large-history');
  fs.writeFileSync(largeFile, '');
  fs.truncateSync(largeFile, 16 * 1024 * 1024 + 1);
  const instance = await launch({ HISTORY_FILE: largeFile });
  assert.equal((await request(instance.port, '/api/history')).status, 413);
  assert.equal((await request(instance.port, '/api/stats')).status, 413);
  assert.equal((await request(instance.port, '/')).status, 200);
});

test('fichiers absents => listes vides', async () => {
  const missing = await launch({
    LOG_DIR: path.join(dir, 'absent'), HISTORY_FILE: path.join(dir, 'absent-history'),
  });
  assert.equal((await request(missing.port, '/api/logs')).body, '[]');
  assert.equal((await request(missing.port, '/api/history')).body, '[]');
  assert.equal((await request(missing.port, '/api/log/42.log')).status, 404);
});

test('config LOG_DIR relative et slash final', async () => {
  const relative = await launch({
    LOG_DIR: path.relative(process.cwd(), logDir) + '/',
  });
  assert.equal((await request(relative.port, '/api/log/42.log')).body, 'test log\n');
});

// Exécute le vrai JavaScript client dans un DOM minimal : pas juste un grep.
test('historique : échappe HTML et bloque les liens javascript/data', async () => {
  const response = await request(viewer.port, '/');
  const client = response.body.match(/<script[^>]*>([\s\S]*?)<\/script>/)[1];
  const elements = new Map();
  const getElement = id => {
    if (!elements.has(id)) elements.set(id, {
      innerHTML: '', textContent: '', className: '', appendChild() {},
      scrollTop: 0, clientHeight: 1, scrollHeight: 1,
    });
    return elements.get(id);
  };
  const malicious = [{
    started_at: new Date().toISOString(), outcome: '<img src=x onerror=alert(1)>',
    branch_name: '<script>alert(2)</script>', tasks_ok: '<svg onload=alert(3)>',
    tasks_ko: 0, duration_sec: 1,
    repo_results: [
      { repo_name: '<img src=x>', status: '" onmouseover="alert(4)',
        mr_url: 'javascript:alert(5)' },
      { repo_name: 'safe', status: 'mr_created',
        mr_url: 'https://gitlab.com/x?q="><img src=x>' },
      { repo_name: 'data', status: 'x', mr_url: 'data:text/html,evil' },
    ],
  }];
  const context = vm.createContext({
    AbortController, setTimeout, clearTimeout, window:{addEventListener(){}},
    document: {hidden:false, addEventListener(){}, getElementById: getElement, querySelectorAll: () => [],
      createElement: () => ({}) },
    location: { search: '' }, history: { replaceState() {} },
    URL, URLSearchParams, TextDecoder, atob, setInterval() {},
    fetch: async url => ({ ok: true, status: 200, json: async () => {
      if (url.startsWith('api/history-page')) return {records:malicious,snapshot:'x',next_offset:null};
      if (url.startsWith('api/stats')) return {
        success_rate: null, avg_duration_sec: 1, total_runs: '<img>',
        completed_runs: 0, total_tasks_ok: 0, total_tasks_ko: 0, total_mr_created: 0,
      };
      return [];
    } }),
  });
  vm.runInContext(client, context); // détecte aussi erreurs de syntaxe client
  await vm.runInContext('refreshHistory()', context);
  await vm.runInContext('refreshStats()', context);
  const html = getElement('history-rows').innerHTML;
  assert.ok(html.includes('&lt;script&gt;'));
  assert.ok(html.includes('&lt;img'));
  assert.ok(!html.includes('<script>'));
  assert.ok(!html.includes('<img'));
  assert.ok(!html.includes('href="javascript:'));
  assert.ok(!html.includes('href="data:'));
  assert.ok(html.includes('rel="noopener noreferrer"'));
  assert.ok(html.includes('href="https://gitlab.com/'));
  assert.ok(!getElement('stats-cards').innerHTML.includes('<img>'));
});// Régressions de fusion lots 1/2 + avant-tests : chemins d'état séparés et nouveaux résultats.
function integrationFixture(name) {
  const data = path.join(dir, name, 'data');
  const state = path.join(dir, name, 'state');
  fs.mkdirSync(path.join(data, '.pipeline-logs'), { recursive: true });
  fs.mkdirSync(state, { recursive: true });
  fs.writeFileSync(path.join(data, '.pipeline-logs', '99-backend.log'), 'live integrated log');
  fs.writeFileSync(path.join(data, '.pipeline-history.jsonl'),
    JSON.stringify({ outcome: 'error', branch_name: 'untrusted-data', repo_results: [] }) + '\n');
  fs.writeFileSync(path.join(state, '.pipeline-history.jsonl'),
    JSON.stringify({ outcome: 'invalid_repos', branch_name: 'trusted-state', tasks_ko: 1, repo_results: [] }) + '\n');
  return { data, state };
}

test('STATE_DIR isole l historique et DATA_DIR conserve les logs', async () => {
  const { data, state } = integrationFixture('isolated');
  const instance = await launch({
    DATA_DIR: data, STATE_DIR: state, LOG_DIR: '', HISTORY_FILE: '',
  });
  assert.equal((await request(instance.port, '/api/log/99-backend.log')).body, 'live integrated log');
  const rows = JSON.parse((await request(instance.port, '/api/history')).body);
  assert.equal(rows[0].branch_name, 'trusted-state');
  assert.equal(rows[0].outcome, 'invalid_repos');
});

for (const mode of ['absent', 'empty']) {
  test('STATE_DIR ' + mode + ' reprend DATA_DIR comme Python', async () => {
    const { data } = integrationFixture('fallback-' + mode);
    const overrides = { DATA_DIR: data, LOG_DIR: '', HISTORY_FILE: '' };
    if (mode === 'empty') overrides.STATE_DIR = '';
    const instance = await launch(overrides);
    const rows = JSON.parse((await request(instance.port, '/api/history')).body);
    assert.equal(rows[0].branch_name, 'untrusted-data');
  });
}

test('HISTORY_FILE explicite a priorité sur STATE_DIR', async () => {
  const { data, state } = integrationFixture('override');
  const instance = await launch({
    DATA_DIR: data, STATE_DIR: state, LOG_DIR: '',
    HISTORY_FILE: path.join(data, '.pipeline-history.jsonl'),
  });
  const rows = JSON.parse((await request(instance.port, '/api/history')).body);
  assert.equal(rows[0].branch_name, 'untrusted-data');
});

test('API stats inclut mémoire, OOM et AgentShield de l historique courant', async () => {
  const file = path.join(dir, 'current-statistics.jsonl');
  fs.writeFileSync(file, [
    { started_at: new Date().toISOString(), outcome: 'completed', tasks_ok: 1, tasks_ko: 0,
      duration_sec: 10, memory_peak_bytes: 1024, repo_results: [{ status: 'mr_created' }],
      agentshield: { critical: 0, high: 1, blocked: 0 } },
    { started_at: new Date().toISOString(), outcome: 'completed', tasks_ok: 0, tasks_ko: 1,
      duration_sec: 20, memory_peak_bytes: 2048, repo_results: [{ status: 'tests_oom' }],
      agentshield: { critical: 2, high: 3, blocked: 1 } },
  ].map(r => JSON.stringify(r)).join('\n'));
  const instance = await launch({ HISTORY_FILE: file });
  const stats = JSON.parse((await request(instance.port, '/api/stats')).body);
  assert.equal(stats.max_memory_peak_bytes, 2048);
  assert.equal(stats.avg_memory_peak_bytes, 1536);
  assert.equal(stats.total_tests_oom, 1);
  assert.equal(stats.shield_runs, 2);
  assert.equal(stats.total_shield_critical, 2);
  assert.equal(stats.total_shield_high, 4);
  assert.equal(stats.total_shield_blocked, 1);
  assert.equal(stats.success_rate, 50);
  assert.equal(stats.total_mr_created, 1);
});

test('API stats vide fournit aussi les champs mémoire et AgentShield', async () => {
  const instance = await launch({ HISTORY_FILE: path.join(dir, 'empty-stats') });
  const stats = JSON.parse((await request(instance.port, '/api/stats')).body);
  assert.equal(stats.max_memory_peak_bytes, null);
  assert.equal(stats.avg_memory_peak_bytes, null);
  assert.equal(stats.total_tests_oom, 0);
  assert.equal(stats.shield_runs, 0);
  assert.equal(stats.total_shield_blocked, 0);
});

test('nouveaux outcomes en erreur et branch_failed ne passe pas pour succès', async () => {
  const page = await request(viewer.port, '/');
  const client = page.body.match(/<script[^>]*>([\s\S]*?)<\/script>/)[1];
  const context = vm.createContext({
    AbortController, setTimeout, clearTimeout, window:{addEventListener(){}},
    document: {hidden:false, addEventListener(){},
      getElementById: () => ({ appendChild() {}, innerHTML: '', className: '', textContent: '' }),
      querySelectorAll: () => [],
    },
    location: { search: '' }, history: { replaceState() {} }, URL, URLSearchParams, TextDecoder, atob,
    setInterval() {}, fetch: async () => ({ ok: true, status: 200, json: async () => [] }),
  });
  vm.runInContext(client, context);
  for (const outcome of ['invalid_repos', 'no_repos_to_test']) {
    const badge = vm.runInContext('outcomeBadge({outcome:' + JSON.stringify(outcome) + '})', context);
    assert.match(badge, /badge-error/);
  }
  const badge = vm.runInContext(
    "outcomeBadge({outcome:'completed',tasks_ok:0,tasks_ko:0,repo_results:[{status:'branch_failed'}]})",
    context);
  assert.match(badge, /badge-error/);
  assert.doesNotMatch(badge, /badge-success/);
});

test('historique avec états lot2 et avant-tests reste lisible et compte les échecs', async () => {
  const file = path.join(dir, 'new-outcomes');
  fs.writeFileSync(file, [
    { started_at: new Date().toISOString(), outcome: 'invalid_repos', tasks_ok: 0, tasks_ko: 2, repo_results: [] },
    { started_at: new Date().toISOString(), outcome: 'no_repos_to_test', tasks_ok: 0, tasks_ko: 1,
      repo_results: [{ repo_name: 'front', status: 'branch_failed' }] },
    { started_at: new Date().toISOString(), outcome: 'completed', tasks_ok: 1, tasks_ko: 1,
      repo_results: [{ status: 'branch_failed' }, { status: 'mr_created' }] },
  ].map(r => JSON.stringify(r)).join('\n'));
  const instance = await launch({ HISTORY_FILE: file });
  const rows = JSON.parse((await request(instance.port, '/api/history')).body);
  assert.equal(rows.length, 3);
  const stats = JSON.parse((await request(instance.port, '/api/stats')).body);
  assert.equal(stats.total_tasks_ko, 4);
  assert.equal(stats.completed_runs, 1);
  assert.equal(stats.success_rate, 0);
});