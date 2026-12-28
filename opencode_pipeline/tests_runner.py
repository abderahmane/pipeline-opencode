"""Détermine et exécute la commande de test adaptée au type de repo."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path

from opencode_pipeline.operational_limits import setting

from . import agent_runner, devmode
from .egress import gradle_proxy_args, maven_proxy_args
from .git_ops import CmdResult, redact_text
from .git_ops import run as _local_run
from .hardening import untrusted_env
from .output_redaction import redact_known

logger = logging.getLogger(__name__)

# Types pour lesquels une commande de test est définie (« docs » : aucun test, succès voulu).
KNOWN_REPO_TYPES: tuple[str, ...] = ("node", "angular", "spring", "gradle", "flutter", "python", "php", "dotnet", "go", "rust", "ruby", "docs")


def run(cmd: list[str], cwd: Path, timeout: float | None = None, may_fail: bool = False,
        env: Mapping[str, str] | None = None) -> CmdResult:
    """Lot 16 : npm/mvn (code du repo) dans le service agent si AGENT_RUNNER_URL est posé.

    Chaque commande est journalisée AVANT (lancement) et APRÈS (code de sortie et durée) : un blocage se lit
    comme « lancement » sans « terminé » dans les logs, et la fin de la sortie est affichée au timeout."""
    def clean(text: str) -> str:
        return redact_text(redact_known(text, env or {}))

    label = " ".join(cmd[:4])
    started = time.monotonic()
    logger.info("[tests] lancement : %s (repo=%s, timeout=%ss)", " ".join(cmd), cwd.name, timeout)

    def done(result: CmdResult) -> CmdResult:
        logger.info("[tests] terminé : %s -> code %s en %.1f s", label, result.exit_code, time.monotonic() - started)
        if not result.ok and devmode.enabled():
            tail = (result.stdout or result.stderr or "").strip()[-1500:]
            devmode.log_step("fin de sortie de « %s » :\n%s", label, tail, log=logger)
        return result

    if not agent_runner.agent_url():
        result = _local_run(cmd, cwd=cwd, timeout=timeout, may_fail=may_fail, env=env)
        return done(CmdResult(result.exit_code, clean(result.stdout or ""), clean(result.stderr or "")))
    try:
        proc = agent_runner.run_remote(cmd, cwd=cwd, timeout=timeout, env=env, capture_output=True, text=True)
        return done(CmdResult(proc.returncode, clean(proc.stdout or ""), clean(proc.stderr or "")))
    except subprocess.TimeoutExpired as exc:
        output = clean(str(exc.output or ""))
        logger.warning("[tests] délai dépassé après %.1f s : %s ; fin de la sortie : %s",
                       time.monotonic() - started, label, output[-1500:].strip() or "(aucune sortie)")
        return done(CmdResult(124, output, clean(str(exc.stderr or "")) + "\n[timeout dépassé]"))
    except FileNotFoundError as exc:
        return CmdResult(127, "", clean(str(exc)))
    except (OSError, ValueError) as exc:
        logger.error("[tests] service agent en échec : %s", exc)
        return CmdResult(1, "", clean(f"service agent : {exc}"))


# Lot 46 : `.npmrc` du repo (registre, proxy, tag de version...) fait partie des
# entrées réelles d'une installation npm — son changement doit invalider la
# dernière installation réussie, comme un changement de manifeste ou de lockfile
# (le marqueur d'empreinte ne sert à rien s'il ignore un fichier pertinent).
_DEPS_MANIFESTS = (".npmrc", "package.json", "package-lock.json", "npm-shrinkwrap.json")
_DEPS_MARKER = "opencode-pipeline-npm-deps"
_MAX_MANIFEST_BYTES = setting('tests_runner.max_manifest_bytes', 50 * 1024 * 1024)


def _npm_install_command(repo_dir: Path) -> list[str]:
    """npm ci (reproductible, échoue si le lockfile ne correspond pas) dès qu'un lockfile existe."""
    if (repo_dir / "package-lock.json").is_file() or (repo_dir / "npm-shrinkwrap.json").is_file():
        return ["npm", "ci"]
    return ["npm", "install"]


