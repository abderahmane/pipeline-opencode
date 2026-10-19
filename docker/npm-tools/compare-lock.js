#!/usr/bin/env node
// Lot 16 : compare deux package-lock.json. Lot 81 : comparaison COMPLÈTE du
// lockfile, insensible à l'ORDRE des clés — avant, seuls version/resolved/integrity
// de chaque paquet et les dépendances racine (sérialisées en ordre d'écriture)
// étaient comparés : lockfileVersion, les dépendances indirectes (déclenchées par
// chaque paquet), os/cpu, le statut optional/dev/peer et les engines passaient
// inaperçus (sortie 0), tandis qu'un simple réordonnancement des dépendances
// déclenchait une fausse alerte. node compare-lock.js <committé> <recalculé par npm>
'use strict';
const fs = require('fs');
const [a, b] = process.argv.slice(2);
if (!a || !b) { console.error('usage : node compare-lock.js <committé> <recalculé>'); process.exit(2); }

// Canonicalisation récursive : les clés d'un objet sont TRIÉES (l'ordre
// d'écriture du lockfile ne porte aucun sens), les tableaux gardent leur ordre
// (une liste `os`/`cpu` réordonnée est une vraie divergence de contraintes).
const canonique = (v) => {
  if (Array.isArray(v)) return v.map(canonique);
  if (v && typeof v === 'object') {
    const tri = {};
    for (const k of Object.keys(v).sort()) tri[k] = canonique(v[k]);
    return tri;
  }
  return v;
};

const charge = (p) => {
  let tout;
  try { tout = JSON.parse(fs.readFileSync(p, 'utf8')); }
  catch (e) { console.error(`lockfile illisible : ${p} (${e.message})`); process.exit(2); }
  if (!tout || typeof tout !== 'object' || typeof tout.packages !== 'object') {
    console.error(`lockfile sans section packages : ${p}`); process.exit(2);
  }
  return tout;
};

// Renvoie dans `out` les chemins (notation pointée) qui diffèrent entre deux
// valeurs déjà canonicalisées. Les objets sont parcourus sur l'union des clés.
const ecarts = (A, B, prefixe, out) => {
  if (A === B || JSON.stringify(A) === JSON.stringify(B)) return;
  const objetA = A && typeof A === 'object' && !Array.isArray(A);
  const objetB = B && typeof B === 'object' && !Array.isArray(B);
  if (objetA && objetB) {
    for (const k of new Set([...Object.keys(A), ...Object.keys(B)])) {
      if (!(k in A)) out.push(`+ ${prefixe}${k}`);
      else if (!(k in B)) out.push(`- ${prefixe}${k}`);
      else ecarts(A[k], B[k], `${prefixe}${k}.`, out);
    }
  } else {
    out.push(`~ ${prefixe.replace(/\.$/, '')} : ${JSON.stringify(A)} -> ${JSON.stringify(B)}`);
  }
};

const A = charge(a);
const B = charge(b);
const diffs = [];

// Tout le niveau racine SAUF packages (lockfileVersion compris — un recalcul
// produit par un npm d'une autre génération doit alerter).
for (const k of new Set([...Object.keys(A), ...Object.keys(B)])) {
  if (k === 'packages') continue;
  if (!(k in A)) diffs.push(`+ ${k} (ajouté par npm)`);
  else if (!(k in B)) diffs.push(`- ${k} (retiré par npm)`);
  else ecarts(canonique(A[k]), canonique(B[k]), `${k}.`, diffs);
}

// Section packages : chaque entrée (directe ou indirecte) est comparée EN ENTIER
// — version, resolved, integrity, dependencies (les déclenchements indirects),
// os, cpu, engines, optional/dev/peer, bin... — ordre des clés ignoré.
const PA = canonique(A.packages);
const PB = canonique(B.packages);
for (const k of new Set([...Object.keys(PA), ...Object.keys(PB)])) {
  if (!(k in PA)) { diffs.push(`+ packages['${k}'] (ajouté par npm)`); continue; }
  if (!(k in PB)) { diffs.push(`- packages['${k}'] (retiré par npm)`); continue; }
  ecarts(PA[k], PB[k], `packages['${k}'].`, diffs);
}

if (diffs.length) {
  console.error(diffs.length + ' différence(s) entre le lockfile committé et celui de npm :');
  console.error('  ' + diffs.slice(0, 60).join('\n  '));
  console.error('Committez docker/npm-tools/package-lock.json produit par npm (artefact du job npm-lock),');
  console.error('puis : node docker/npm-tools/sync-args.js docker/npm-tools/package-lock.json Dockerfile');
  process.exit(1);
}
console.log('compare-lock : lockfile identique à celui que produit npm (contenu complet, ordre ignoré)');
