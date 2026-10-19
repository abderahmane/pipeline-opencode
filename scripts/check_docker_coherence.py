#!/usr/bin/env python3
"""Cohérence statique des dépendances et des images épinglées (lot 46) —
python3 scripts/check_docker_coherence.py

Vérifie, sans docker et sans réseau, que tout ce qui doit correspondre
correspond exactement :

  1. images de base : la référence épinglée (tag@sha256) du Dockerfile est celle
     de docker/base-images.json ; les images du CI (python, node, docker,
     docker:dind, renovate) portent les mêmes digests ; le NODE_IMAGE du
     Makefile cite le même tag ;
  2. outils npm de l'image : versions dans docker/npm-tools/package.json ==
     versions figées du package-lock.json == ARG *_VERSION du Dockerfile, et
     ARG *_SHA512 == empreinte integrity du lockfile (comparaison EXACTE —
     aucune empreinte n'est inventée ici : elles sont lues et comparées) ;
  3. dépendances Python : chaque pin de requirements.txt / requirements-dev.txt /
     requirements-audit.txt (l'outil d'audit CI, CFG-06) existe avec la même
     version dans le .lock correspondant, et chaque entrée des .lock porte au
     moins un --hash (install --require-hashes) ;
  4. sources des COPY du Dockerfile et du Dockerfile.test : tous les fichiers
     copiés existent dans le dépôt (un COPY manquant ne casse qu'au build) ;
  5. câblage des contrôles : check-lock.js est bien invoqué dans l'étape npm ci
     du Dockerfile, le job CI npm-lock recalcule le lockfile (compare-lock.js),
     revérifie les ARG (sync-args.js --check) et audit les signatures ; les
     ARG gitleaks (version + 2 sha256 sur 64 hex) sont bien formés ;
  6. arguments des DEUX Dockerfiles (CFG-06) : tout ARG déclaré est en
     majuscules (un « arg mon_arg » était invisible pour les contrôles
     d'épinglage), aucun ARG valué n'est déclaré deux fois (lot 81, étendu au
     Dockerfile.test), et toute référence ${VAR}/$VAR est déclarée (ARG, ENV,
     variable shell locale) — une variable absente du build est
     silencieusement vide ; les instructions FROM/ARG/COPY sont reconnues
     quelle que soit leur casse (un « copy .env.production / » ne doit pas
     passer entre les mailles). Le Dockerfile.test garde son FROM «
     ${BASE_IMAGE} » (image du pipeline construite juste avant, déclarée en
     ARG) — le vérificateur refuse une image de base anonyme à sa place.

Ce script COMPLÈTE les contrôles existants : check-lock.js vérifie au build,
DANS l'image, que ce qui est installé correspond au lockfile (versions
réellement installées) ; le job npm-lock utilise le vrai npm (registry). Ici,
aucun des deux n'est disponible : on vérifie la cohérence des fichiers entre
eux, ce qui attrape une divergence avant même de lancer un build.

Codes de retour : 0 = tout est cohérent ; 1 = au moins une divergence ;
2 = option ou arbre illisible.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Verification:
    """Une famille de vérifications et ses problèmes détectés."""

    nom: str
    problemes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problemes


def _lire(racine: Path, relatif: str) -> str:
    chemin = racine / relatif
    if not chemin.is_file():
        raise FileNotFoundError(relatif)
    return chemin.read_text(encoding="utf-8")


# --- 1. images de base ------------------------------------------------------------------

# Les instructions Dockerfile sont INSENSIBLES à la casse : « from », « copy »
# ou « arg » minuscules doivent être vus exactement comme leurs majuscules
# (lot 83, CFG-06 — un « copy .env.production / » ne doit pas passer entre
# les mailles). Les NOMS d'ARG, eux, restent exigés en majuscules par
# verifier_args (l'épinglage ne voit qu'eux).
_IMG_REF_RE = re.compile(r"(?i)^FROM\s+(\S+@sha256:[0-9a-f]{64})", re.M)


def _normalise_reference(reference: str) -> str:
    """« node:24... » et « library/node:24... » désignent la MÊME image (l'espace
    de noms « library/ » de Docker Hub est implicite) : on compare sans lui.
    Le digest, lui, doit être identique au caractère près."""
    return reference[len("library/"):] if reference.startswith("library/") else reference


def verifier_images(racine: Path, verif: Verification) -> None:
    try:
        base = json.loads(_lire(racine, "docker/base-images.json"))
    except (OSError, json.JSONDecodeError) as exc:
        verif.problemes.append(f"docker/base-images.json illisible : {exc}")
        return
    refs = {nom: _normalise_reference(infos.get("reference", "")) for nom, infos in base.items()
            if isinstance(infos, dict)}
    for requis in ("node", "python", "docker", "dind", "renovate"):
        if not refs.get(requis):
            verif.problemes.append(f"référence « {requis} » absente de base-images.json")

    dockerfile = _lire(racine, "Dockerfile")
    from_ref = _IMG_REF_RE.search(dockerfile)
    if not from_ref:
        verif.problemes.append("Dockerfile : aucun FROM épinglé par digest")
    elif from_ref.group(1) != refs.get("node"):
        verif.problemes.append(
            f"Dockerfile FROM {from_ref.group(1)} ≠ base-images.json node {refs.get('node')}")

    ci = _lire(racine, ".gitlab-ci.yml")
    attendus_ci = {
        "python": r"image:\s*(python:[^\s\"']+)",
        "node": r"image:\s*(node:[^\s\"']+)",
        "docker": r"image:\s*(docker:[^\s\"']+)",
        "dind": r"-\s*([\w./-]*docker:[\w.-]*dind@sha256:[0-9a-f]{64})",
        "renovate": r"image:\s*(ghcr\.io/renovatebot/renovate:[^\s\"']+)",
    }
    for cle, motif in attendus_ci.items():
        reference = refs.get(cle, "")
        trouvee = re.search(motif, ci)
        if not trouvee:
            verif.problemes.append(f"CI : aucune image {cle} épinglée (motif « {motif} »)")
            continue
        if trouvee.group(1) != reference:
            verif.problemes.append(
                f"CI : image {cle} {trouvee.group(1)} ≠ base-images.json {reference}")

    makefile = _lire(racine, "Makefile")
    node_make = re.search(r"^NODE_IMAGE \?= (\S+)", makefile, re.M)
    tag_node = _normalise_reference(base.get("node", {}).get("tag", ""))
    if not node_make:
        verif.problemes.append("Makefile : NODE_IMAGE introuvable")
    elif node_make.group(1) != tag_node:
        verif.problemes.append(
            f"Makefile NODE_IMAGE {node_make.group(1)} ≠ tag node de base-images.json {tag_node}")

    # Lot 83 (CFG-06) : le Dockerfile.test est couvert. Son FROM doit rester la
    # forme variable « ${BASE_IMAGE} » — l'image du pipeline construite juste
    # avant, déclarée en ARG — sinon les tests ne testeraient pas la VRAIE image.
    # Une image de base anonyme (ou un digest direct) à sa place est refusée.
    from_test = re.search(r"(?i)^FROM\s+(\S+)", _lire(racine, "Dockerfile.test"), re.M)
    if not from_test or from_test.group(1) != "${BASE_IMAGE}":
        verif.problemes.append(
            "Dockerfile.test : FROM doit être « ${BASE_IMAGE} » (image du pipeline à tester)")
    args_test = re.findall(r"(?i)^ARG\s+([A-Za-z_][A-Za-z0-9_]*)", _lire(racine, "Dockerfile.test"), re.M)
    if "BASE_IMAGE" not in args_test:
        verif.problemes.append("Dockerfile.test : ARG BASE_IMAGE introuvable (déclare l'image à tester)")


# --- 2. outils npm ----------------------------------------------------------------------

# Les mêmes paires que check-lock.js (vérifiées plus bas dans le câblage).
_OUTILS = {
    "opencode-ai": ("OPENCODE_AI_VERSION", "OPENCODE_AI_SHA512"),
    "ecc-universal": ("ECC_VERSION", "ECC_SHA512"),
    "ecc-agentshield": ("AGENTSHIELD_VERSION", "AGENTSHIELD_SHA512"),
}
_ARG_RE = re.compile(r"(?i)^ARG\s+([A-Z0-9_]+)=(\S+)", re.M)


def verifier_outils_npm(racine: Path, verif: Verification) -> None:
    try:
        paquet = json.loads(_lire(racine, "docker/npm-tools/package.json"))
        lock = json.loads(_lire(racine, "docker/npm-tools/package-lock.json"))
    except (OSError, json.JSONDecodeError) as exc:
        verif.problemes.append(f"lockfile npm illisible : {exc}")
        return
    args = dict(_ARG_RE.findall(_lire(racine, "Dockerfile")))
    dependances = paquet.get("dependencies", {})
    for nom, (arg_version, arg_sha) in _OUTILS.items():
        entree = lock.get("packages", {}).get(f"node_modules/{nom}")
        if entree is None:
            verif.problemes.append(f"{nom} absent du package-lock.json")
            continue
        version_lock, integrite_lock = entree.get("version", ""), entree.get("integrity", "")
        version_pkg = dependances.get(nom, "")
        if version_pkg and version_pkg != version_lock:
            verif.problemes.append(f"{nom} : package.json {version_pkg} ≠ lockfile {version_lock}")
        if args.get(arg_version) and args[arg_version] != version_lock:
            verif.problemes.append(f"{nom} : Dockerfile {arg_version}={args[arg_version]} ≠ lockfile {version_lock}")
        if args.get(arg_sha) and args[arg_sha] != integrite_lock:
            verif.problemes.append(f"{nom} : Dockerfile {arg_sha} ≠ empreinte du lockfile")
        if not integrite_lock.startswith("sha512-"):
            verif.problemes.append(f"{nom} : empreinte du lockfile sans préfixe sha512-")

    # Les paires de check-lock.js doivent pointer sur des ARG qui existent.
    check_lock = _lire(racine, "docker/npm-tools/check-lock.js")
    for nom, (arg_version, arg_sha) in _OUTILS.items():
        if f'"{nom}"' not in check_lock or arg_version not in check_lock or arg_sha not in check_lock:
            verif.problemes.append(f"check-lock.js : paire incomplète pour {nom}")


# --- 3. dépendances Python --------------------------------------------------------------

_PIN_RE = re.compile(r"^([A-Za-z0-9_.\-]+)==([^ \\\n]+)", re.M)


def verifier_python(racine: Path, verif: Verification) -> None:
    # Lot 83 (CFG-06) : requirements-audit (l'outil pip-audit du job CI) est
    # sous le même contrôle pins ↔ lock ↔ --hash que les dépendances runtime.
    for base in ("requirements", "requirements-dev", "requirements-audit"):
        direct = _pins(_lire(racine, f"{base}.txt"))
        locke = _pins(_lire(racine, f"{base}.lock"))
        for nom, version in direct.items():
            if nom not in locke:
                verif.problemes.append(f"{base}.lock : {nom} ({version}) absent")
            elif locke[nom] != version:
                verif.problemes.append(f"{base}.lock : {nom}=={locke[nom]} ≠ {base}.txt {version}")
        # Chaque entrée du lock doit porter au moins un --hash (require-hashes).
        texte = _lire(racine, f"{base}.lock")
        entrees = re.findall(r"^([A-Za-z0-9_.\-]+)==[^\\\n]*(?:\\\n(?:[ \t]+[^\n]*|\n?)*)*", texte, re.M)
        for nom_entree in entrees:
            bloc = _bloc_entree(texte, nom_entree)
            if "--hash=sha256:" not in bloc:
                verif.problemes.append(f"{base}.lock : {nom_entree} sans --hash")


def _pins(texte: str) -> dict[str, str]:
    return dict(_PIN_RE.findall(texte))


def _bloc_entree(texte: str, nom: str) -> str:
    """Les lignes d'une entrée du lock (la ligne pin + ses continuations)."""
    motif = re.compile(r"^" + re.escape(nom) + r"==.*?(?=^[A-Za-z0-9_.\-]+==|\Z)", re.M | re.S)
    trouve = motif.search(texte)
    return trouve.group(0) if trouve else ""


