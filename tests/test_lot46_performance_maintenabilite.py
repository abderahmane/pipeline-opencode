"""Lot 46 — performance mesurée et maintenabilité du pipeline.

Scénarios de la consigne, chacun mappé à un test :
1.  Lecture groupée des contenus de la classification de publication
    (avant lot 46 : 2 sous-processus `git show` PAR fichier)     → test_publication_reads_contents_in_batches
2.  Mêmes décisions que la lecture fichier par fichier (texte,
    binaire, gros fichier, suppression)                          → test_batched_classification_is_equivalent_to_per_file_reads
3.  Réponse de lecture groupée illisible → repli `git show` par
    fichier, verdicts inchangés (jamais une source d'erreur)     → test_unreadable_batch_falls_back_to_per_file_shows
4.  git_ops.run transmet input et text (mode binaire inclus)     → test_run_supports_stdin_input_and_binary_mode
5.  Coûts des contrôles de sécurité mesurés séparément           → test_costs_registry_summarizes_measured_scan_durations
6.  L'historique du run porte les coûts de sécurité (`sec`)      → test_history_record_carries_security_costs
7.  Aucun coût inventé : pas de champ `sec` sans mesure          → test_history_record_has_no_sec_field_without_measurements
8.  Changer .npmrc invalide le cache d'installation npm          → test_npmrc_change_invalidates_the_npm_install_cache
9.  L'empreinte deps couvre le CONTENU du .npmrc                 → test_deps_fingerprint_includes_npmrc_content
10. Cohérence statique des dépendances sur le dépôt réel         → test_dependency_coherence_passes_on_this_repository
11. Divergence détectée (ARG version ≠ lockfile)                 → test_dependency_coherence_detects_a_broken_arg
12. Divergence détectée (empreinte sha512 modifiée)              → test_dependency_coherence_detects_a_broken_integrity
13. Source COPY manquante détectée                               → test_dependency_coherence_detects_a_missing_copy_source
14. reports.py est bien la source unique des formateurs, et les
    noms restent importables depuis pipeline (compatibilité)     → test_reports_module_is_the_single_source_of_formatters
15. Formats caractérisés (titre, liens, exclus, notes OOM/env)   → test_report_formats_are_unchanged

Aucun réseau, aucun fournisseur IA, aucun docker : la cohérence des
dépendances (10-13) est vérifiée sur les FICHIERS, par comparaison exacte
des versions et des empreintes lues — jamais inventées.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import UTC
from pathlib import Path
from unittest.mock import patch

import pytest

from opencode_pipeline import (
    costs,
    git_ops,
    history,
    publish_gate,
    reports,
    tests_runner,
)
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.publish_gate import _diff_entries, _show, _show_many

# --- outillage ---------------------------------------------------------------------------


@pytest.fixture
def config(tmp_path):
    data = tmp_path / "data"
    (data / "todo-backend").mkdir(parents=True)
    cfg = Config(repos=[RepoConfig("todo-backend", "node")],
                 data_dir=data, gitlab_token="fake-token", telegram_bot_token="fake-token",
                 telegram_chat_id="1", tasks_project="fake/tasks", secret_scan_enabled=False)
    return cfg


def _repo_git(repo: Path, *args: str) -> str:
    resultat = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return resultat.stdout


def _repo_avec_diff(tmp_path: Path, n_fichiers: int = 5, gros: bool = False) -> tuple[Path, str, str]:
    """Dépôt initial + travail « après IA » (modifications, ajouts, suppression).
    Retourne (chemin, arbre de base, arbre modifié)."""
    repo = tmp_path / "repo-cible"
    repo.mkdir()
    _repo_git(repo, "init", "-q")
    _repo_git(repo, "config", "user.email", "t@local")
    _repo_git(repo, "config", "user.name", "t")
    src = repo / "src"
    src.mkdir()
    for i in range(max(n_fichiers, 2)):
        (src / f"f{i}.py").write_text(f"x{i} = {i}\n", encoding="utf-8")
    (src / "config.json").write_text('{"a": 1}\n', encoding="utf-8")
    (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    _repo_git(repo, "add", "-A")
    _repo_git(repo, "commit", "-qm", "initial")
    _repo_git(repo, "add", "-A")
    base = _repo_git(repo, "write-tree").strip()

    for i in range(n_fichiers - 1):
        (src / f"f{i}.py").write_text(f"x{i} = {i} + 1\n", encoding="utf-8")
    (src / "config.json").write_text('{"a": 2}\n', encoding="utf-8")
    (src / "nouveau.py").write_text("new = True\n", encoding="utf-8")
    if gros:
        (src / "gros.py").write_text("v = 1\n" * (120 * 1024) + "fin = True\n", encoding="utf-8")
    (src / f"f{n_fichiers - 1}.py").unlink()
    (src / "binaire.bin").write_bytes(bytes(range(256)) * 4)
    _repo_git(repo, "add", "-A")
    return repo, base, _repo_git(repo, "write-tree").strip()


# --- 1-3 : lecture groupée de la classification de publication ---------------------------


def test_publication_reads_contents_in_batches(tmp_path):
    """5 fichiers A/M/T → 10 demandes de contenu → UN SEUL `git cat-file --batch`,
    et plus AUCUN `git show` dans la classification."""
    repo, base, tree = _repo_avec_diff(tmp_path)
    appels = {"cat-file": 0, "show": 0}
    original = publish_gate.run

    def compteur(cmd, **kwargs):
        if cmd[:2] == ["git", "cat-file"]:
            appels["cat-file"] += 1
        if cmd[:2] == ["git", "show"]:
            appels["show"] += 1
        return original(cmd, **kwargs)

    with patch.object(publish_gate, "run", compteur):
        entrees = _diff_entries(repo, base, tree)
    assert appels["cat-file"] == 1, f"attendu 1 lot, obtenu {appels['cat-file']}"
    assert appels["show"] == 0, "git show ne doit plus être utilisé quand le lot se lit"
    assert entrees, "le diff doit contenir des entrées classées"


def test_batched_classification_is_equivalent_to_per_file_reads(tmp_path):
    """Mêmes entrées (statut, chemin, catégorie, détail) que la lecture par
    `git show` fichier par fichier — texte, binaire, gros fichier, suppression."""
    repo, base, tree = _repo_avec_diff(tmp_path, n_fichiers=8, gros=True)
    par_lot = _diff_entries(repo, base, tree)
    brut = _repo_git(repo, "diff", "--raw", "--no-renames", "--no-color", "-z",
                     "--no-abbrev", base, tree)
    tokens = brut.split("\0")
    par_fichier = []
    for i in range(0, len(tokens) - 1, 2):
        entete, chemin = tokens[i], tokens[i + 1]
        if not entete.startswith(":") or not chemin:
            continue
        parts = entete[1:].split(" ")
        if len(parts) != 5:
            continue
        src_mode, dst_mode, _s, _d, status = parts
        status = status[0]
        if status not in ("A", "M", "D", "T"):
            continue
        old = (_show(repo, base, chemin) if status in ("M", "T") else "") or ""
        new = (_show(repo, tree, chemin) if status in ("A", "M", "T") else "") or ""
        categorie, detail = publish_gate.classify_path(chemin, status, old_text=old,
                                                       new_text=new, dst_mode=dst_mode)
        par_fichier.append((status, chemin, categorie, detail))
    assert [(e.status, e.path, e.category, e.detail) for e in par_lot] == par_fichier
    assert any(e.path == "src/binaire.bin" for e in par_lot), "le fichier binaire doit être classé"
    assert any(e.path == "src/gros.py" for e in par_lot), "le gros fichier doit être classé"


def test_unreadable_batch_falls_back_to_per_file_shows(tmp_path):
    """Lot illisible (réponse non comprise) → repli `git show` par fichier, et
    les décisions restent IDENTIQUES : l'optimisation n'est jamais une source d'erreur."""
    repo, base, tree = _repo_avec_diff(tmp_path, n_fichiers=4)
    avec_lot = _diff_entries(repo, base, tree)
    appels_show = {"n": 0}
    original = publish_gate.run

    def compteur(cmd, **kwargs):
        if cmd[:2] == ["git", "show"]:
            appels_show["n"] += 1
        return original(cmd, **kwargs)

    with patch.object(publish_gate, "_show_many", return_value=None), \
         patch.object(publish_gate, "run", compteur):
        en_repli = _diff_entries(repo, base, tree)
    assert appels_show["n"] > 0, "le repli doit relire les contenus fichier par fichier"
    cle = lambda e: (e.status, e.path, e.category, e.detail)  # noqa: E731
    assert [cle(e) for e in en_repli] == [cle(e) for e in avec_lot]


