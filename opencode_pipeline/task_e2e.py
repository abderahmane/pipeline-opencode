"""E2E de tâche Angular : exécution Playwright locale/agent, pas un verdict LLM."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .config import Config
from .git_ops import CmdResult, redact_text
from .hardening import untrusted_env
from .run_logs import allocate_log, current_run
from .task_e2e_evidence import TaskE2EResult, collect_screenshots
from .tests_runner import run


def enabled_for(config: Config, repo_type: str | None) -> bool:
    return config.task_e2e_enabled and repo_type == "angular"


def validate_settings(config: Config) -> None:
    if config.task_e2e_timeout_sec <= 0:
        raise ValueError("TASK_E2E_TIMEOUT_SEC doit être > 0")
    url = config.task_e2e_base_url
    if not url:
        return
    parts = urlsplit(url)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment or re.search(r"[\s\\]", url)):
        raise ValueError("TASK_E2E_BASE_URL : URL HTTP(S) sans identifiants, query ni fragment attendue")
    try:
        # Lot 83 (B018) : sonde explicite — l'accès à .port relève un port
        # invalide (urlsplit lève ValueError, ex. « : » suivi de lettres) ;
        # l'affectation à _ documente l'intention sans expression jetable.
        _ = parts.port
    except ValueError as exc:
        raise ValueError("TASK_E2E_BASE_URL : port invalide") from exc


def task_spec(row: int) -> str:
    if isinstance(row, bool) or not isinstance(row, int) or row <= 0:
        raise ValueError("E2E : numéro d'issue positif requis")
    return f"e2e/tasks/issue-{row}.spec.ts"


# Lot 76 : borne de taille d'un spec scellé (512 Kio), vérifiée AVANT lecture
# (voir seal_specs) au lieu d'après un read_bytes() intégral.
_TAILLE_SPEC_MAX = 512 * 1024


# --- Lot 37 : « n'a pas pu s'exécuter » distinct de « un test échoue » -----------------------
# Code 2 = indisponible (setup impossible, navigateur lancé impossible, preuve invérifiable) ;
# tout autre code non nul = le run Playwright a bien eu lieu et DES TESTS ONT ÉCHOUÉ. Le
# pipeline s'appuie sur e2e_status() pour des notes et messages Telegram distincts.
E2E_UNAVAILABLE_EXIT_CODE = 2


def e2e_status(result: CmdResult) -> str:
    """'passed' | 'failed' (le run a eu lieu, un test échoue) | 'unavailable' (n'a pas pu s'exécuter)."""
    if result.ok:
        return "passed"
    return "unavailable" if result.exit_code == E2E_UNAVAILABLE_EXIT_CODE else "failed"


def e2e_cause(result: CmdResult, limit: int = 400) -> str:
    """Cause lisible (déjà redigée en amont) pour Telegram et les notes, préfixe E2E retiré."""
    text = (result.stderr or result.stdout or "").strip()
    if text.startswith("E2E : "):
        text = text[len("E2E : "):]
    return text[:limit]


# La lecture du rapport JSON d'un run en échec est bornée (même ordre de grandeur que
# task_e2e_evidence.MAX_REPORT) : un rapport gigantesque n'est pas une preuve à extraire.
_MAX_FAILURE_REPORT_BYTES = 4 * 1024 * 1024


def _first_failure_title(report: dict) -> str | None:
    """Titre du premier spec non réussi du rapport (borné), None si introuvable."""
    pending = list(report.get("suites") or [])
    visits = 0
    while pending:
        visits += 1
        if visits > 1000:
            return None
        suite = pending.pop()
        if not isinstance(suite, dict):
            continue
        pending.extend(suite.get("suites") or [])
        for spec in suite.get("specs") or []:
            if not isinstance(spec, dict):
                continue
            for test in spec.get("tests") or []:
                if isinstance(test, dict) and test.get("status") not in ("expected", "passed", "skipped"):
                    return str(spec.get("title") or "")[:200] or None
    return None


def _run_failure(result: CmdResult, selected: list[str]) -> tuple[str, str]:
    """('failed', cause) si le rapport montre des tests en échec/ignorés, sinon
    ('unavailable', cause) — run interrompu, navigateur absent, rapport illisible."""
    tail = (result.stderr or result.stdout or "").strip()
    try:
        report = json.loads(result.stdout[:_MAX_FAILURE_REPORT_BYTES]) if result.stdout else None
    except ValueError:
        report = None
    if isinstance(report, dict):
        stats = report.get("stats")
        if isinstance(stats, dict):
            unexpected = stats.get("unexpected")
            if isinstance(unexpected, int) and unexpected > 0:
                title = _first_failure_title(report)
                cause = f"{unexpected} test(s) Playwright en échec sur {len(selected)} spec(s) sélectionnée(s)"
                if title:
                    cause += f" — premier échec : « {title} »"
                return "failed", cause
            skipped = stats.get("skipped")
            if isinstance(skipped, int) and skipped > 0:
                return "failed", f"{skipped} test(s) Playwright ignoré(s)"
    return "unavailable", (tail[-300:] or f"code de sortie {result.exit_code}")


def augment_task_prompt(prompt: str, config: Config, repo_type: str | None, row: int) -> str:
    if not enabled_for(config, repo_type):
        return prompt
    spec = task_spec(row)
    capture_hint = (
        " Configurer use.screenshot='only-on-failure' en conservant les autres options ; "
        "ne pas capturer de données ou comptes de production."
        if config.task_e2e_screenshots_enabled else ""
    )
    return (
        prompt + "\n\n--- E2E DE CETTE TÂCHE (obligatoire) ---\n"
        f"Créer ou adapter {spec} avec @playwright/test et des assertions explicites "
        "sur les critères d'acceptation de cette tâche. Suivre les conventions du repo. "
        "Utiliser page.goto avec des chemins relatifs à la baseURL. La config Playwright "
        "doit lire TASK_E2E_BASE_URL si cette variable est non vide ; sinon employer le "
        "webServer local déjà configuré dans le repo. Ne pas inventer d'identifiants, "
        "de données de production ou de critères absents. Si les critères sont insuffisants "
        "pour un parcours navigateur, signaler le blocage, sans fabriquer un test vide. "
        "Aucun test.skip/fixme/only ni expected failure. Ne pas installer de MCP, changer "
        "le réseau, affaiblir les assertions ou ajouter de secret. Le pipeline exécutera "
        "le CLI Playwright local après les tests habituels ; le récit de l'IA ne vaut pas succès." + capture_hint
    )


def _safe_file(repo_dir: Path, relative: str) -> Path:
    root = repo_dir.resolve()
    path = root / relative
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"E2E : fichier absent ou lien symbolique refusé : {relative}")
    return path


def seal_specs(repo_dir: Path, rows: Sequence[int]) -> dict[str, str]:
    if not rows:
        raise ValueError("E2E : aucune tâche à tester")
    sealed: dict[str, str] = {}
    for row in rows:
        relative = task_spec(row)
        path = _safe_file(repo_dir, relative)
        # Lot 76 : la taille est vérifiée AVANT toute lecture, par fstat sur le
        # descripteur ouvert (pas un read_bytes() intégral suivi d'un contrôle) :
        # l'ancien code chargeait TOUT le fichier en mémoire avant de refuser un
        # fichier trop volumineux — un spec de plusieurs Gio aurait saturé le
        # conteneur. fstat sur le fd (et non path.stat()) ne peut pas être
        # échangé contre un autre fichier entre-temps ; la borne est revérifiée
        # après lecture (course théorique, fichier modifié pendant la lecture).
        with path.open("rb") as f:
            if os.fstat(f.fileno()).st_size > _TAILLE_SPEC_MAX:
                raise ValueError(f"E2E : fichier vide ou trop volumineux : {relative}")
            content = f.read(_TAILLE_SPEC_MAX + 1)
        if not content or len(content) > _TAILLE_SPEC_MAX:
            raise ValueError(f"E2E : fichier vide ou trop volumineux : {relative}")
        sealed[relative] = hashlib.sha256(content).hexdigest()
    return sealed


def _verify_seal(repo_dir: Path, sealed: dict[str, str]) -> None:
    if not sealed:
        raise ValueError("E2E : aucune tâche à tester")
    for relative, digest in sealed.items():
        path = _safe_file(repo_dir, relative)
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"E2E : test de tâche modifié depuis le début des tests : {relative}")


def runner_path(repo_dir: Path) -> Path:
    return _safe_file(repo_dir, "node_modules/@playwright/test/cli.js")


def _report_file(repo_dir: Path, root_dir: str, filename: str) -> str:
    root = Path(root_dir)
    if not root.is_absolute():
        root = repo_dir / root
    path = Path(filename)
    if not path.is_absolute():
        path = root / path
    try:
        return path.resolve().relative_to(repo_dir.resolve()).as_posix()
    except ValueError as exc:
        raise ValueError("E2E : fichier du rapport hors du repo") from exc


def validate_report(output: str, repo_dir: Path, selected: Sequence[str]) -> int:
    report = json.loads(output)
    if not isinstance(report, dict) or report.get("errors"):
        raise ValueError("E2E : rapport absent/invalide ou erreur globale Playwright")
    config = report.get("config")
    if not isinstance(config, dict) or not isinstance(config.get("rootDir"), str):
        raise ValueError("E2E : rootDir du rapport manquant")
    expected = set(selected)
    seen: set[str] = set()
    count = 0

    def visit(suites: Any) -> None:
        nonlocal count
        if not isinstance(suites, list):
            raise ValueError("E2E : suites invalides")
        for suite in suites:
            if not isinstance(suite, dict):
                raise ValueError("E2E : suite invalide")
            specs = suite.get("specs", [])
            if not isinstance(specs, list):
                raise ValueError("E2E : specs invalides")
            for spec in specs:
                if not isinstance(spec, dict) or not isinstance(spec.get("file"), str):
                    raise ValueError("E2E : fichier de test absent du rapport")
                relative = _report_file(repo_dir, config["rootDir"], spec["file"])
                if relative not in expected:
                    raise ValueError("E2E : rapport contenant un fichier non sélectionné")
                tests = spec.get("tests")
                if not isinstance(tests, list) or not tests:
                    raise ValueError("E2E : test sans résultat")
                for test in tests:
                    if not isinstance(test, dict):
                        raise ValueError("E2E : test invalide")
                    results = test.get("results")
                    if (test.get("expectedStatus") != "passed" or test.get("status") != "expected"
                            or not isinstance(results, list) or not results
                            or any(not isinstance(r, dict) or r.get("status") != "passed" for r in results)):
                        raise ValueError("E2E : échec, test ignoré, expected failure ou résultat instable")
                    count += 1
                    seen.add(relative)
            visit(suite.get("suites", []))

    visit(report.get("suites"))
    if count == 0 or seen != expected:
        raise ValueError("E2E : aucune preuve de test réussi pour chacune des tâches")
    stats = report.get("stats")
    if (not isinstance(stats, dict) or stats.get("unexpected") != 0 or stats.get("skipped") != 0
            or stats.get("flaky") != 0 or stats.get("expected") != count):
        raise ValueError("E2E : statistiques incohérentes, échec ou test ignoré")
    return count


def run_task_e2e(config: Config, repo_dir: Path, sealed: dict[str, str]) -> CmdResult:
    """Une exécution bornée ; aucun téléchargement automatique, aucune correction IA."""
    try:
        validate_settings(config)
        _verify_seal(repo_dir, sealed)
        cli = runner_path(repo_dir)
        repo_label = re.sub(r"[^a-zA-Z0-9_-]", "_", repo_dir.name)
        config.log_dir.mkdir(parents=True, exist_ok=True)
        state = current_run()
        stem = f"task-e2e-{state.run_id + '-' if state else ''}{repo_label}-{time.time_ns()}"
        artifacts = (config.log_dir / stem).absolute()
        # Uniquement cette exécution, pas d'artefacts anciens.
        artifacts.mkdir(mode=0o700, exist_ok=False)
        # Les arguments de Playwright sont des regex de chemin, pas des commandes shell.
        filters = ["(^|/)" + re.escape(path) + "$" for path in sealed]
        cmd = ["node", str(cli), "test", *filters, "--reporter=json", "--workers=1",
               "--retries=0", "--forbid-only", "--trace=retain-on-failure", "--output", str(artifacts)]
        env = untrusted_env()
        env.pop("AGENT_RUNNER_TOKEN", None)
        for name in ("PLAYWRIGHT_JSON_OUTPUT_FILE", "PLAYWRIGHT_JSON_OUTPUT_NAME", "PLAYWRIGHT_JSON_OUTPUT_DIR",
                     "TASK_E2E_BASE_URL"):
            env[name] = ""
        env["CI"] = "true"
        env["TASK_E2E_BASE_URL"] = config.task_e2e_base_url
        log = allocate_log(config.log_dir, stem, repo=repo_dir.name, phase="task-e2e")
        result = run(cmd, cwd=repo_dir, timeout=config.task_e2e_timeout_sec, env=env, may_fail=True)
        log.write_text(redact_text((result.stdout or "") + "\n" + (result.stderr or "")), encoding="utf-8")
        log.chmod(0o600)
        _verify_seal(repo_dir, sealed)
        screenshots = (
            collect_screenshots(result.stdout, repo_dir, list(sealed), artifacts)
            if config.task_e2e_screenshots_enabled and not result.ok else {}
        )
        if not result.ok:
            # Lot 37 : le rapport JSON fait la différence — des tests en échec (le run a eu
            # lieu) ou un run qui n'a pas pu s'exécuter (navigateur, rapport illisible...).
            kind, cause = _run_failure(result, list(sealed))
            if kind == "failed":
                failure = CmdResult(1, "", f"E2E : test(s) en échec — {cause}. Log : {log.name}")
            else:
                failure = CmdResult(E2E_UNAVAILABLE_EXIT_CODE, "",
                                    f"E2E : non exécuté — {cause}. Log : {log.name}")
            return TaskE2EResult(failure, screenshots)
        try:
            count = validate_report(result.stdout, repo_dir, list(sealed))
        except ValueError as exc:
            cause = redact_text(str(exc))
            if "échec" in cause or "ignoré" in cause or "instable" in cause:
                # Le rapport a bien été produit : tests non validés, pas un outil indisponible.
                return TaskE2EResult(CmdResult(1, "", f"E2E : {cause}. Log : {log.name}"), {})
            raise   # rapport illisible/incohérent : « contrôle impossible » (except externe)
        return CmdResult(0, f"E2E : {count} test(s) réussi(s), {len(sealed)} tâche(s). Log : {log.name}", "")
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        return CmdResult(2, "", f"E2E : contrôle impossible — {redact_text(str(exc))}")


# --- Lot 37 : sonde Chromium (précontrôle optionnel) ----------------------------------------
_CHROMIUM_PROBE_JS = (
    "const {chromium}=require('@playwright/test');"
    "(async()=>{const b=await chromium.launch({headless:true,args:['--no-sandbox','--disable-dev-shm-usage']});"
    "const v=b.version();await b.close();console.log('CHROMIUM_OK '+v);})()"
    ".catch(e=>{console.error('CHROMIUM_KO '+(e&&e.message?String(e.message).split('\\n')[0]:e));process.exit(1);});"
)


def chromium_probe_command() -> list[str]:
    """Lot 37 : lancement RÉEL de Chromium (headless) via le Playwright local du repo.

    Exécutée par le précontrôle quand CHROMIUM_PROBE_ENABLED=true : la simple présence du
    binaire (check « Outil local chromium ») ne détecte ni un sandbox cassé, ni un /dev/shm
    saturé, ni des dépendances système manquantes — un lancement, si."""
    return ["node", "-e", _CHROMIUM_PROBE_JS]