# --- 4. sources des COPY ----------------------------------------------------------------

_COPY_RE = re.compile(r"(?i)^COPY(?:\s+--[^\s]+)*\s+(.+)$", re.M)


def verifier_copy(racine: Path, verif: Verification) -> None:
    for dockerfile in ("Dockerfile", "Dockerfile.test"):
        texte = _lire(racine, dockerfile)
        for ligne in _COPY_RE.findall(texte):
            morceaux = [m for m in ligne.split() if not m.startswith("--")]
            if len(morceaux) < 2 or "--from=" in ligne:
                continue   # dest seul (heredoc) ou copie depuis une image
            for source in morceaux[:-1]:
                if any(c in source for c in "*?["):
                    trouves = list(racine.glob(source))
                    if not trouves:
                        verif.problemes.append(f"{dockerfile} : COPY {source} ne matche aucun fichier")
                    continue
                if not (racine / source).exists():
                    verif.problemes.append(f"{dockerfile} : COPY {source} inexistant")


# --- 5. câblage des contrôles -----------------------------------------------------------

def verifier_cablage(racine: Path, verif: Verification) -> None:
    dockerfile = _lire(racine, "Dockerfile")
    if "node check-lock.js" not in dockerfile:
        verif.problemes.append("Dockerfile : check-lock.js n'est pas invoqué après npm ci")
    if "npm ci --omit=dev --ignore-scripts" not in dockerfile:
        verif.problemes.append("Dockerfile : npm ci sans --ignore-scripts (scripts d'installation non désactivés)")
    ci = _lire(racine, ".gitlab-ci.yml")
    for requis in ("compare-lock.js /tmp/package-lock.committed.json package-lock.json",
                   "sync-args.js --check package-lock.json ../../Dockerfile",
                   "npm audit signatures"):
        if requis not in ci:
            verif.problemes.append(f"CI npm-lock : « {requis} » absent")

    gitleaks = {k: v for k, v in _ARG_RE.findall(_lire(racine, "Dockerfile"))}
    version_gitleaks = gitleaks.get("GITLEAKS_VERSION", "")
    if not version_gitleaks:
        verif.problemes.append("Dockerfile : GITLEAKS_VERSION absent (scan de secrets du diff)")
    else:
        for arg in ("GITLEAKS_SHA256_AMD64", "GITLEAKS_SHA256_ARM64"):
            valeur = gitleaks.get(arg, "")
            if not re.fullmatch(r"[0-9a-f]{64}", valeur):
                verif.problemes.append(f"Dockerfile : {arg} mal formé (64 hex attendus)")
    # Lot 83 (CFG-06) : la détection des doublons ARG valués déménage dans
    # verifier_args — elle couvre désormais les DEUX Dockerfiles.