def test_show_many_is_none_when_output_is_garbage(tmp_path):
    repo, _base, _tree = _repo_avec_diff(tmp_path, n_fichiers=2)
    original = publish_gate.run

    def rebut(cmd, **kwargs):
        if cmd[:2] == ["git", "cat-file"]:
            class R:  # réponse volontairement incompréhensible
                ok = True
                stdout = b"n'importe quoi sans en-tete lisible"
                stderr = ""
            return R()
        return original(cmd, **kwargs)

    with patch.object(publish_gate, "run", rebut):
        assert _show_many(repo, [("arbre", "src/f0.py")]) is None


# --- 4 : git_ops.run input/text -----------------------------------------------------------


def test_run_supports_stdin_input_and_binary_mode(tmp_path):
    classic = git_ops.run(["cat"], cwd=tmp_path, input="bonjour")
    assert classic.ok and classic.stdout == "bonjour"
    binaire = git_ops.run(["cat"], cwd=tmp_path, input=b"\x00\xff\xfe", text=False)
    assert binaire.ok and binaire.stdout == b"\x00\xff\xfe"
    # Comportement par défaut inchangé : pas d'entrée standard, sortie texte.
    sans = git_ops.run(["echo", "ok"], cwd=tmp_path)
    assert sans.ok and sans.stdout.strip() == "ok"


