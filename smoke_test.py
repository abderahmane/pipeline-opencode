#!/usr/bin/env python3
"""
Test de fumée — aucun appel réseau, aucune dépendance à GITLAB_TOKEN/DATA_DIR
réels. À lancer en premier dans le conteneur pour vérifier que l'image est
correctement construite (imports, opencode/git/npm disponibles) avant de
passer au test en DRY_RUN puis au run réel.

Usage : docker run --rm <image> python3 smoke_test.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


def check(label: str, condition: bool) -> bool:
    print(f"{'✅' if condition else '❌'} {label}")
    return condition


# Lot 94 : l'échauffement de opencode doit survivre au masquage tmpfs. Le conteneur
# durci (make smoke, job CI smoke — variable HARDEN du Makefile) monte /home/node en
# tmpfs VIDE : la couche d'image y est masquée et l'initialisation écrite au build par
# l'étape du lot 91 (RUN opencode debug config, USER node) disparaît au runtime —
# opencode repart froid et son premier `opencode debug config` échoue (constat réel :
# « a échoué (code 1) », le smoke test étant sans réseau par conception). Le
# Dockerfile archive donc le HOME chauffé dans /opt/opencode-warm (hors de
# /home/node : non masqué) ; le smoke test le restaure quand le dossier de données
# manque. Aucun contournement : on restitue un état déjà produit au build, les
# sondes strict restent l'autorité (lot 81) — un opencode défaillant est toujours
# détecté.
WARM_HOME_ENV = "OPENCODE_WARM_HOME"
DEFAULT_WARM_HOME = "/opt/opencode-warm"


def warm_home() -> Path:
    """Dossier de l'archive d'échauffement (surcharge : OPENCODE_WARM_HOME)."""
    return Path(os.environ.get(WARM_HOME_ENV) or DEFAULT_WARM_HOME)


def restore_warm_home() -> str | None:
    """Restaure l'échauffement de opencode quand le HOME est vide (tmpfs).

    Ne fait rien si le dossier de données existe déjà (build, HOME persisté par
    volumes — run durci de production) ou si l'archive est absente (hors image).
    Retourne la source restaurée, None sinon."""
    home = Path(os.environ.get("HOME") or Path.home())
    data_dir = home / ".local" / "share" / "opencode"
    warm = warm_home()
    if data_dir.exists() or not warm.is_dir():
        return None
    shutil.copytree(warm, home, dirs_exist_ok=True, symlinks=True)
    return str(warm)


def report_warm_home(restored: str | None) -> None:
    if restored:
        print(f"ℹ️  échauffement de opencode restauré depuis {restored} "
              "(le conteneur durci monte /home/node en tmpfs, vide au démarrage)",
              flush=True)


def run_warmup(raw_timeout: str) -> int:
    """Échauffement sans verdict de permissions, avec diagnostic borné."""
    if (not raw_timeout.isascii() or not raw_timeout.isdecimal()
            or len(raw_timeout) > 3 or not 1 <= int(raw_timeout) <= 600):
        print("❌ OPENCODE_WARMUP_SECONDS : entier attendu entre 1 et 600", flush=True)
        return 1

    from opencode_pipeline.procgroup import run_in_process_group

    timeout = int(raw_timeout)
    started = time.monotonic()
    print(f"ℹ️  OpenCode warmup: START timeout={timeout}s", flush=True)
    # Ne jamais afficher le JSON de debug config, ni sa sortie d'erreur brute.
    try:
        result = run_in_process_group(
            ["opencode", "debug", "config"], timeout=timeout,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        status = "TIMEOUT"
    except OSError:
        status = "LAUNCH_ERROR"
    else:
        status = "OK" if result.returncode == 0 else f"EXIT code={result.returncode}"

    elapsed = time.monotonic() - started
    print(f"ℹ️  OpenCode warmup: {status} elapsed={elapsed:.1f}s "
          "(sonde stricte de permissions toujours requise)", flush=True)
    # Ce préchauffage reste consultatif. Seule la sonde stricte décide.
    return 0


def run_permission_probe(strict: bool = True) -> bool:
    """Lot 12 : permissions de l'agent vérifiées avec le vrai opencode (`opencode debug config`).

    Lot 81 : « non vérifiable » n'est plus un silence — c'est un échec (échec fermé).
    Un opencode défaillant ou truqué (répond à --version, échoue sur `debug config`)
    ne doit pas laisser le test de fumée conclure « tout passe » alors que les
    permissions n'ont PAS été vérifiées. Le mode warn (choix explicite de
    l'opérateur) garde son rôle : signaler sans bloquer."""
    from opencode_pipeline.agent_permissions import verify_with_opencode

    # Lot 94 : réchauffer opencode avant les sondes (cf. restore_warm_home) —
    # sans ça, make smoke (tmpfs /home/node, jetable) part froid à CHAQUE run.
    report_warm_home(restore_warm_home())

    ok = True
    for label, result, detail in verify_with_opencode():
        if result is None:
            check(f"{label} : non vérifiable — {detail}", False)
            ok = False
        elif result:
            check(label, True)
        else:
            check(f"{label} : {detail}", False)
            ok = False
    if not ok and not strict:
        print("⚠️  mode warn : échec des permissions signalé sans bloquer")
        return True
    return ok