def _deps_fingerprint(repo_dir: Path) -> str | None:
    """Empreinte des manifestes npm, du .npmrc du repo et de la commande ;
    None : impossible, réinstaller."""
    digest = hashlib.sha256(" ".join(_npm_install_command(repo_dir)).encode())
    for name in _DEPS_MANIFESTS:
        path = repo_dir / name
        digest.update(b"\0" + name.encode() + b"\0")
        if not path.is_file():
            digest.update(b"<absent>")
            continue
        try:
            if path.stat().st_size > _MAX_MANIFEST_BYTES:
                return None
            digest.update(path.read_bytes())
        except OSError:
            return None
    return digest.hexdigest()


def _deps_marker(repo_dir: Path) -> Path | None:
    """Marqueur de la dernière installation réussie, dans .git (jamais commité)."""
    git_dir = repo_dir / ".git"
    return git_dir / _DEPS_MARKER if git_dir.is_dir() and not git_dir.is_symlink() else None


def _npm_install_if_needed(repo_dir: Path) -> CmdResult | None:
    """Installe les dépendances si besoin. Retourne le résultat en ÉCHEC, ou None si tout va bien.

    Réinstalle si node_modules manque ou si package.json / lockfile ont changé depuis la
    dernière installation réussie (empreinte de contenu, plus de comparaison de mtime)."""
    marker = _deps_marker(repo_dir)
    fingerprint = _deps_fingerprint(repo_dir)
    try:
        installed = marker.read_text(encoding="utf-8").strip() if marker and marker.is_file() else None
    except OSError:
        installed = None
    if (repo_dir / "node_modules").is_dir() and fingerprint is not None and installed == fingerprint:
        logger.debug("[tests] dépendances npm déjà à jour sur %s", repo_dir.name)
        return None
    command = _npm_install_command(repo_dir)
    logger.info("[tests] %s nécessaire sur %s", " ".join(command), repo_dir.name)
    # Les scripts d'installation des dépendances sont du code non fiable : pas de secrets.
    result = run(command, cwd=repo_dir, timeout=600, env=untrusted_env())
    if not result.ok:
        logger.error("[tests] %s a échoué sur %s : %s", " ".join(command), repo_dir.name, result.stderr[:300])
        return result
    if marker is not None and fingerprint is not None:
        try:
            marker.write_text(fingerprint + "\n", encoding="utf-8")
        except OSError as exc:
            logger.warning("[tests] marqueur de dépendances non écrit sur %s : %s", repo_dir.name, exc)
    return None


def _install_failure(result: CmdResult) -> CmdResult:
    return CmdResult(
        result.exit_code or 1, result.stdout,
        "installation des dépendances npm en échec — tests NON lancés :\n" + result.stderr[-3000:],
    )


# --- Python (pytest) ------------------------------------------------------------------------------------------------
# Les dépendances sont installées dans `.venv/site` (pip --target) : `.venv` fait partie des dossiers jamais commités
# (git_ops._UNWANTED_DIRS_ANYWHERE), et le service agent n'a besoin que de la commande `python3` (pas de venv ni de
# PYTHONPATH à faire traverser l'allowlist d'environnement).
_PY_SITE = ".venv/site"
_PY_REQUIREMENTS = ("requirements.txt", "requirements-dev.txt")
_PY_MANIFESTS = (*_PY_REQUIREMENTS, "pyproject.toml", "setup.py", "setup.cfg")
_PY_DEPS_MARKER = "opencode-pipeline-py-deps"
# pytest.main() depuis `python3 -c` : pas de dépendance au script `pytest`, le dossier du repo est déjà dans sys.path
# (importation du code testé) et le cache pytest n'est pas écrit dans le repo.
_PYTEST_LAUNCHER = (
    "import os, sys; sys.path.append(os.path.abspath('" + _PY_SITE + "')); import pytest; "
    "sys.exit(pytest.main(['-q', '-p', 'no:cacheprovider']))"
)