# --- 5-7 : coûts des contrôles de sécurité -------------------------------------------------


def test_costs_registry_summarizes_measured_scan_durations():
    costs.begin()
    costs.record_scan("agentshield", 12.34)
    costs.record_scan("gitleaks", 100.0)
    costs.record_scan("opencode_json", 0.5)
    resume = costs.scans_summary()
    assert resume == {"total_ms": 112.8, "count": 3,
                      "agentshield_ms": 12.3, "gitleaks_ms": 100.0, "opencode_json_ms": 0.5}
    # Hors run ouvert : ignoré (aucun état parasite).
    costs_none = costs._registre.set(None)
    try:
        costs.record_scan("gitleaks", 5.0)
        assert costs.scans_summary() is None
    finally:
        costs._registre.reset(costs_none)
    # Type inconnu : ignoré (ni compté, ni agrégé). Durées invalides : comptées à zéro.
    costs.begin()
    costs.record_scan("inconnu", 10.0)
    costs.record_scan("gitleaks", -3.0)
    costs.record_scan("gitleaks", "pas un nombre")
    resume = costs.scans_summary()
    assert resume is not None and resume["count"] == 2 and resume["total_ms"] == 0.0
    assert "inconnu_ms" not in resume


def test_history_record_carries_security_costs(config):
    from datetime import datetime

    from opencode_pipeline.pipeline import _blank_outcome, _record_history
    costs.begin()
    costs.record_scan("agentshield", 25.0)
    costs.record_scan("gitleaks", 150.0)
    _record_history(config, datetime.now(UTC), 1.0, None, _blank_outcome("no_tasks"))
    enregistrement = history.read_records(config)[-1]
    assert enregistrement["sec"] == {"total_ms": 175.0, "count": 2,
                                     "agentshield_ms": 25.0, "gitleaks_ms": 150.0}


def test_history_record_has_no_sec_field_without_measurements(config):
    from datetime import datetime

    from opencode_pipeline.pipeline import _blank_outcome, _record_history
    costs.begin()   # run ouvert, AUCUN contrôle mesuré
    _record_history(config, datetime.now(UTC), 1.0, None, _blank_outcome("no_tasks"))
    assert "sec" not in history.read_records(config)[-1]