def _outils_importent_plugin(tools_dir: str) -> bool:
    """Vrai si un outil TypeScript de la config ECC importe @opencode-ai/plugin."""
    try:
        names = os.listdir(tools_dir)
    except OSError:
        return False
    for name in names:
        if not name.endswith((".ts", ".js", ".mjs")):
            continue
        try:
            with open(os.path.join(tools_dir, name), encoding="utf-8", errors="replace") as f:
                if "@opencode-ai/plugin" in f.read():
                    return True
        except OSError:
            continue
    return False


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == "--warmup":
        return run_warmup(args[1] if len(args) == 2 else "")
    if "--permissions" in args:
        i = args.index("--mode") if "--mode" in args else -1
        mode = args[i + 1] if 0 <= i < len(args) - 1 else "strict"
        return 0 if run_permission_probe(strict=mode != "warn") else 1
    # Restaurer dès l'entrée du smoke complet : même `opencode --version`
    # peut créer .local/share/opencode et empêcher ensuite la restauration.
    # Ne jamais écraser un HOME préexistant ; conserver la sonde strict.
    restored = restore_warm_home()
    report_warm_home(restored)
    if restored is None:
        reason = "HOME déjà initialisé" if warm_home().is_dir() else "archive absente"
        print(f"ℹ️  Échauffement OpenCode non restauré : {reason}", flush=True)
    ok = True

    # --- Outils externes attendus dans l'image ---
    # mvn/java : tests des projets Spring ; sans eux le pipeline échouerait en plein run.
    for tool in ("git", "opencode", "npm", "mvn", "java"):
        ok &= check(f"'{tool}' est installé", shutil.which(tool) is not None)
    # Navigateur des tests Angular/Karma (variable posée par le Dockerfile ; absente hors image).
    chrome_bin = os.environ.get("CHROME_BIN")
    if chrome_bin:
        ok &= check(f"CHROME_BIN ({chrome_bin}) existe", os.path.exists(chrome_bin))

    # AgentShield (lot 9) : exigé seulement dans une image qui l'installe (AGENTSHIELD_VERSION).
    if os.environ.get("AGENTSHIELD_VERSION"):
        ok &= check("'agentshield' est installé", shutil.which("agentshield") is not None)
    # GateGuard : informatif — le plugin OpenCode d'ECC ne l'embarque pas (voir --check-config).
    ecc_dir = os.environ.get("OPENCODE_CONFIG_DIR")
    if ecc_dir and os.path.isdir(ecc_dir):
        found = False
        for root, _dirs, names in os.walk(ecc_dir):
            for name in names:
                if "plugin" in root and name.endswith((".js", ".mjs", ".ts")):
                    try:
                        with open(os.path.join(root, name), encoding="utf-8", errors="replace") as f:
                            found = found or "gateguard" in f.read().lower()
                    except OSError:
                        pass
        print(f"ℹ️  GateGuard {'présent' if found else 'absent'} dans les plugins opencode de {ecc_dir} (informatif)")

    # Lot 95 : opencode maintient à chaque démarrage un .gitignore dans chaque répertoire
    # de config, dont $OPENCODE_CONFIG_DIR (config.ts ensureGitignore — « si absent »,
    # erreurs autres que PermissionDenied fatales). En conteneur durci (--read-only,
    # make smoke, job CI, compose agent), cette écriture est impossible : si le fichier
    # manque, opencode meurt au premier `opencode debug config` (« Unknown:
    # FileSystem.writeFile …/.gitignore », constat réel). L'image le crée (Dockerfile,
    # lot 95) ; un volume hôte monté sur /opt/ecc/opencode le masque : il doit le fournir
    # aussi. Échec fermé ici plutôt qu'un crash cryptique au premier run réel.
    if ecc_dir and os.path.isdir(ecc_dir) and any(
        os.path.isfile(os.path.join(ecc_dir, name)) for name in ("opencode.json", "opencode.jsonc")
    ):
        ok &= check("config ECC : .gitignore attendu par opencode présent (conteneur durci)",
                    os.path.isfile(os.path.join(ecc_dir, ".gitignore")))

    # Dépendances des outils ECC : les tools/*.ts importent @opencode-ai/plugin. Sans
    # node_modules (non installé, ou dossier hôte monté sans lui), opencode meurt AVANT
    # tout appel de modèle — « Cannot find module '@opencode-ai/plugin/tool' », puis
    # « Unexpected server error » (constat réel, runner GitHub). L'image l'installe au
    # build (Dockerfile) ; le smoke l'échoue fermé, import réel à l'appui. Ne joue que
    # pour une config qui porte de vrais outils important le plugin.
    tools_dir = os.path.join(ecc_dir, "tools") if ecc_dir else ""
    if ecc_dir and tools_dir and os.path.isdir(tools_dir) and _outils_importent_plugin(tools_dir):
        ok &= check("config ECC : @opencode-ai/plugin installé (node_modules)",
                    os.path.isfile(os.path.join(ecc_dir, "node_modules", "@opencode-ai", "plugin", "package.json")))
        node = shutil.which("node")
        if node:
            proc = subprocess.run(
                [node, "--input-type=module", "-e", "await import('@opencode-ai/plugin/tool')"],
                cwd=tools_dir, capture_output=True, text=True, timeout=60,
            )
            ok &= check("config ECC : '@opencode-ai/plugin/tool' se résout depuis tools/ (import réel)",
                        proc.returncode == 0)

    # Sans identité, `git commit` échoue en plein run (« Please tell me who you are »).
    ident = subprocess.run(["git", "var", "GIT_COMMITTER_IDENT"], capture_output=True, text=True)
    ok &= check("git connaît l'identité des commits (GIT_COMMITTER_*)", ident.returncode == 0)

    # --- Imports du pipeline ---
    try:
        from opencode_pipeline.config import Config
        from opencode_pipeline.gitlab_client import issue_to_task
        from opencode_pipeline.opencode_runner import slugify
        from opencode_pipeline.pipeline import _safe, select_batch
        from opencode_pipeline.retry import retry
        ok &= check("tous les modules du pipeline s'importent", True)
    except Exception as exc:  # noqa: BLE001
        ok &= check(f"import des modules du pipeline ({exc})", False)
        print("\n💥 Échec critique — le reste des tests ne peut pas s'exécuter.")
        return 1

    # --- Logique pure (pas de réseau) ---
    ok &= check(
        "slugify() retire les accents/ponctuation",
        slugify("Écran liste + ajout de tâches !") == "ecran_liste_ajout_de_taches",
    )

    issue: dict[str, Any] = {
        "iid": 12,
        "labels": ["status::todo", "repo::todo-frontend"],
        "description": "## Description\nÉcran liste\n## Prompt\nFais le truc",
        "title": "Titre",
        "milestone": {"title": "Sprint 1"},
    }
    task = issue_to_task(issue)
    ok &= check("issue_to_task() extrait correctement Repo/Description/Prompt/Groupe",
                task is not None and task["Repo"] == "todo-frontend" and task["Groupe"] == "Sprint 1")

    tasks: list[dict[str, Any]] = [
        {"row_number": 1, "Groupe": "A", "Description": "x", "Prompt": "x", "Repo": "r"},
        {"row_number": 2, "Groupe": "A", "Description": "x", "Prompt": "x", "Repo": "r"},
        {"row_number": 3, "Groupe": "B", "Description": "x", "Prompt": "x", "Repo": "r"},
    ]
    batch = select_batch(tasks, 5)
    ok &= check("select_batch() groupe correctement par Groupe", [t["row_number"] for t in batch] == [1, 2])

    # --- Retry / _safe (sans réseau) ---
    calls = {"n": 0}

    @retry(max_tries=3, wait_seconds=0.01)
    def flaky() -> str:
        calls["n"] += 1
        if calls["n"] < 2:
            raise ConnectionError("simulate")
        return "ok"

    ok &= check("retry() réessaie bien après un échec", flaky() == "ok" and calls["n"] == 2)
    ok &= check("_safe() absorbe une exception sans la relancer", _safe("test", lambda: 1 / 0) is None)

    # --- Config (valeurs par défaut, sans token requis) ---
    cfg = Config()
    ok &= check("Config() se charge avec des valeurs par défaut cohérentes",
                cfg.repo_names() == ["todo-backend", "todo-frontend"] and cfg.repo_type("todo-frontend") == "angular")

    # --- opencode répond (sans appel réseau/LLM, juste --version ou --help) ---
    try:
        proc = subprocess.run(["opencode", "--version"], capture_output=True, text=True, timeout=15)
        ok &= check("'opencode --version' répond", proc.returncode == 0)
    except Exception as exc:  # noqa: BLE001
        ok &= check(f"'opencode --version' répond ({exc})", False)

    from opencode_pipeline.agent_permissions import AGENT_RULES_FILE
    ok &= check("règles du pipeline pour l'IA présentes (agent_rules.md)", AGENT_RULES_FILE.is_file())
    # permissions de l'agent avec le vrai opencode (lot 12) — la sonde réchauffe
    # opencode d'abord si le conteneur durci a masqué l'échauffement du build (lot 94)
    ok &= run_permission_probe(strict=True)

    print()
    if ok:
        print("🎉 Tous les tests de fumée passent. Tu peux passer au test en DRY_RUN.")
    else:
        print("💥 Au moins un test a échoué — corrige avant de lancer le pipeline, même en dry-run.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
