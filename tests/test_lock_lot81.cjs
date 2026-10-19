'use strict';
// Lot 81 — outils lockfile : comparaison complète et insensible à l'ordre
// (compare-lock.js) et refus des ARG dupliqués (sync-args.js).
//
// Constats opérateur refermés ici :
//   3. compare-lock.js ignorait lockfileVersion, les dépendances indirectes
//      (déclenchées par chaque paquet), os/cpu, le statut optional — sortie 0
//      sur des changements réels ; à l'inverse, un réordonnancement des
//      dépendances déclenchait une fausse alerte.
//   4. sync-args.js ne lisait que la PREMIÈRE déclaration de chaque ARG :
//      un `ARG ECC_VERSION=0.0.0` ajouté après le vrai passait inaperçu.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');

const OUTILS = path.join(__dirname, '..', 'docker', 'npm-tools');
const COMPARE = path.join(OUTILS, 'compare-lock.js');
const SYNC = path.join(OUTILS, 'sync-args.js');

function dossierTemp() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'lot81-outils-'));
}

function ecrireJson(p, donnees) {
  fs.writeFileSync(p, JSON.stringify(donnees, null, 2));
}

function lancer(script, args) {
  try {
    const out = execFileSync(process.execPath, [script, ...args], { encoding: 'utf8' });
    return { code: 0, out };
  } catch (e) {
    return { code: e.status === undefined ? 1 : e.status, out: (e.stdout || '') + (e.stderr || '') };
  }
}

function lockDeBase() {
  return {
    name: 'demo',
    version: '1.0.0',
    lockfileVersion: 3,
    packages: {
      '': { name: 'demo', version: '1.0.0', dependencies: { a: '^1.0.0', b: '^2.0.0' } },
      'node_modules/a': {
        version: '1.2.3', resolved: 'https://reg/a', integrity: 'sha512-AAA',
        dependencies: { c: '^1.0.0' },
      },
      'node_modules/b': {
        version: '2.3.4', resolved: 'https://reg/b', integrity: 'sha512-BBB',
        os: ['!win32'], cpu: ['x64'], optional: true,
      },
      'node_modules/c': { version: '1.0.5', resolved: 'https://reg/c', integrity: 'sha512-CCC' },
    },
  };
}

// --- compare-lock : comparaison complète, insensible à l'ordre ---------------

test('compare-lock : deux lockfiles identiques passent', () => {
  const d = dossierTemp();
  const a = path.join(d, 'commis.json');
  const b = path.join(d, 'recalcule.json');
  ecrireJson(a, lockDeBase());
  ecrireJson(b, lockDeBase());
  assert.strictEqual(lancer(COMPARE, [a, b]).code, 0);
});

test('compare-lock : un réordonnancement des dépendances ne fait plus fausse alerte', () => {
  const d = dossierTemp();
  const a = path.join(d, 'commis.json');
  const b = path.join(d, 'recalcule.json');
  const base = lockDeBase();
  const inverse = lockDeBase();
  inverse.packages[''].dependencies = { b: '^2.0.0', a: '^1.0.0' };       // racine
  inverse.packages['node_modules/a'].dependencies = { c: '^1.0.0' };      // entrée déjà triée
  inverse.packages['node_modules/b'] = { cpu: ['x64'], optional: true,   // clés inversées
    os: ['!win32'], integrity: 'sha512-BBB', resolved: 'https://reg/b', version: '2.3.4' };
  ecrireJson(a, base);
  ecrireJson(b, inverse);
  assert.strictEqual(lancer(COMPARE, [a, b]).code, 0);
});

test('compare-lock : un lockfileVersion différent est détecté', () => {
  const d = dossierTemp();
  const a = path.join(d, 'commis.json');
  const b = path.join(d, 'recalcule.json');
  const mute = lockDeBase();
  mute.lockfileVersion = 2;
  ecrireJson(a, lockDeBase());
  ecrireJson(b, mute);
  const r = lancer(COMPARE, [a, b]);
  assert.strictEqual(r.code, 1);
  assert.match(r.out, /lockfileVersion/);
});

test('compare-lock : une dépendance indirecte modifiée est détectée', () => {
  const d = dossierTemp();
  const a = path.join(d, 'commis.json');
  const b = path.join(d, 'recalcule.json');
  const mute = lockDeBase();
  mute.packages['node_modules/a'].dependencies.c = '^1.1.0';   // aucun version/resolved changé
  ecrireJson(a, lockDeBase());
  ecrireJson(b, mute);
  const r = lancer(COMPARE, [a, b]);
  assert.strictEqual(r.code, 1);
  assert.match(r.out, /node_modules\/a/);
});

