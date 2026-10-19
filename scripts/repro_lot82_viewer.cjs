#!/usr/bin/env node
'use strict';
/* Reproduction PRÉALABLE (lot 82, reliquats audit) — viewer, état « jusqu'au lot 81 ».
 *
 * Prouve les 2 défauts côté log-viewer.js avant tout correctif :
 *   5. VIE-07 — le tri des événements produit un comparateur NaN quand un
 *      horodatage est illisible : l'ordre n'est plus garanti (un événement mal
 *      formé peut rester AVANT un événement daté, contraire à l'intention
 *      « sans horodatage → en fin de liste »).
 *   6. VIE-08 — aucune en-tête Content-Security-Policy sur la page servie.
 *
 * Exécution : node scripts/repro_lot82_viewer.cjs   (depuis la racine du dépôt)
 * Sortie :   N/2 défauts prouvés — attendu 2/2 AVANT correctif, 0/2 APRÈS.
 */
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const vm = require('node:vm');

const RACINE = path.resolve(process.env.REPRO_ROOT || process.cwd());
const DEFAUTS = [];

function constat(id, present, preuve) {
  if (present) { DEFAUTS.push(id); console.log(`[DÉFAUT] ${id} : ${preuve}`); }
  else console.log(`[corrigé] ${id} : ${preuve}`);
}

function demarrer() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'repro-lot82-'));
  fs.mkdirSync(path.join(dir, 'logs'));
  fs.writeFileSync(path.join(dir, 'history'), '');
  const child = spawn(process.execPath, [path.join(RACINE, 'log-viewer.js')], {
    env: { PATH: process.env.PATH, LOG_DIR: path.join(dir, 'logs'),
      HISTORY_FILE: path.join(dir, 'history'), LOG_VIEWER_HOST: '127.0.0.1', LOG_VIEWER_PORT: '0' },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  const port = new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('démarrage viewer : timeout')), 5000);
    let sortie = '';
    child.stdout.on('data', b => {
      sortie += b;
      const m = sortie.match(/127\.0\.0\.1:(\d+)/);
      if (m) { clearTimeout(timer); resolve(Number(m[1])); }
    });
    child.once('error', e => { clearTimeout(timer); reject(e); });
    child.stderr.on('data', b => { sortie += b; });
  });
  return { child, port, nettoyer: () => { try { child.kill(); } catch {} fs.rmSync(dir, { recursive: true, force: true }); } };
}

function get(port, route) {
  return new Promise((resolve, reject) => {
    http.get({ host: '127.0.0.1', port, path: route }, res => {
      let body = ''; res.on('data', b => body += b);
      res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, body }));
    }).on('error', reject);
  });
}

// VIE-07 : exécute le VRAI code client (extrait de la page) avec un DOM minimal,
// exactement comme le banc tests/viewer_refresh_harness.cjs.
async function triEvenements(html) {
  // Lot 82 : la balise porte un nonce CSP — extraire le CODE sans l'évaluer.
  const match = html.match(/<script[^>]*>([\s\S]*?)<\/script>/);
  if (!match) throw new Error('client absent');
  const els = new Map();
  const el = () => ({ textContent: '', innerHTML: '', hidden: false, className: 'view active',
    value: '', children: [], scrollTop: 0, clientHeight: 1, scrollHeight: 1, appendChild() {} });
  const get = id => { if (!els.has(id)) els.set(id, el()); return els.get(id); };
  const ctx = vm.createContext({
    document: { hidden: false, getElementById: get, createElement: el, querySelectorAll: () => [],
      addEventListener() {} },
    window: { addEventListener() {} },
    location: { search: '', pathname: '/' }, history: { replaceState() {} },
    URL, URLSearchParams, TextDecoder, atob, AbortController, Date,
    setInterval, setTimeout, clearTimeout, clearInterval, console,
  });
  vm.runInContext(match[1], ctx, { filename: 'client.js' });
  const rec = { phases: [{ phase: 'started', at: 'pas-une-date' }, { phase: 'built', at: '2026-01-01T00:00:00Z' }] };
  const brut = vm.runInContext(
    'JSON.stringify(eventsFromRecord(' + JSON.stringify(rec) + '))', ctx);
  return JSON.parse(brut);
}

(async () => {
  const env = demarrer();
  try {
    const port = await env.port;
    // ---------------------------------------------------------------- VIE-08
    const page = await get(port, '/');
    const csp = page.headers['content-security-policy'];
    constat('VIE-08', csp === undefined,
      `GET / → en-tête Content-Security-Policy ${csp === undefined ? 'ABSENT' : 'présent : ' + csp}`);

    // ---------------------------------------------------------------- VIE-07
    const evenements = await triEvenements(page.body);
    const horodatages = evenements.map(e => e.at);
    const malFormeAvantDate = horodatages[0] === 'pas-une-date' && horodatages[1] === '2026-01-01T00:00:00Z';
    constat('VIE-07', malFormeAvantDate,
      `eventsFromRecord → ordre des horodatages : ${JSON.stringify(horodatages)} — l'événement à horodatage ` +
      'illisible reste AVANT l\'événement daté (comparateur NaN : ordre non garanti)');
  } finally {
    env.nettoyer();
  }
  console.log(`\n${DEFAUTS.length}/2 défauts prouvés : ${DEFAUTS.join(', ') || 'aucun'}`);
  // Sortie explicite : le client peut avoir posé un setInterval qui garde la boucle en vie.
  process.exit(DEFAUTS.length ? 1 : 0);
})().catch(e => { console.error('REPRO ÉCHEC :', e.message); process.exit(2); });