# --- 8-9 : cache d'installation npm par empreinte ------------------------------------------


def _repo_installe(tmp_path: Path):
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / ".git").mkdir()
    marqueur = tmp_path / ".git" / tests_runner._DEPS_MARKER
    marqueur.write_text(tests_runner._deps_fingerprint(tmp_path) + "\n", encoding="utf-8")
    return marqueur


def test_npm_install_cache_still_holds_without_npmrc(monkeypatch, tmp_path):
    _repo_installe(tmp_path)
    appels: list[list[str]] = []
    monkeypatch.setattr(tests_runner, "run",
                        lambda cmd, cwd, timeout, env=None: appels.append(cmd) or None)
    tests_runner._npm_install_if_needed(tmp_path)
    assert appels == []


def test_npmrc_change_invalidates_the_npm_install_cache(monkeypatch, tmp_path):
    from opencode_pipeline.git_ops import CmdResult
    _repo_installe(tmp_path)
    appels: list[list[str]] = []
    monkeypatch.setattr(
        tests_runner, "run",
        lambda cmd, cwd, timeout, env=None: appels.append(cmd) or CmdResult(0, "", ""))
    # Un .npmrc apparaît (registre privé, proxy...) : l'installation doit être relancée.
    (tmp_path / ".npmrc").write_text("registry=https://exemple.local/api/v4/packages/npm/\n",
                                     encoding="utf-8")
    tests_runner._npm_install_if_needed(tmp_path)
    assert ["npm", "ci"] in appels, "un .npmrc nouveau doit invalider le cache"


def test_deps_fingerprint_includes_npmrc_content(tmp_path):
    empreintes = set()
    for contenu in ("registry=a\n", "registry=b\n"):
        (tmp_path / ".npmrc").write_text(contenu, encoding="utf-8")
        empreintes.add(tests_runner._deps_fingerprint(tmp_path))
    assert len(empreintes) == 2, "le CONTENU du .npmrc doit changer l'empreinte"


# --- 10-13 : cohérence statique des dépendances --------------------------------------------

_RACINE = Path(__file__).resolve().parent.parent
_SCRIPT = _RACINE / "scripts" / "check_docker_coherence.py"

_spec = importlib.util.spec_from_file_location("check_docker_coherence_lot46", _SCRIPT)
assert _spec is not None and _spec.loader is not None
coherence = importlib.util.module_from_spec(_spec)
sys.modules["check_docker_coherence_lot46"] = coherence
_spec.loader.exec_module(coherence)


def test_dependency_coherence_passes_on_this_repository():
    processus = subprocess.run([sys.executable, str(_SCRIPT)], cwd=_RACINE, capture_output=True, text=True)
    assert processus.returncode == 0, f"vérification en échec : {processus.stdout}\n{processus.stderr}"


def _arbre_minimal(tmp_path: Path) -> Path:
    """Les fichiers que lit le vérificateur, copiés du dépôt réel."""
    racine = tmp_path / "depot"
    (racine / "docker" / "npm-tools").mkdir(parents=True)
    for relatif in ("Dockerfile", "Dockerfile.test", ".gitlab-ci.yml", "Makefile",
                    "docker/base-images.json", "docker/npm-tools/package.json",
                    "docker/npm-tools/package-lock.json", "docker/npm-tools/check-lock.js",
                    "requirements.txt", "requirements.lock",
                    "requirements-dev.txt", "requirements-dev.lock",
                    "requirements-audit.txt", "requirements-audit.lock"):
        source = _RACINE / relatif
        (racine / relatif).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    return racine


def test_dependency_coherence_detects_a_broken_arg(tmp_path):
    racine = _arbre_minimal(tmp_path)
    dockerfile = racine / "Dockerfile"
    dockerfile.write_text(dockerfile.read_text(encoding="utf-8")
                          .replace("ARG OPENCODE_AI_VERSION=1.18.34", "ARG OPENCODE_AI_VERSION=9.9.9"),
                          encoding="utf-8")
    problemes = [p for v in coherence.verifier(racine) for p in v.problemes]
    assert any("OPENCODE_AI_VERSION" in p for p in problemes)


