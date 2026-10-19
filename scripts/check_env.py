#!/usr/bin/env python3
"""Vérification du fichier .env (lot 34) — python3 scripts/check_env.py

Répond aux questions à se poser avant un premier run ou après une mise à jour :
  1. le fichier .env existe-t-il, et ses droits empêchent-ils la lecture par
     le groupe / les autres (il contient des tokens) ?
  2. contient-il tous les paramètres OBLIGATOIRES (présents et non vides) ?
  3. quels paramètres RECOMMANDÉS manquent (profil de sécurité, lot 29) ?
     et signale au passage : valeurs vides interdites (MODEL_DEV, MODEL_FIX),
     variables obsolètes (renommées dans le projet), variables inconnues
     (faute de frappe possible — sauf celles que lisent les fichiers
     docker-compose*.yml du projet, comme REPOS_DIR), doublons et lignes
     non analysables.

Options :
  --show            affiche les paramètres obligatoires avec un EXEMPLE de
                    valeur et leur rôle, puis s'arrête (sans rien vérifier)
  --all             avec --show : ajoute les recommandées puis les optionnelles
                    documentées ; en mode vérification : liste aussi les
                    variables documentées absentes du .env (défauts appliqués)
  --env CHEMIN      fichier à vérifier (défaut : .env à la racine du projet)
  --example CHEMIN  modèle de référence (défaut : .env.example à la racine)
  --json            rapport machine (structure, jamais les valeurs lues)
  --strict          un avertissement suffit à faire échouer (utile en CI)

Sécurité : le script ne modifie rien, n'appelle aucun service et n'affiche
JAMAIS les valeurs lues — seulement leur présence, et des exemples factices
issus de son catalogue. La vérification complète (tokens réels, accès GitLab/
Telegram, outils, repos) reste le rôle de `python3 main.py --check-config`.

Codes de retour : 0 = OK (avertissements tolérés) ; 1 = échec (fichier absent
ou illisible, paramètre obligatoire absent/vide, ou --strict avec avertissement) ;
2 = option invalide (comme les autres scripts du projet).
"""
from __future__ import annotations

import argparse
import json
import math
import re
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

# Analyse d'une ligne KEY=VALUE : mêmes conventions que docker compose --env-file
# et python-dotenv (commentaires #, préfixe export facultatif, guillemets simple
# ou double retirés, la DERNIÈRE occurrence d'une clé gagne).
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Valeur quotée, éventuellement suivie d'un commentaire : "a # b" # note
_QUOTED_VALUE_RE = re.compile(r"^([\"'])(.*)\1\s*(?:#.*)?$")
# Variable substituée par docker compose : ${VAR}, ${VAR:-defaut}, ${VAR-defaut},
# ${VAR:?erreur}, ${VAR?erreur} et la forme nue $VAR.
_COMPOSE_VAR_RE = re.compile(
    r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?[+-?][^}]*)?\}|\$([A-Za-z_][A-Za-z0-9_]*)"
)


@dataclass(frozen=True)
class VarSpec:
    """Une variable connue du script : niveau d'exigence, rôle, exemple sûr."""

    name: str
    level: str  # "obligatoire" | "recommandee"
    description: str
    example: str  # exemple FACTICE pour --show (jamais une valeur réelle)
    secret: bool = False
    # True : l'absence est acceptable (défaut du projet appliqué) mais une
    # valeur PRÉSENTE ET VIDE est une erreur (précontrôle refusé au démarrage).
    only_if_present: bool = False