def _python_install_command(repo_dir: Path) -> list[str]:
    """pip install de requirements*.txt (sinon du projet pyproject/setup), plus pytest, dans `.venv/site`."""
    args = [arg for name in _PY_REQUIREMENTS if (repo_dir / name).is_file() for arg in ("-r", name)]
    if not args and any((repo_dir / name).is_file() for name in ("pyproject.toml", "setup.py")):
        args = ["."]
    return ["python3", "-m", "pip", "install", "--disable-pip-version-check", "--no-input", "--quiet", "--upgrade",
            "--target", _PY_SITE, *args, "pytest"]


def _python_fingerprint(repo_dir: Path) -> str | None:
    digest = hashlib.sha256(" ".join(_python_install_command(repo_dir)).encode())
    for name in _PY_MANIFESTS:
        path = repo_dir / name
        digest.update(b"\0" + name.encode() + b"\0")
        if not path.is_file():
            digest.update(b"<absent>")
            continue
        try:
            if path.stat().st_size > _MAX_MANIFEST_BYTES:
                return None
            digest.update(path.read_bytes())
        except OSError:
            return None
    return digest.hexdigest()


def _python_install_if_needed(repo_dir: Path) -> CmdResult | None:
    """Installe les dépendances Python si besoin. Retourne le résultat en ÉCHEC, ou None si tout va bien."""
    git_dir = repo_dir / ".git"
    marker = git_dir / _PY_DEPS_MARKER if git_dir.is_dir() and not git_dir.is_symlink() else None
    fingerprint = _python_fingerprint(repo_dir)
    try:
        installed = marker.read_text(encoding="utf-8").strip() if marker and marker.is_file() else None
    except OSError:
        installed = None
    if (repo_dir / _PY_SITE).is_dir() and fingerprint is not None and installed == fingerprint:
        logger.debug("[tests] dépendances pip déjà à jour sur %s", repo_dir.name)
        return None
    command = _python_install_command(repo_dir)
    logger.info("[tests] %s nécessaire sur %s", " ".join(command), repo_dir.name)
    # setup.py / les wheels sources exécutent du code non fiable : pas de secrets.
    result = run(command, cwd=repo_dir, timeout=600, env=untrusted_env())
    if not result.ok:
        logger.error("[tests] pip a échoué sur %s : %s", repo_dir.name, result.stderr[:300])
        return result
    if marker is not None and fingerprint is not None:
        try:
            marker.write_text(fingerprint + "\n", encoding="utf-8")
        except OSError as exc:
            logger.warning("[tests] marqueur de dépendances pip non écrit sur %s : %s", repo_dir.name, exc)
    return None


def _run_python_tests(repo_dir: Path, timeout: int) -> CmdResult:
    failure = _python_install_if_needed(repo_dir)
    if failure is not None:
        return CmdResult(failure.exit_code or 1, failure.stdout,
                         "installation des dépendances pip en échec — tests NON lancés :\n" + failure.stderr[-3000:])
    return run(["python3", "-c", _PYTEST_LAUNCHER], cwd=repo_dir, timeout=timeout, env=untrusted_env())


_BROWSER_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.,-]*")   # commence par une lettre : jamais une option


def angular_test_browser() -> str:
    """Navigateur Karma passé à `ng test` (ANGULAR_TEST_BROWSER, défaut ChromeHeadless).

    ChromeHeadless seul échoue dans le conteneur durci (« No usable sandbox ») : un repo qui définit un
    launcher personnalisé avec --no-sandbox (ex. ChromeHeadlessCI dans karma.conf.js) le nomme ici, sans que
    l'IA ait à toucher la configuration de test. Valeur restreinte aux caractères d'un nom de launcher."""
    value = os.environ.get("ANGULAR_TEST_BROWSER", "").strip() or "ChromeHeadless"
    if not _BROWSER_RE.fullmatch(value):
        logger.warning("[tests] ANGULAR_TEST_BROWSER=%r invalide : ChromeHeadless utilisé", value)
        return "ChromeHeadless"
    return value