test('compare-lock : contraintes de système, processeur et statut optionnel', () => {
  const d = dossierTemp();
  const mute = lockDeBase();
  mute.packages['node_modules/b'].os = ['win32'];
  mute.packages['node_modules/b'].cpu = ['arm64'];
  mute.packages['node_modules/b'].optional = false;
  const a = path.join(d, 'commis.json');
  const b = path.join(d, 'recalcule.json');
  ecrireJson(a, lockDeBase());
  ecrireJson(b, mute);
  const r = lancer(COMPARE, [a, b]);
  assert.strictEqual(r.code, 1);
  assert.match(r.out, /os/);
  assert.match(r.out, /cpu/);
  assert.match(r.out, /optional/);
});

test('compare-lock : un paquet retiré reste détecté', () => {
  const d = dossierTemp();
  const a = path.join(d, 'commis.json');
  const b = path.join(d, 'recalcule.json');
  const mute = lockDeBase();
  delete mute.packages['node_modules/c'];
  ecrireJson(a, lockDeBase());
  ecrireJson(b, mute);
  const r = lancer(COMPARE, [a, b]);
  assert.strictEqual(r.code, 1);
  assert.match(r.out, /node_modules\/c/);
});

// --- sync-args : ARG dupliqués refusés ---------------------------------------

function outilsDeBase(d) {
  ecrireJson(path.join(d, 'package-lock.json'), {
    lockfileVersion: 3,
    packages: {
      'node_modules/opencode-ai': { version: '9.9.9', integrity: 'sha512-o' },
      'node_modules/ecc-universal': { version: '2.2.3', integrity: 'sha512-e' },
      'node_modules/ecc-agentshield': { version: '1.6.0', integrity: 'sha512-a' },
    },
  });
  ecrireJson(path.join(d, 'package.json'), {
    dependencies: { 'opencode-ai': '9.9.9', 'ecc-universal': '2.2.3', 'ecc-agentshield': '1.6.0' },
  });
}

function dockerfileAligne({ doublon = false } = {}) {
  const lignes = [
    'FROM node:24',
    'ARG OPENCODE_AI_VERSION=9.9.9',
    'ARG OPENCODE_AI_SHA512=sha512-o',
    'ARG ECC_VERSION=2.2.3',
    'ARG ECC_SHA512=sha512-e',
    'ARG AGENTSHIELD_VERSION=1.6.0',
    'ARG AGENTSHIELD_SHA512=sha512-a',
  ];
  if (doublon) lignes.push('ARG ECC_VERSION=0.0.0');   // le piège, juste après
  lignes.push('RUN npm ci');
  return lignes.join('\n') + '\n';
}

test('sync-args --check : Dockerfile aligné sans doublon passe', () => {
  const d = dossierTemp();
  outilsDeBase(d);
  const df = path.join(d, 'Dockerfile');
  fs.writeFileSync(df, dockerfileAligne());
  assert.strictEqual(lancer(SYNC, ['--check', path.join(d, 'package-lock.json'), df]).code, 0);
});

test('sync-args --check : un ARG ECC_VERSION dupliqué est refusé', () => {
  const d = dossierTemp();
  outilsDeBase(d);
  const df = path.join(d, 'Dockerfile');
  fs.writeFileSync(df, dockerfileAligne({ doublon: true }));
  const r = lancer(SYNC, ['--check', path.join(d, 'package-lock.json'), df]);
  assert.strictEqual(r.code, 1);
  assert.match(r.out, /ECC_VERSION/);
  assert.match(r.out, /2 fois/);
});

test('sync-args (mode écriture) : un doublon refuse de réparer et ne touche pas au fichier', () => {
  const d = dossierTemp();
  outilsDeBase(d);
  const df = path.join(d, 'Dockerfile');
  const texte = dockerfileAligne({ doublon: true });
  fs.writeFileSync(df, texte);
  const r = lancer(SYNC, [path.join(d, 'package-lock.json'), df]);
  assert.strictEqual(r.code, 1);
  assert.strictEqual(fs.readFileSync(df, 'utf8'), texte);   // rien n'a été réécrit
});

test('sync-args --check : une vraie dérive d\'ARG reste détectée (non-régression)', () => {
  const d = dossierTemp();
  outilsDeBase(d);
  const df = path.join(d, 'Dockerfile');
  fs.writeFileSync(df, dockerfileAligne().replace('ECC_VERSION=2.2.3', 'ECC_VERSION=9.8.7'));
  const r = lancer(SYNC, ['--check', path.join(d, 'package-lock.json'), df]);
  assert.strictEqual(r.code, 1);
  assert.match(r.out, /ECC_VERSION/);
});