# --- 6. arguments des Dockerfiles (CFG-06) ----------------------------------------------

_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?[-+=?][^}]*)?\}|\$([A-Za-z_][A-Za-z0-9_]*)")
_ARG_INSTR_RE = re.compile(r"(?i)^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)")
_ARG_VALUE_INSTR_RE = re.compile(r"(?i)^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)\s*=")
_ENV_INSTR_RE = re.compile(r"(?i)^\s*ENV\s+(.*)$")
_SHELL_AFFECT_RE = re.compile(r"(?:^|;|&&|\|\||\)\s*)\s*([A-Za-z_][A-Za-z0-9_]*)=", re.M)
_FOR_RE = re.compile(r"(?i)\bfor\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\b")


def _lignes_effectives(texte: str) -> list[str]:
    """Lignes utiles du Dockerfile : commentaires retirés, continuations « \\ »
    jointes (une instruction ENV/Run multi-lignes n'est qu'UNE instruction)."""
    jointes: list[str] = []
    tampon: str | None = None
    for brute in texte.splitlines():
        s = brute.strip()
        if s.startswith("#"):
            continue   # une ligne de commentaire, même au sein d'une continuation, ne compte pas
        if tampon is None:
            tampon = brute
        else:
            tampon += " " + s
        if tampon.rstrip().endswith("\\"):
            tampon = tampon.rstrip()[:-1]
            continue
        jointes.append(tampon)
        tampon = None
    if tampon is not None:
        jointes.append(tampon)
    return jointes


