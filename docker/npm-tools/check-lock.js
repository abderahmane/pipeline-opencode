// Vérifie, au build, que le lockfile correspond aux ARG du Dockerfile (lot 14).
// Échoue si une version ou une empreinte sha512 diffère, ou si le paquet installé n'est pas celui du lockfile.
"use strict";
const fs = require("fs");
const path = require("path");

const lock = JSON.parse(fs.readFileSync(path.join(__dirname, "package-lock.json"), "utf8"));
const pairs = [
  ["opencode-ai", "OPENCODE_AI_VERSION", "OPENCODE_AI_SHA512"],
  ["ecc-universal", "ECC_VERSION", "ECC_SHA512"],
  ["ecc-agentshield", "AGENTSHIELD_VERSION", "AGENTSHIELD_SHA512"],
];
let bad = 0;
const fail = (msg) => { console.error(msg); bad += 1; };
for (const [name, versionArg, shaArg] of pairs) {
  const entry = lock.packages["node_modules/" + name];
  if (!entry) { fail(`${name} absent de package-lock.json`); continue; }
  const want = process.env[versionArg];
  const sha = process.env[shaArg];
  if (want && entry.version !== want) fail(`${name} : ${versionArg}=${want}, mais le lockfile fige ${entry.version}`);
  if (want && sha && entry.integrity !== sha) fail(`${name} : ${shaArg} ne correspond pas à l'empreinte du lockfile`);
  const pkgFile = path.join(__dirname, "node_modules", name, "package.json");
  const installed = fs.existsSync(pkgFile) ? JSON.parse(fs.readFileSync(pkgFile, "utf8")).version : "(absent)";
  if (installed !== entry.version) fail(`${name} : installé ${installed}, lockfile ${entry.version}`);
}
if (bad) {
  console.error("Lockfile npm incohérent : voir docker/npm-tools/ et les ARG *_VERSION / *_SHA512 du Dockerfile.");
  process.exit(1);
}
console.log("Outils npm conformes au lockfile.");