# Auto-réparation des dépendances : le marqueur d'installation (.git/opencode-pipeline-npm-deps) dit « npm ci a réussi »,
# pas « node_modules est intact ». Une installation interrompue, un `npm install` lancé ensuite (par l'IA ou un test) ou un
# disque plein peuvent laisser node_modules incomplet ; le pipeline sautait alors npm ci à chaque run (empreinte inchangée) et
# les tests échouaient pour toujours sur « Cannot find module ». Sur CE symptôme, on réinstalle proprement une fois.
_MISSING_MODULE_RE = re.compile(r"Cannot find module|MODULE_NOT_FOUND|ERR_MODULE_NOT_FOUND")
_HEALED: set[str] = set()   # repos déjà réparés dans CE processus (un run) : une seule réparation par repo


_EXTRA_CHECK_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_-]{0,39}")
_EXTRA_CHECKS_MAX = setting('tests_runner.extra_checks_max', 5)


def node_extra_checks() -> list[str]:
    """Scripts npm lancés APRÈS `npm test` (NODE_EXTRA_CHECKS="lint,build", vide par défaut).

    Un script absent du package.json est ignoré (le même réglage sert des repos différents) ; un nom qui n'est pas
    un nom de script simple est refusé, et la liste est bornée : la valeur ne devient jamais une ligne de commande."""
    names: list[str] = []
    for part in os.environ.get("NODE_EXTRA_CHECKS", "").split(","):
        name = part.strip()
        if not name:
            continue
        if not _EXTRA_CHECK_RE.fullmatch(name):
            logger.warning("[tests] NODE_EXTRA_CHECKS : nom %r invalide, ignoré", name)
            continue
        if name not in names:
            names.append(name)
    return names[:_EXTRA_CHECKS_MAX]


