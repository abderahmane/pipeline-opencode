'use strict';
// Tests du lot 83 — arrêt propre du visualiseur (VIE-09).
//
//   SIGTERM/SIGINT ferment le serveur : plus aucune nouvelle connexion, les
//   connexions inactives sont fermées tout de suite, les requêtes en cours
//   ont 5 s (garde-fou closeAllConnections), puis le processus sort avec le
//   code 0 et un message explicite. Avant ce lot, le signal par défaut tuait
//   le processus en pleine réponse.
//
// Contrairement aux suites VM (test_viewer_*), ces tests lancent le VRAI
// processus : les signaux s'adressent à un processus, pas à une VM.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const net = require('node:net');
const SCRIPT = path.join(__dirname, '..', 'log-viewer.js');

let portCourant = 7600;
function prochainPort() { return ++portCourant; }

function demarre(envSup) {
  const port = prochainPort();
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'viewer-lot83-'));
  const child = spawn(process.execPath, [SCRIPT], {
    env: { ...process.env, DATA_DIR: dataDir, LOG_VIEWER_HOST: '127.0.0.1',
           LOG_VIEWER_PORT: String(port), ...envSup },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let out = '', err = '', engage = false;
  return new Promise((resolve, reject) => {
    const garde = setTimeout(() => reject(new Error('démarrage : ' + err)), 5000);
    child.stderr.on('data', b => { err += b; });
    child.stdout.on('data', b => {
      out += b;
      // garde anti-double-planification : un second chunk stdout ne relance
      // pas la résolution (le message d'arrêt arrive sur le même flux).
      if (engage || !out.includes('http://')) return;
      engage = true;
      clearTimeout(garde);
      setTimeout(() => resolve({ child, port, out: () => out }),
                 150); // laisse la boucle du serveur finir de s'installer
    });
    child.once('error', e => { clearTimeout(garde); reject(e); });
  });
}

function arrete(child, borneMs) {
  return new Promise(resolve => {
    const t0 = Date.now();
    child.once('exit', (code, signal) => resolve({ code, signal, delai: Date.now() - t0 }));
    setTimeout(() => { child.kill('SIGKILL'); resolve({ code: -1, signal: 'TIMEOUT', delai: borneMs }); },
               borneMs);
  });
}

test('VIE-09 : SIGTERM ferme le serveur proprement (code 0, message explicite)', async () => {
  const { child, out } = await demarre({});
  child.kill('SIGTERM');
  const fin = await arrete(child, 5000);
  assert.equal(fin.code, 0, 'code de sortie 0 (fin=' + JSON.stringify(fin) + ')');
  assert.match(out(), /signal SIGTERM — arrêt propre/);
});

test('VIE-09 : SIGINT ferme le serveur tout aussi proprement', async () => {
  const { child, out } = await demarre({});
  child.kill('SIGINT');
  const fin = await arrete(child, 5000);
  assert.equal(fin.code, 0, 'code de sortie 0 (fin=' + JSON.stringify(fin) + ')');
  assert.match(out(), /signal SIGINT — arrêt propre/);
});

test('VIE-09 : une connexion keep-alive INACTIVE est fermée immédiatement', async () => {
  const { child, port } = await demarre({});
  const agent = new http.Agent({ keepAlive: true, maxSockets: 1 });
  await new Promise((resolve, reject) => {
    http.get({ host: '127.0.0.1', port, path: '/', agent }, res => {
      res.resume(); res.on('end', resolve);
    }).on('error', reject);
  });
  child.kill('SIGTERM');
  const fin = await arrete(child, 5000);
  agent.destroy();
  assert.equal(fin.code, 0, 'code de sortie 0 (fin=' + JSON.stringify(fin) + ')');
  assert.ok(fin.delai < 4000, 'fermeture rapide (idle) : ' + fin.delai + ' ms');
});

test('VIE-09 : une connexion ACTIVE tient 5 s puis est fermée de force (code 0)', async () => {
  const { child, port } = await demarre({});
  const sock = net.connect(port, '127.0.0.1');
  await new Promise(resolve => sock.once('connect', resolve));
  sock.write('GET /api/logs HTTP/1.1\r\nHost: x\r\n'); // en-têtes volontairement incomplets
  await new Promise(resolve => setTimeout(resolve, 200));
  child.kill('SIGTERM');
  const fin = await arrete(child, 9000);
  sock.destroy();
  assert.equal(fin.code, 0, 'code de sortie 0 (fin=' + JSON.stringify(fin) + ')');
  assert.ok(fin.delai >= 4000, 'le garde-fou attend la grâce de 5 s : ' + fin.delai + ' ms');
  assert.ok(fin.delai < 8000, 'mais pas plus : ' + fin.delai + ' ms');
});