def test_dependency_coherence_detects_a_broken_integrity(tmp_path):
    racine = _arbre_minimal(tmp_path)
    lock = racine / "docker" / "npm-tools" / "package-lock.json"
    donnees = json.loads(lock.read_text(encoding="utf-8"))
    donnees["packages"]["node_modules/ecc-universal"]["integrity"] = "sha512-invente=="
    lock.write_text(json.dumps(donnees), encoding="utf-8")
    problemes = [p for v in coherence.verifier(racine) for p in v.problemes]
    assert any("ECC_SHA512" in p for p in problemes), \
        "une empreinte modifiée dans le lock doit diverger des ARG du Dockerfile"


def test_dependency_coherence_detects_a_missing_copy_source(tmp_path):
    racine = _arbre_minimal(tmp_path)
    dockerfile = racine / "Dockerfile"
    dockerfile.write_text(dockerfile.read_text(encoding="utf-8")
                          + "\nCOPY fichier_fantome.py /app/\n", encoding="utf-8")
    problemes = [p for v in coherence.verifier(racine) for p in v.problemes]
    assert any("fichier_fantome.py" in p for p in problemes)


# --- 14-15 : extraction reports.py (maintenabilité) -----------------------------------------


def test_reports_module_is_the_single_source_of_formatters():
    """Les formateurs vivent dans reports.py ; les noms restent importables
    depuis pipeline (re-exports) : l'interface publique est inchangée."""
    from opencode_pipeline import pipeline
    for nom in ("merge_request_title", "mr_review_summary_section", "_mr_review_notes",
                "_oom_issue_note", "_env_failure_issue_note",
                "_excluded_files_note", "_excluded_files_mr_section"):
        assert getattr(pipeline, nom) is getattr(reports, nom), nom


def test_report_formats_are_unchanged(config):
    # Titre : forme historique sans ECC, borne GitLab respectée avec préfixe Draft.
    assert reports.merge_request_title("desc", False, "repo", "feat/x", "") == "Auto: repo - feat/x"
    long = reports.merge_request_title("f" * 300, True, "repo", "feat/x", "Draft: ")
    assert len(long) == 255 and long.endswith("…") and long.startswith("Draft: ")
    # Lien d'issue : URL complète (la MR vit dans un autre dépôt que l'issue).
    assert reports._issue_link(config, 7) == \
        f"[#7]({config.gitlab_base_url}/{config.tasks_project}/-/issues/7)"
    # Liste des fichiers exclus : borne de 20 lignes puis résumé.
    liste = reports._excluded_files_list([f"d{i}" for i in range(21)])
    assert len(liste.splitlines()) == 21 and liste.splitlines()[-1] == "- … et 1 autre(s)"
    # Notes d'issue OOM / panne d'environnement : phrases clés intactes.
    assert "faute de mémoire" in reports._oom_issue_note("repo", "cause") and "repo" in reports._oom_issue_note("repo", "cause")
    assert "Panne d'environnement" in reports._env_failure_issue_note("repo", "cause")
    assert "status::todo" in reports._env_failure_issue_note("repo", "cause")
    # Section revues : rien sans verdict ni constat, liens en tête sinon.
    assert reports.mr_review_summary_section(None, None, [], config) is None
    from opencode_pipeline.ecc import EccOutcome
    ecc = EccOutcome(notes=["rapport"], security_done=True, security_verdict="PASS", review_done=True)
    section = reports.mr_review_summary_section(ecc, None, [{"row_number": 7}], config)
    assert section is not None and section.startswith("### 🛡️ Revues automatiques")
    assert section.splitlines()[2].startswith("Tâche(s) liée(s) : [#7](")
    assert "Revue de sécurité (ECC) : **PASS**" in section
    assert reports._mr_review_notes(ecc, "constats") == ["rapport", "constats"]