def verifier_args(racine: Path, verif: Verification) -> None:
    """Lot 83 (CFG-06) : rien ne doit rester silencieux dans les arguments des
    Dockerfiles. Trois angles morts fermés sur les DEUX fichiers :
      1. un ARG déclaré en casse non canonique (« arg mon_arg ») était invisible
         pour tous les contrôles d'épinglage (versions/sha comparés aux ARG) ;
      2. un ARG valué déclaré deux fois rend la vérification ambiguë (lot 81,
         étendu ici au Dockerfile.test) ;
      3. une référence ${VAR}/$VAR jamais déclarée (ARG, ENV, variable shell
         locale ou variable de boucle for) est remplacée par une chaîne vide au
         build — l'erreur ne se voit qu'en aval, jamais à la lecture."""
    for dockerfile in ("Dockerfile", "Dockerfile.test"):
        lignes = _lignes_effectives(_lire(racine, dockerfile))
        arg_declares: set[str] = set()
        arg_valued: dict[str, int] = {}
        env_noms: set[str] = set()
        connus_shell: set[str] = set()
        for ligne in lignes:
            m = _ARG_INSTR_RE.match(ligne)
            if m:
                nom = m.group(1)
                arg_declares.add(nom)
                if nom != nom.upper():
                    verif.problemes.append(
                        f"{dockerfile} : ARG « {nom} » en casse non canonique (majuscules attendues) "
                        "— les contrôles d'épinglage ne le voient pas")
            m_valued = _ARG_VALUE_INSTR_RE.match(ligne)
            if m_valued:
                nom_v = m_valued.group(1)
                arg_valued[nom_v] = arg_valued.get(nom_v, 0) + 1
            m_env = _ENV_INSTR_RE.match(ligne)
            if m_env:
                premier = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*=", m_env.group(1))
                if premier:
                    env_noms.add(premier.group(1))
            for var in _SHELL_AFFECT_RE.findall(ligne):
                connus_shell.add(var)
            for var in _FOR_RE.findall(ligne):
                connus_shell.add(var)
        for nom, n in sorted(arg_valued.items()):
            if n > 1:
                verif.problemes.append(
                    f"{dockerfile} : ARG {nom} déclaré {n} fois avec une valeur (une seule attendue)")
        connus = arg_declares | env_noms | connus_shell
        for m in _REF_RE.finditer("\n".join(lignes)):
            var = m.group(1) or m.group(2)
            if var not in connus:
                verif.problemes.append(
                    f"{dockerfile} : « ${var} » utilisée mais jamais déclarée (ARG/ENV) "
                    "— silencieusement vide au build")