def _package_scripts(repo_dir: Path) -> set[str]:
    try:
        data = json.loads((repo_dir / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    scripts = data.get("scripts") if isinstance(data, dict) else None
    return set(scripts) if isinstance(scripts, dict) else set()


def _run_extra_checks(repo_dir: Path, timeout: float) -> CmdResult | None:
    """None si tout passe (ou rien à lancer) ; sinon le résultat du premier script en échec, préfixé de son nom."""
    wanted = node_extra_checks()
    if not wanted:
        return None
    available = _package_scripts(repo_dir)
    for name in wanted:
        if name not in available:
            logger.info("[tests] script npm %r absent du package.json de %s : ignoré", name, repo_dir.name)
            continue
        result = run(["npm", "run", name], cwd=repo_dir, timeout=timeout, env=untrusted_env())
        if not result.ok:
            logger.error("[tests] npm run %s : ÉCHEC sur %s", name, repo_dir.name)
            return CmdResult(
                result.exit_code, result.stdout,
                f"« npm run {name} » en échec — les tests passent mais cette vérification doit aussi réussir :\n"
                + (result.stderr or ""),
            )
        logger.info("[tests] npm run %s : SUCCÈS sur %s", name, repo_dir.name)
    return None


def _node_test_command(repo_type: str) -> list[str]:
    if repo_type == "angular":
        return ["npm", "test", "--", "--watch=false", f"--browsers={angular_test_browser()}"]
    return ["npm", "test"]


def _heal_dependencies(repo_dir: Path) -> CmdResult | None:
    """Oublie le marqueur puis relance l'installation (npm ci supprime node_modules avant de réinstaller)."""
    marker = _deps_marker(repo_dir)
    try:
        if marker is not None:
            marker.unlink(missing_ok=True)
    except OSError:
        pass
    return _npm_install_if_needed(repo_dir)


# --- Flutter : `flutter pub get` (réseau, hors secrets), `flutter analyze --no-pub`, puis `flutter test --no-pub` ---------------------------------
_FLUTTER_DEPS_MARKER = "opencode-pipeline-flutter-deps"
_FLUTTER_MANIFESTS = ("pubspec.yaml", "pubspec.lock")
_PUB_MISSING_RE = re.compile(r"Could not find package|Target of URI doesn't exist|Couldn't resolve the package|"
                             r"Failed to resolve package|Package .* not found")
_FLUTTER_HEALED: set[str] = set()


def _flutter_fingerprint(repo_dir: Path) -> str | None:
    """Empreinte de pubspec.yaml + pubspec.lock ; None : impossible, réinstaller."""
    digest = hashlib.sha256(b"flutter pub get")
    for name in _FLUTTER_MANIFESTS:
        path = repo_dir / name
        digest.update(b"\0" + name.encode() + b"\0")
        if not path.is_file():
            digest.update(b"<absent>")
            continue
        try:
            if path.stat().st_size > _MAX_MANIFEST_BYTES:
                return None
            digest.update(path.read_bytes())
        except OSError:
            return None
    return digest.hexdigest()


def _flutter_pub_get_if_needed(repo_dir: Path, *, force: bool = False) -> CmdResult | None:
    """`flutter pub get` si .dart_tool/package_config.json manque ou si les manifestes ont changé depuis la dernière
    réussite. Retourne le résultat en ÉCHEC, ou None. Le code du repo (build hooks, dépendances) est non fiable :
    environnement sans secrets."""
    git_dir = repo_dir / ".git"
    marker = git_dir / _FLUTTER_DEPS_MARKER if git_dir.is_dir() and not git_dir.is_symlink() else None
    fingerprint = _flutter_fingerprint(repo_dir)
    try:
        installed = marker.read_text(encoding="utf-8").strip() if marker and marker.is_file() else None
    except OSError:
        installed = None
    if (not force and (repo_dir / ".dart_tool" / "package_config.json").is_file()
            and fingerprint is not None and installed == fingerprint):
        logger.debug("[tests] dépendances pub déjà à jour sur %s", repo_dir.name)
        return None
    logger.info("[tests] flutter pub get nécessaire sur %s", repo_dir.name)
    result = run(["flutter", "pub", "get"], cwd=repo_dir, timeout=600, env=untrusted_env())
    if not result.ok:
        logger.error("[tests] flutter pub get a échoué sur %s : %s", repo_dir.name, result.stderr[:300])
        return result
    if marker is not None and fingerprint is not None:
        try:
            marker.write_text(fingerprint + "\n", encoding="utf-8")
        except OSError as exc:
            logger.warning("[tests] marqueur pub non écrit sur %s : %s", repo_dir.name, exc)
    return None


def _run_flutter_analyze(repo_dir: Path, timeout: int) -> CmdResult:
    """`flutter analyze --no-pub` : même exigence que le .gitlab-ci.yml du repo (le moindre message — erreur,
    avertissement ou info — donne un code de sortie non nul)."""
    result = run(["flutter", "analyze", "--no-pub"], cwd=repo_dir, timeout=timeout, env=untrusted_env())
    if result.ok:
        logger.info("[tests] flutter analyze : SUCCÈS sur %s", repo_dir.name)
        return result
    logger.error("[tests] flutter analyze : ÉCHEC sur %s", repo_dir.name)
    return CmdResult(
        result.exit_code or 1, result.stdout,
        "flutter analyze en échec — flutter test NON lancé (corrige d'abord ces messages) :\n"
        + result.stdout[-3000:] + ("\n" + result.stderr[-1000:] if result.stderr else ""),
    )


def flutter_test_concurrency() -> int:
    """Nombre de suites `flutter test` lancées en parallèle (FLUTTER_TEST_CONCURRENCY, défaut 1).

    Constat d'exploitation : avec la concurrence par défaut, `flutter test` reste figé dans le conteneur
    agent (outil Dart et frontend_server en attente, aucun flutter_tester lancé) ; avec --concurrency=1
    la suite passe en environ une minute. 1 est donc le défaut ; une valeur invalide donne 1."""
    raw = os.environ.get("FLUTTER_TEST_CONCURRENCY", "").strip()
    if not raw:
        return 1
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if not 1 <= value <= 16:
        logger.warning("[tests] FLUTTER_TEST_CONCURRENCY invalide (1 à 16 attendu) : 1 utilisé")
        return 1
    return value


def _run_flutter_tests(repo_dir: Path, timeout: int) -> CmdResult:
    failure = _flutter_pub_get_if_needed(repo_dir)
    if failure is not None:
        return CmdResult(
            failure.exit_code or 1, failure.stdout,
            "installation des dépendances pub en échec — tests NON lancés :\n" + failure.stderr[-3000:],
        )
    analysis = _run_flutter_analyze(repo_dir, timeout)
    if not analysis.ok:
        return analysis
    command = ["flutter", "test", "--no-pub", f"--concurrency={flutter_test_concurrency()}"]
    result = run(command, cwd=repo_dir, timeout=timeout, env=untrusted_env())
    key = str(repo_dir.resolve())
    if not result.ok and key not in _FLUTTER_HEALED and _PUB_MISSING_RE.search(f"{result.stdout}\n{result.stderr}"):
        _FLUTTER_HEALED.add(key)
        logger.warning("[tests] paquet pub introuvable sur %s : réinstallation, puis nouvel essai (une seule fois)",
                       repo_dir.name)
        failure = _flutter_pub_get_if_needed(repo_dir, force=True)
        if failure is not None:
            return CmdResult(failure.exit_code or 1, failure.stdout,
                             "installation des dépendances pub en échec — tests NON lancés :\n" + failure.stderr[-3000:])
        result = run(command, cwd=repo_dir, timeout=timeout, env=untrusted_env())
    return result



def _sdk_test_env() -> dict[str, str]:
    """Même politique que le service agent : jamais de credentials IA dans les SDK.

    Aussi appliquée en mode local (hors agent), où le serveur ne peut pas
    filtrer l'environnement une seconde fois.
    """
    from .agent_server import child_environment
    return child_environment(untrusted_env(), {}, command="php")


def _php_test_command(repo_dir: Path) -> list[str] | None:
    """Détecte le lanceur PHP du dépôt, sans installer Composer ni lancer du code externe.

    L'absence de lanceur doit échouer explicitement (jamais succès forcé).
    """
    if (repo_dir / "artisan").is_file():
        return ["php", "artisan", "test", "--no-ansi"]
    for script in ("bin/phpunit", "vendor/bin/phpunit", "vendor/bin/pest"):
        if (repo_dir / script).is_file():
            return ["php", script]
    return None


def _ruby_test_commands(repo_dir: Path) -> list[list[str]]:
    """Rails/Minitest et RSpec ; exécute les deux si présents (sans en ignorer un)."""
    if not (repo_dir / "Gemfile").is_file():
        return []
    commands = []
    if (repo_dir / "bin/rails").is_file():
        commands.append(["bundle", "exec", "rails", "test"])
    if (repo_dir / "spec").is_dir():
        commands.append(["bundle", "exec", "rspec"])
    return commands


def run_tests(repo_dir: Path, repo_type: str | None, timeout: int) -> CmdResult:
    logger.info("[tests] Lancement des tests sur %s (type=%s, timeout=%ss)", repo_dir.name, repo_type, timeout)

    if repo_type in ("angular", "node"):
        failure = _npm_install_if_needed(repo_dir)
        if failure is not None:
            result = _install_failure(failure)
        else:
            command = _node_test_command(repo_type)
            result = run(command, cwd=repo_dir, timeout=timeout, env=untrusted_env())
            key = str(repo_dir.resolve())
            if not result.ok and key not in _HEALED and _MISSING_MODULE_RE.search(f"{result.stdout}\n{result.stderr}"):
                _HEALED.add(key)
                logger.warning(
                    "[tests] module introuvable sur %s : node_modules probablement incomplet — réinstallation propre, "
                    "puis nouvel essai (une seule fois)", repo_dir.name,
                )
                failure = _heal_dependencies(repo_dir)
                if failure is not None:
                    result = _install_failure(failure)
                else:
                    result = run(command, cwd=repo_dir, timeout=timeout, env=untrusted_env())
            if result.ok:
                extra = _run_extra_checks(repo_dir, timeout)
                if extra is not None:
                    result = extra
    elif repo_type == "spring":
        # Lot 73 (constat opérateur, « déduit, non testé dans Docker ») : en mode agent,
        # mvn tourne dans le conteneur agent — un fichier de settings écrit dans le /tmp
        # du pipeline n'y existe pas et tout test Spring échouerait (« user settings file
        # does not exist »). Le fichier est donc écrit dans le dossier des repos, partagé
        # par les deux conteneurs au même chemin (/data), hors du repo lui-même.
        # Mode local (même conteneur) : /tmp du pipeline, comportement inchangé.
        settings_dir = repo_dir.parent if agent_runner.agent_url() else None
        result = run(["mvn", "-B", "-q", *maven_proxy_args(directory=settings_dir), "test"],
                     cwd=repo_dir, timeout=timeout, env=untrusted_env())
    elif repo_type == "gradle":
        # `gradle` du système (pas ./gradlew : le wrapper télécharge sa distribution, hors allowlist). --no-daemon :
        # une exécution = un processus, rien ne survit à la commande ; le proxy passe par des propriétés -D.
        result = run(["gradle", "--no-daemon", "--console=plain", "-q", *gradle_proxy_args(), "test"],
                     cwd=repo_dir, timeout=timeout, env=untrusted_env())
    elif repo_type == "flutter":
        result = _run_flutter_tests(repo_dir, timeout)
    elif repo_type == "python":
        result = _run_python_tests(repo_dir, timeout)
    elif repo_type == "php":
        cmd = _php_test_command(repo_dir)
        result = (run(cmd, cwd=repo_dir, timeout=timeout, env=_sdk_test_env()) if cmd
                  else CmdResult(2, "", "PHP : lanceur de tests introuvable "
                                 "(artisan, bin/phpunit, vendor/bin/phpunit ou vendor/bin/pest)"))
    elif repo_type == "dotnet":
        # Empêche la restauration NuGet implicite ; elle doit être préparée en amont.
        env = {**_sdk_test_env(), "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
               "DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE": "1", "DOTNET_CLI_TELEMETRY_OPTOUT": "1"}
        result = run(["dotnet", "test", "--no-restore", "--nologo"],
                     cwd=repo_dir, timeout=timeout, env=env)
    elif repo_type == "go":
        # Aucun téléchargement de modules ou de toolchain durant les tests.
        env = {**_sdk_test_env(), "GOPROXY": "off", "GOTOOLCHAIN": "local"}
        result = run(["go", "test", "./..."], cwd=repo_dir, timeout=timeout, env=env)
    elif repo_type == "rust":
        # --locked est adapté aux applications qui versionnent Cargo.lock.
        cmd = ["cargo", "test", "--offline"]
        if (repo_dir / "Cargo.lock").is_file():
            cmd.append("--locked")
        env = {**_sdk_test_env(), "CARGO_NET_OFFLINE": "true", "RUSTUP_AUTO_INSTALL": "0"}
        result = run(cmd, cwd=repo_dir, timeout=timeout, env=env)
    elif repo_type == "ruby":
        commands = _ruby_test_commands(repo_dir)
        result = CmdResult(2, "", "Rails : Gemfile et bin/rails ou spec/ requis")
        for cmd in commands:
            result = run(cmd, cwd=repo_dir, timeout=timeout, env=_sdk_test_env())
            if not result.ok:
                break
    elif repo_type == "docs":
        logger.info("[tests] Type 'docs' : aucun test requis, succès forcé")
        result = CmdResult(0, "aucun test requis pour un repo de type docs", "")
    else:
        # Autrefois : succès forcé. Une faute de frappe dans le type (« nodejs », « Spring ») ou un
        # repo absent de la config faisait alors partir en MR du code JAMAIS testé.
        logger.error("[tests] Type de repo inconnu %r sur %s : aucune commande de test", repo_type, repo_dir.name)
        result = CmdResult(
            2, "",
            f"type de repo inconnu ({repo_type!r}) : aucune commande de test définie — types reconnus : "
            f"{', '.join(KNOWN_REPO_TYPES)}. Corrige la config des repos (voir --check-config).",
        )

    if result.ok:
        logger.info("[tests] %s : SUCCÈS", repo_dir.name)
    else:
        logger.error("[tests] %s : ÉCHEC (exit_code=%s)", repo_dir.name, result.exit_code)
    return result