# Catalogue des variables à exigence explicite. Les autres variables du projet
# ont un défaut raisonnable (voir .env.example et README « Configuration ») :
# le script s'appuie sur .env.example pour les considérer « documentées ».
_CATALOG: tuple[VarSpec, ...] = (
    VarSpec(
        name="GITLAB_TOKEN",
        level="obligatoire",
        secret=True,
        description="Token GitLab scope « api » (lecture/écriture issues, notes, MR) — "
                    "GitLab > Settings > Access Tokens. Sans lui, aucun accès à l'API.",
        example="glpat-xxxxxxxxxxxxxxxxxxxx",
    ),
    VarSpec(
        name="TELEGRAM_BOT_TOKEN",
        level="obligatoire",
        secret=True,
        description="Token du bot Telegram (@BotFather) — notifications des runs "
                    "(démarrage, MR, échecs, récapitulatifs).",
        example="123456789:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    ),
    VarSpec(
        name="MODEL_DEV",
        level="obligatoire",
        only_if_present=True,
        description="Modèle IA qui exécute les tâches. Absent : défaut du projet appliqué ; "
                    "présent mais vide : le précontrôle refuse de démarrer.",
        example="glm-flash/glm-5.3-flash",
    ),
    VarSpec(
        name="MODEL_FIX",
        level="obligatoire",
        only_if_present=True,
        description="Modèle IA de la boucle d'auto-correction des tests. Absent : défaut "
                    "appliqué (identique à MODEL_DEV) ; présent mais vide : refus de démarrer. "
                    "En cas d'enlisement, poser un modèle différent de MODEL_DEV aide.",
        example="glm-flash/glm-5.3-flash",
    ),
    VarSpec(
        name="ALLOWED_AUTHORS",
        level="recommandee",
        description="Comptes GitLab (séparés par des virgules, ou id:<n>) dont les issues "
                    "status::todo peuvent déclencher l'IA. Vide : n'importe quel auteur peut "
                    "faire exécuter du code.",
        example="alice,bob ou id:1234,alice",
    ),
    VarSpec(
        name="ECC_AGENTSHIELD_ENABLED",
        level="recommandee",
        description="Scan déterministe AgentShield de la config d'agent de chaque repo "
                    "(permissions, secrets, hooks) AVANT de lancer l'IA.",
        example="true",
    ),
    VarSpec(
        name="EGRESS_PROXY_REQUIRED",
        level="recommandee",
        description="Refuse de démarrer sans proxy de sortie filtré (docker-compose.egress.yml) "
                    "— sans lui, l'IA et ses tests accèdent à Internet librement.",
        example="true",
    ),
)

# Variables retirées du projet : leur présence dans un .env ancien est sans effet
# et trompeuse. Miroir de _REMOVED_ECC_SETTINGS (opencode_pipeline/config_check.py) —
# un test vérifie que les deux listes restent identiques.
_OBSOLETE: dict[str, str] = {
    "ECC_SECURITY_SCAN_ENABLED": "remplacé par ECC_SECURITY_REVIEW_ENABLED",
    "ECC_SECURITY_SCAN_BLOCKING": "remplacé par ECC_SECURITY_REVIEW_BLOCKING",
    "ECC_MEMORY_SAVE_ENABLED": "sans effet : la mémoire d'ECC passe par ses hooks",
}


# Lot 76 : validation de FORMAT des valeurs numériques — une valeur non numérique,
# négative ou non finie (nan/inf) fait REFUSER le démarrage par Config() ; le
# script la signalait « OK » (seule la présence était vérifiée). La raison cite
# le format attendu, JAMAIS la valeur lue.
def _decimal_valide(texte: str) -> str | None:
    """None si acceptable, sinon la raison (sans jamais citer la valeur)."""
    try:
        valeur = float(texte)
    except ValueError:
        return "nombre décimal attendu — le pipeline refuserait de démarrer"
    if not math.isfinite(valeur) or valeur < 0:
        return "nombre décimal fini >= 0 attendu — le pipeline refuserait de démarrer"
    return None


_NUMERIC_SPECS: dict[str, Callable[[str], str | None]] = {
    "OPENCODE_RETRY_WAIT_SEC": _decimal_valide,
}


def project_root() -> Path:
    """Racine du projet : le script vit dans scripts/, deux niveaux au-dessus."""
    return Path(__file__).resolve().parent.parent


def parse_env_file(path: Path) -> tuple[dict[str, str], list[str], list[str]]:
    """Lit un fichier KEY=VALUE sans jamais interpréter les valeurs.

    Retourne (valeurs — la dernière occurrence gagne, problèmes d'analyse,
    clés définies plusieurs fois). Les valeurs ne sont pas retournées à
    l'affichage : elles ne servent qu'à distingir présent / absent / vide.
    """
    values: dict[str, str] = {}
    problems: list[str] = []
    seen_twice: set[str] = set()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {}, [f"lecture impossible : {exc}"], []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            problems.append(f"ligne {lineno} : sans « = » — ignorée")
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not _KEY_RE.fullmatch(key):
            problems.append(f"ligne {lineno} : nom de variable invalide {key!r} — ignorée")
            continue
        value = value.strip()
        quoted = _QUOTED_VALUE_RE.match(value)
        if quoted is not None:
            # Valeur quotée : le # éventuel APRÈS la fermeture est un commentaire,
            # celui DANS les guillemets fait partie de la valeur.
            value = quoted.group(2)
        else:
            # Non quotée : un « # » en début de valeur ou précédé d'un espace
            # commence un commentaire (convention docker compose --env-file).
            value = re.split(r"(?:^|\s)#", value, maxsplit=1)[0].strip()
        if key in values:
            seen_twice.add(key)
        values[key] = value
    return values, problems, sorted(seen_twice)


def read_documented_keys(path: Path) -> set[str]:
    """Ensemble des variables documentées par le modèle (.env.example), y
    compris celles dont la ligne d'exemple est commentée (# GITLAB_NAMESPACE=...).

    Convention du modèle : CLE=valeur avec le « = » collé au nom — les lignes
    de prose du type « # true = contournement... » ne sont pas des variables.
    """
    keys: set[str] = set()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return keys
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#"):
            line = line[1:].lstrip()
        # Entrée documentée : [export ]CLE= collé, active ou commentée.
        found = re.match(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=", line)
        if found is not None:
            keys.add(found.group(1))
    return keys


def read_compose_variables(root: Path) -> set[str]:
    """Variables que les fichiers docker-compose*.yml du projet substituent.

    Ces variables (REPOS_DIR, STATE_HOST_DIR, OPENCODE_AUTH_DIR...) sont
    lues par docker compose au moment du `docker compose up`, PAS par le
    code Python : elles ne figurent donc pas toutes dans .env.example.
    Les poser dans le .env est néanmoins le mécanisme prévu (le compose
    charge lui-même le .env de la racine) — elles ne doivent JAMAIS être
    signalées comme « inconnues (faute de frappe ?) ».

    Tolérant aux pannes : dossier ou fichier illisible -> ensemble vide,
    jamais d'exception. Aucune valeur n'est lue, seulement les noms.
    """
    names: set[str] = set()
    try:
        paths = sorted(root.glob("docker-compose*.yml"))
    except OSError:
        return names
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in _COMPOSE_VAR_RE.finditer(text):
            name = match.group(1) or match.group(2)
            if name:
                names.add(name)
    return names


@dataclass
class VarStatus:
    """État d'une variable du catalogue dans le .env vérifié."""

    name: str
    level: str
    ok: bool
    state: str  # "present" | "absent" | "vide"


@dataclass
class EnvReport:
    """Résultat complet de la vérification — sérialisable en JSON sans valeurs."""

    env_path: Path
    exists: bool = False
    readable: bool = False
    mode: str = ""  # droits en octal, ex. "600"
    mode_warning: bool = False  # lisible par le groupe ou les autres
    missing_required: list[VarStatus] = field(default_factory=list)
    empty_forbidden: list[VarStatus] = field(default_factory=list)
    required_ok: list[VarStatus] = field(default_factory=list)
    recommended_missing: list[VarStatus] = field(default_factory=list)
    obsolete: list[str] = field(default_factory=list)  # "NOM (note)"
    unknown: list[str] = field(default_factory=list)
    invalid_values: list[str] = field(default_factory=list)  # lot 76 : "NOM (raison)"
    documented_absent: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    parse_problems: list[str] = field(default_factory=list)


def build_report(
    env_path: Path,
    example_path: Path,
    compose_dir: Path | None = None,
) -> EnvReport:
    """Construit le rapport complet — aucune valeur n'est conservée.

    compose_dir : dossier contenant les docker-compose*.yml (défaut : celui
    du modèle .env.example, c'est-à-dire la racine du projet).
    """
    report = EnvReport(env_path=env_path)
    if not env_path.exists():
        return report
    report.exists = True
    try:
        info = env_path.stat()
        report.mode = oct(stat.S_IMODE(info.st_mode))[2:]
        report.mode_warning = bool(stat.S_IMODE(info.st_mode) & 0o077)
    except OSError:
        return report
    values, problems, duplicates = parse_env_file(env_path)
    report.parse_problems = problems
    report.duplicates = duplicates
    report.readable = True

    for spec in _CATALOG:
        present = spec.name in values
        non_empty = present and bool(values[spec.name].strip())
        if spec.level == "obligatoire":
            if spec.only_if_present:
                if present and not non_empty:
                    report.empty_forbidden.append(
                        VarStatus(spec.name, spec.level, False, "vide"))
                else:
                    report.required_ok.append(
                        VarStatus(spec.name, spec.level, True,
                                  "present" if present else "absent"))
            elif not non_empty:
                report.missing_required.append(
                    VarStatus(spec.name, spec.level, False,
                              "vide" if present else "absent"))
            else:
                report.required_ok.append(
                    VarStatus(spec.name, spec.level, True, "present"))
        elif spec.level == "recommandee" and not non_empty:
            report.recommended_missing.append(
                VarStatus(spec.name, spec.level, False,
                          "vide" if present else "absent"))

    documented = read_documented_keys(example_path)
    known = documented | {s.name for s in _CATALOG} | read_compose_variables(
        example_path.parent if compose_dir is None else compose_dir
    )
    for name in sorted(values):
        if name in _OBSOLETE:
            report.obsolete.append(f"{name} ({_OBSOLETE[name]})")
        elif name in _NUMERIC_SPECS and values[name].strip():
            # Lot 76 : le format des valeurs numériques connues est vérifié
            # (raison sans valeur) — avant, OPENCODE_RETRY_WAIT_SEC=nan ou
            # -1 répondait « OK » alors que le pipeline refuse de démarrer.
            # AVANT la branche « inconnue » : la validité du format s'applique
            # même si le modèle .env.example ne documente pas la variable.
            raison = _NUMERIC_SPECS[name](values[name])
            if raison:
                report.invalid_values.append(f"{name} : {raison}")
        elif name not in known:
            report.unknown.append(name)
    if example_path.exists():
        report.documented_absent = sorted(
            documented - set(values) - {s.name for s in _CATALOG})
    return report


def blocking_issues(report: EnvReport) -> list[str]:
    """Problèmes bloquants (code de retour 1) — messages prêts à afficher."""
    issues: list[str] = []
    if not report.exists:
        issues.append(f"fichier absent : {report.env_path}")
        return issues
    if not report.readable:
        issues.append(f"fichier illisible : {report.env_path}")
        return issues
    for status in report.missing_required:
        issues.append(f"{status.name} : {status.state} (obligatoire)")
    for status in report.empty_forbidden:
        issues.append(f"{status.name} : présent mais vide — le précontrôle refuserait de démarrer")
    issues.extend(report.invalid_values)  # lot 76 : format numérique invalide = bloquant
    return issues


def recommended_warnings(report: EnvReport) -> list[str]:
    """Avertissements du profil de sécurité (lot 29) — affichés dans leur
    section dédiée avec rôle et exemple, pas dans le résumé générique."""
    return [f"{status.name} : {status.state} (recommandé, profil de sécurité)"
            for status in report.recommended_missing]


def other_warnings(report: EnvReport) -> list[str]:
    """Avertissements hors profil de sécurité (droits, obsolètes, inconnues...)."""
    warnings: list[str] = []
    if report.mode_warning:
        warnings.append(f"droits permissifs : {report.mode} — le fichier contient des "
                        f"secrets, attendu : 600 (chmod 600 {report.env_path.name})")
    warnings.extend(f"variable obsolète : {item}" for item in report.obsolete)
    warnings.extend(f"variable inconnue (faute de frappe ?) : {name}" for name in report.unknown)
    warnings.extend(f"doublon : {name} défini plusieurs fois (la dernière valeur gagne)"
                    for name in report.duplicates)
    warnings.extend(f"ligne non analysable : {problem}" for problem in report.parse_problems)
    return warnings


def warning_issues(report: EnvReport) -> list[str]:
    """Tous les avertissements (non bloquants, sauf --strict)."""
    return recommended_warnings(report) + other_warnings(report)


def _status_line(status: VarStatus, spec_by_name: dict[str, VarSpec]) -> list[str]:
    """Lignes détaillées d'un problème de variable : rôle + exemple factice."""
    lines = [f"  ❌ {status.name} : {status.state}"]
    spec = spec_by_name.get(status.name)
    if spec is not None:
        lines.append(f"       {spec.description}")
        lines.append(f"       Exemple : {spec.name}={spec.example}")
    return lines


def format_human(report: EnvReport, example_path: Path, show_all: bool = False) -> str:
    """Rapport lisible — n'affiche jamais la valeur d'aucune variable."""
    spec_by_name = {s.name: s for s in _CATALOG}
    out: list[str] = [f"Vérification du fichier .env — {report.env_path}", ""]
    if not report.exists:
        out.append(f"  ❌ Fichier absent : {report.env_path}")
        out.append("")
        out.append("  Crée-le depuis le modèle puis remplis les vraies valeurs :")
        out.append(f"      cp {example_path.name} {report.env_path.name}")
        out.append(f"  Chaque paramètre y est commenté, avec un exemple : cat {example_path.name}")
        return "\n".join(out)
    if not report.readable:
        out.append(f"  ❌ Fichier illisible : {report.env_path}")
        return "\n".join(out)

    out.append(f"  ✅ Fichier présent (droits {report.mode})")
    for status in report.required_ok:
        if status.state == "absent":
            out.append(f"  ✅ {status.name} : absent — défaut du projet appliqué")
        else:
            out.append(f"  ✅ {status.name} : défini")
    for status in report.missing_required + report.empty_forbidden:
        out.extend(_status_line(status, spec_by_name))
    if report.invalid_values:
        out.append("")
        out.append("  ❌ Valeurs numériques invalides (lot 76) :")
        for item in report.invalid_values:
            out.append(f"     - {item}")

    if report.recommended_missing:
        out.append("")
        out.append("  ⚠️ Profil de sécurité (lot 29) — recommandations non suivies :")
        for status in report.recommended_missing:
            spec = spec_by_name[status.name]
            out.append(f"     - {status.name} : {status.state} — {spec.description}")
            out.append(f"       Exemple : {status.name}={spec.example}")

    if show_all and report.documented_absent:
        out.append("")
        out.append(f"  ℹ️ {len(report.documented_absent)} variables documentées absentes du .env "
                   f"(défauts du projet appliqués) :")
        out.append("     " + ", ".join(report.documented_absent))
    elif report.documented_absent:
        out.append("")
        out.append(f"  ℹ️ {len(report.documented_absent)} variables documentées absentes du .env "
                   f"(défauts du projet appliqués) — --all pour la liste")

    others = other_warnings(report)
    total = len(warning_issues(report))
    if others:
        note = (f", dont {total - len(others)} recommandation(s) de sécurité listée(s) "
                f"ci-dessus") if total != len(others) else ""
        out.append("")
        out.append(f"  ⚠️ {total} avertissement(s){note} :")
        for warning in others:
            out.append(f"     - {warning}")

    out.append("")
    blocking = blocking_issues(report)
    if blocking:
        out.append(f"  ❌ Échec : {len(blocking)} problème(s) bloquant(s)")
        out.append("  → Corrige le .env puis relance : python3 scripts/check_env.py")
    else:
        count = len(warning_issues(report))
        out.append("  ✅ Paramètres obligatoires OK"
                   + (f" — {count} avertissement(s)" if count else " — aucun avertissement"))
    out.append("")
    out.append("  Vérification complète (tokens réels, accès GitLab/Telegram, outils, repos) :")
    out.append("  → python3 main.py --check-config")
    return "\n".join(out)


def format_show(show_all: bool, example_path: Path) -> str:
    """Affiche les paramètres avec leur RÔLE et un EXEMPLE factice de valeur."""
    spec_by_name = {s.name: s for s in _CATALOG}
    out = ["Paramètres du .env — rôle et exemple de valeur (aucune valeur réelle n'est lue)", ""]
    for level, titre in (("obligatoire", "Obligatoires — le pipeline ne démarre pas sans eux"),
                         ("recommandee", "Recommandées — profil de sécurité (lot 29)")):
        specs = [s for s in _CATALOG if s.level == level]
        if level == "recommandee" and not show_all:
            continue
        if not specs:
            continue
        out.append(f"{titre} :")
        for spec in specs:
            badge = " (secret)" if spec.secret else ""
            out.append(f"  {spec.name}{badge}")
            out.append(f"      {spec.description}")
            out.append(f"      Exemple : {spec.name}={spec.example}")
        out.append("")
    if show_all:
        documented = sorted(read_documented_keys(example_path) - set(spec_by_name))
        out.append("Optionnelles documentées (défauts raisonnables) :")
        if documented:
            out.append("  " + ", ".join(documented))
        else:
            out.append(f"  (modèle introuvable : {example_path})")
        out.append(f"  → Rôle, défauts et commentaires de chaque variable : {example_path.name}")
        out.append("")
    out.append("Pour créer le fichier : cp .env.example .env — puis vérifier : "
               "python3 scripts/check_env.py")
    return "\n".join(out)


def format_json(report: EnvReport) -> str:
    """Rapport machine — structure uniquement, jamais les valeurs lues."""
    payload = {
        "env": str(report.env_path),
        "exists": report.exists,
        "readable": report.readable,
        "mode": report.mode,
        "mode_warning": report.mode_warning,
        "required": [
            {"name": s.name, "state": s.state, "ok": s.ok}
            for s in report.required_ok
        ],
        "required_problems": [
            {"name": s.name, "state": s.state, "ok": s.ok}
            for s in report.missing_required + report.empty_forbidden
        ],
        "recommended_missing": [
            {"name": s.name, "state": s.state, "ok": s.ok}
            for s in report.recommended_missing
        ],
        "obsolete": list(report.obsolete),
        "unknown": list(report.unknown),
        "invalid_values": list(report.invalid_values),
        "documented_absent": list(report.documented_absent),
        "duplicates": list(report.duplicates),
        "parse_problems": list(report.parse_problems),
        "blocking": blocking_issues(report),
        "warnings": warning_issues(report),
        "ok": not blocking_issues(report),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    root = project_root()
    parser = argparse.ArgumentParser(
        prog="check_env.py",
        description="Vérifie le fichier .env : existence, paramètres obligatoires, "
                    "profil de sécurité, variables inconnues ou obsolètes (lot 34).",
    )
    parser.add_argument("--show", action="store_true",
                        help="affiche les paramètres obligatoires avec un exemple de valeur "
                             "et s'arrête (ne vérifie rien)")
    parser.add_argument("--all", action="store_true",
                        help="avec --show : ajoute recommandées et optionnelles ; "
                             "sinon : liste les variables documentées absentes du .env")
    parser.add_argument("--env", type=Path, default=root / ".env", metavar="CHEMIN",
                        help="fichier à vérifier (défaut : .env à la racine du projet)")
    parser.add_argument("--example", type=Path, default=root / ".env.example", metavar="CHEMIN",
                        help="modèle de référence (défaut : .env.example)")
    parser.add_argument("--json", action="store_true",
                        help="rapport JSON machine (jamais les valeurs lues)")
    parser.add_argument("--strict", action="store_true",
                        help="un avertissement suffit à faire échouer (code 1)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.show:
        print(format_show(args.all, args.example))
        return 0
    report = build_report(args.env, args.example)
    if args.json:
        print(format_json(report))
    else:
        print(format_human(report, args.example, show_all=args.all))
    if blocking_issues(report):
        return 1
    if args.strict and warning_issues(report):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
