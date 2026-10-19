#!/usr/bin/env node
// Lot 16 : aligne les ARG *_VERSION / *_SHA512 du Dockerfile sur package-lock.json.
//   node sync-args.js [--check] <package-lock.json> <Dockerfile>
// --check : n'écrit rien, sort en 1 si un ARG (ou package.json) diffère du lockfile (job CI npm-lock).
// Sans --check : réécrit les ARG (postUpgradeTasks de Renovate, ou à la main après un npm install).
// Lot 81 : l'outil ne lisait que la PREMIÈRE déclaration de chaque ARG — un second
// `ARG ECC_VERSION=0.0.0` inséré plus bas passait inaperçu (la vérification portait
// sur la vraie ligne, la déclaration piégée gardait la main au build). Chaque ARG
// géré doit être déclaré UNE SEULE FOIS avec une valeur : un doublon est refusé
// (sortie 1, rien n'est écrit) — c'est un signe de falsification, pas un état à réparer.
'use strict';
const fs = require('fs');
const path = require('path');

const TOOLS = { 'opencode-ai': 'OPENCODE_AI', 'ecc-universal': 'ECC', 'ecc-agentshield': 'AGENTSHIELD' };
const args = process.argv.slice(2);
const check = args[0] === '--check';
if (check) args.shift();
const [lockPath, dockerfilePath] = args;
if (!lockPath || !dockerfilePath) {
  console.error('usage : node sync-args.js [--check] <package-lock.json> <Dockerfile>');
  process.exit(2);
}
const lock = JSON.parse(fs.readFileSync(lockPath, 'utf8'));
const pkg = JSON.parse(fs.readFileSync(path.join(path.dirname(lockPath), 'package.json'), 'utf8'));
let text = fs.readFileSync(dockerfilePath, 'utf8');
const problems = [];
verifierDoublons();

function setArg(name, value) {
  const re = new RegExp('^ARG ' + name + '=(.*)$', 'm');
  const m = text.match(re);
  if (!m) { problems.push('ARG ' + name + ' absent du Dockerfile'); return; }
  // garde le format existant (avec ou sans le préfixe « sha512- »)
  const want = name.endsWith('_SHA512') && !m[1].startsWith('sha512-') ? value.replace(/^sha512-/, '') : value;
  if (m[1] !== want) {
    problems.push(name + ' : ' + (m[1] || '(vide)') + ' -> ' + want);
    text = text.replace(re, () => 'ARG ' + name + '=' + want);
  }
}

// Lot 81 : une déclaration doublonnée d'un ARG géré est fatale — le premier
// exemplaire serait aligné, le second garderait sa valeur piégée (la DERNIÈRE
// déclaration gagne au build). Détecté avant tout traitement, dans les deux modes.
function verifierDoublons() {
  for (const prefixe of Object.values(TOOLS)) {
    for (const nom of [prefixe + '_VERSION', prefixe + '_SHA512']) {
      const re = new RegExp('^ARG ' + nom + '(?:=.*)?$', 'gm');
      const n = (text.match(re) || []).length;
      if (n > 1) {
        console.error('sync-args : ARG ' + nom + ' déclaré ' + n + ' fois dans le Dockerfile '
          + '(une seule déclaration attendue) — vérification refusée, rien n\'est écrit ou validé.');
        process.exit(1);
      }
    }
  }
}

for (const [name, prefix] of Object.entries(TOOLS)) {
  const entry = (lock.packages || {})['node_modules/' + name];
  if (!entry || !entry.version || !entry.integrity) { problems.push(name + ' absent du lockfile'); continue; }
  if ((pkg.dependencies || {})[name] !== entry.version) {
    problems.push('package.json ' + name + ' = ' + (pkg.dependencies || {})[name] + ', lockfile = ' + entry.version);
  }
  setArg(prefix + '_VERSION', entry.version);
  setArg(prefix + '_SHA512', entry.integrity);
}

if (check) {
  if (problems.length) {
    console.error('Dockerfile / package.json pas alignés sur le lockfile :\n  ' + problems.join('\n  '));
    console.error('Correction : node docker/npm-tools/sync-args.js docker/npm-tools/package-lock.json Dockerfile');
    process.exit(1);
  }
  console.log('sync-args : ARG du Dockerfile alignés sur le lockfile');
} else {
  fs.writeFileSync(dockerfilePath, text);
  console.log(problems.length ? 'sync-args :\n  ' + problems.join('\n  ') : 'sync-args : rien à changer');
}