# --- orchestration ----------------------------------------------------------------------

def verifier(racine: Path) -> list[Verification]:
    familles = [Verification(nom) for nom in (
        "images de base épinglées (Dockerfile, CI, Makefile, Dockerfile.test)",
        "outils npm (package.json, lockfile, ARG du Dockerfile, check-lock.js)",
        "dépendances Python (requirements*.txt ↔ .lock, --hash)",
        "sources des COPY (Dockerfile, Dockerfile.test)",
        "câblage des contrôles (check-lock, npm-lock CI, gitleaks)",
        "arguments des Dockerfiles (casse, doublons, références)",
    )]
    # Lot 83 (B905) : strict=True — les deux listes sont construites ensemble
    # (6 familles, 6 fonctions) ; tout désaccord futur doit lever, pas tronquer.
    for verif, fonction in zip(familles, (verifier_images, verifier_outils_npm,
                                          verifier_python, verifier_copy, verifier_cablage,
                                          verifier_args),
                               strict=True):
        try:
            fonction(racine, verif)
        except (OSError, FileNotFoundError) as exc:
            verif.problemes.append(f"arbre illisible : {exc}")
    return familles


def main(argv: list[str] | None = None) -> int:
    parseur = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parseur.add_argument("--racine", default=".", help="racine du dépôt (défaut : répertoire courant)")
    parseur.add_argument("--json", action="store_true", help="rapport machine")
    options = parseur.parse_args(argv)
    racine = Path(options.racine).resolve()
    if not (racine / "Dockerfile").is_file():
        print(f"racine invalide (Dockerfile introuvable) : {racine}", file=sys.stderr)
        return 2

    familles = verifier(racine)
    if options.json:
        print(json.dumps({
            "ok": all(v.ok for v in familles),
            "verifications": [{"nom": v.nom, "ok": v.ok, "problemes": v.problemes} for v in familles],
        }, ensure_ascii=False, indent=2))
    else:
        for v in familles:
            etat = "OK" if v.ok else "ÉCHEC"
            print(f"[{etat}] {v.nom}")
            for probleme in v.problemes:
                print(f"  - {probleme}")
    if not all(v.ok for v in familles):
        print("Cohérence des dépendances : DIVERGENCES — corriger avant tout build "
              "(voir la section « Lot 46 » du README).", file=sys.stderr)
        return 1
    if not options.json:
        print("Cohérence des dépendances et des images : OK (vérification statique, sans docker).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
