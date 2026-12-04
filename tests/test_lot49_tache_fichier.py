"""Lot interne 49 (L41-0) — option CLI ``--task-file`` et livraison locale.

Conformité directe à la spécification (critères de test du sous-lot) :
- TOUT appel à GitLabClient fait échouer le test (classe patchée qui lève) et la
  tâche va quand même jusqu'au commit ;
- aucun ``git push`` (patch sur la fonction d'exécution ``git_ops._push`` qui
  lève si elle est appelée) ;
- le verrou est pris puis libéré (un second ``acquire_lock`` réussit) ;
- dépôt hors périmètre, lien symbolique, fichier trop gros, fichier vide et
  fichier absent sont refusés AVANT tout démarrage de l'agent ;
- le patch généré s'applique (``git apply --check``) sur un clone neuf.

Le chemin GitLab pur n'est PAS re-testé ici : les 1777 tests antérieurs (dont
les caractérisations du flux et les tests dorés implicites des lots 32/40/41/42)
en sont le filet — aucune de leurs assertions n'a été modifiée.
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from benchmarks.parity.collect import check_criteria
from benchmarks.parity.replay import replay
from benchmarks.parity.v1_evidence import extract_history, verify_start
from opencode_pipeline.autocorrect import AutocorrectOutcome
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.local_delivery import LocalDelivery
from opencode_pipeline.lock import acquire_lock, release_lock
from opencode_pipeline.pipeline import run_pipeline
from opencode_pipeline.task_file import TaskFileError, load_task_file

# ---------------------------------------------------------------------------
# Outils
# ---------------------------------------------------------------------------

def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)


def _init_repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    for rel, content in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")
    return path


_VALID_BODY = (
    "---\n"
    "repos: todo-backend\n"
    "groupe: demo\n"
    "---\n"
    "## Description\n"
    "Ajouter un endpoint ping\n"
    "\n"
    "## Prompt\n"
    "Ajoute GET /ping qui retourne pong.\n"
)


class _RaisingGitLabClient:
    """Classe substituée à GitLabClient : sa CONSTRUCTION seule fait échouer le
    test — preuve qu'en livraison locale aucun client n'est jamais construit."""

    def __init__(self, *args, **kwargs):
        raise AssertionError("GitLabClient construit en mode livraison locale (interdit)")


class FakeTelegram:
    def __init__(self):
        self.messages: list[str] = []
        self.suppressed_count = 0

    def send_message(self, chat_id, text, parse_mode="Markdown", bypass_rate_limit=False):
        self.messages.append(text)
        return True


@pytest.fixture(autouse=True)
def _tasks_dir_locale(request, tmp_path):
    """Les tests qui utilisent la fixture `config` du conftest pointent TASKS_DIR
    vers un dossier de test (le défaut d'environnement serait /data/tasks) et
    transforment le repo todo-backend en dépôt git RÉEL (les validations L41-0
    exigent des dépôts déjà clonés)."""
    if "config" in request.fixturenames:
        config = request.getfixturevalue("config")
        config.tasks_dir = tmp_path / "taches"
        _init_repo(config.data_dir / "todo-backend", {"src/app.py": "v1\n"})


def _write_task_file(config: Config, content: str = _VALID_BODY, name: str = "001-ping.md") -> Path:
    config.tasks_dir.mkdir(parents=True, exist_ok=True)
    path = config.tasks_dir / name
    if content == "":
        path.write_bytes(b"")
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _env_isolee(tmp_path: Path, monkeypatch) -> Path:
    """Environnement minimal pour main() : un repo cloné, TASKS_DIR dédié, sans jetons."""
    data_dir = tmp_path / "data"
    _init_repo(data_dir / "todo-backend", {"src/app.py": "v1\n"})
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("GITLAB_REPOS", "todo-backend:node")
    monkeypatch.setenv("TASKS_DIR", str(tmp_path / "taches"))
    for var in ("GITLAB_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "GIT_DEFAULT_BRANCH"):
        monkeypatch.delenv(var, raising=False)
    return data_dir


# ---------------------------------------------------------------------------
# Refus de validation (avant tout démarrage d'agent)
# ---------------------------------------------------------------------------

def test_refus_fichier_absent(config, tmp_path):
    with pytest.raises(TaskFileError, match="absent"):
        load_task_file(config, tmp_path / "inexistant.md")


def test_refus_fichier_vide(config):
    path = _write_task_file(config, content="")
    with pytest.raises(TaskFileError, match="vide"):
        load_task_file(config, path)


def test_refus_fichier_trop_gros(config):
    config.task_file_max_bytes = 1024
    path = _write_task_file(config, content="x" * 2048)   # > TASK_FILE_MAX_BYTES
    with pytest.raises(TaskFileError, match="trop gros"):
        load_task_file(config, path)


def test_refus_lien_symbolique(config, tmp_path):
    config.tasks_dir.mkdir(parents=True, exist_ok=True)
    reel = config.tasks_dir / "cible-reelle.md"   # sous racine autorisée : c'est bien
    reel.write_text(_VALID_BODY, encoding="utf-8")  # le LIEN qui est refusé
    lien = config.tasks_dir / "001-lien.md"
    lien.symlink_to(reel)
    with pytest.raises(TaskFileError, match="lien symbolique"):
        load_task_file(config, lien)


def test_refus_chemin_hors_dossiers_autorises(config, tmp_path):
    hors = tmp_path / "ailleurs.md"
    hors.write_text(_VALID_BODY, encoding="utf-8")
    with pytest.raises(TaskFileError, match="hors des dossiers autorisés"):
        load_task_file(config, hors)   # chemin absolu hors CWD et TASKS_DIR


def test_refus_repo_hors_perimetre(config):
    path = _write_task_file(config, content=_VALID_BODY.replace("todo-backend", "autre-repo"))
    with pytest.raises(TaskFileError, match="refusé"):
        load_task_file(config, path)


def test_refus_repo_non_clone(config):
    config.repos = [RepoConfig("autre-repo", "node")]
    path = _write_task_file(config, content=_VALID_BODY.replace("todo-backend", "autre-repo"))
    with pytest.raises(TaskFileError, match="non cloné"):
        load_task_file(config, path)


def test_refus_cle_en_tete_inconnue(config):
    path = _write_task_file(config, content=_VALID_BODY.replace("groupe: demo", "priorite: haute"))
    with pytest.raises(TaskFileError, match="clé d'en-tête inconnue"):
        load_task_file(config, path)


def test_refus_sans_repos_et_sans_repo_cli(config):
    path = _write_task_file(config, content=_VALID_BODY.replace("repos: todo-backend\n", ""))
    with pytest.raises(TaskFileError, match="--repo"):
        load_task_file(config, path)


def test_repos_fournis_par_option_cli(config):
    path = _write_task_file(config, content=_VALID_BODY.replace("repos: todo-backend\n", ""))
    task = load_task_file(config, path, extra_repos=["todo-backend"])
    assert task["Repo"] == "todo-backend"


def test_refus_en_tete_non_ferme(config):
    path = _write_task_file(
        config,
        content=_VALID_BODY.replace("---\n## Description", "## Description", 1),
    )
    with pytest.raises(TaskFileError, match="non fermé"):
        load_task_file(config, path)


def test_refus_utf8_invalide(config):
    path = _write_task_file(config)
    path.write_bytes(b"---\nrepos: todo-backend\n---\n\xff\xfe invalid\n")
    with pytest.raises(TaskFileError, match="UTF-8"):
        load_task_file(config, path)


def test_validation_refuse_avant_tout_demarrage_agent(tmp_path, monkeypatch):
    """Un refus sort en code 5 et NE CONSTRUIT JAMAIS le run : run_pipeline
    (seul chemin vers l'agent) lève si appelé."""
    import main as main_module

    _env_isolee(tmp_path, monkeypatch)
    monkeypatch.setattr(main_module, "run_pipeline",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("run_pipeline appelé après refus")))
    monkeypatch.setattr("sys.argv", ["main.py", "--task-file", str(tmp_path / "absent.md")])
    assert main_module.main() == 5


def test_tache_acceptee_replis_description_prompt(config):
    path = _write_task_file(config, content=(
        "---\nrepos: todo-backend\n---\n"
        "Première ligne : titre de fait\n"
        "corps sans sections\n"
    ))
    task = load_task_file(config, path)
    assert task["row_number"] == "001-ping"
    assert task["Author"] == "local-file"
    assert task["Groupe"] == ""
    assert task["Description"] == "Première ligne : titre de fait"   # repli équivalent-titre
    assert "corps sans sections" in task["Prompt"]                    # repli corps entier


def test_tache_acceptee_sections_extraites(config):
    task = load_task_file(config, _write_task_file(config))
    assert task["row_number"] == "001-ping"
    assert task["Repo"] == "todo-backend"
    assert task["Groupe"] == "demo"
    assert task["Description"] == "Ajouter un endpoint ping"
    assert task["Prompt"] == "Ajoute GET /ping qui retourne pong."


# ---------------------------------------------------------------------------
# Chemin heureux : tâche fichier → commit local, zéro GitLab, zéro push
# ---------------------------------------------------------------------------

def test_task_file_livraison_locale_bout_en_bout(config, tmp_path):
    config.default_branch = "main"
    path = _write_task_file(config)

    task = load_task_file(config, path)
    task_id = task["row_number"]

    sink = LocalDelivery(config, task_id=task_id)

    def fake_run_task(repo_dir, prompt, model, timeout, log_file, **kwargs):
        (repo_dir / "src" / "app.py").write_text("v2\n", encoding="utf-8")
        return 0, "ok"

    # branche de travail pré-créée (ce que ferait create_or_checkout_branch)
    repo_dir = config.data_dir / "todo-backend"
    _git(repo_dir, "checkout", "-q", "-b", "feat_x_1")

    with patch("opencode_pipeline.pipeline.GitLabClient", new=_RaisingGitLabClient), \
         patch("opencode_pipeline.pipeline.TelegramClient", return_value=FakeTelegram()), \
         patch("opencode_pipeline.pipeline.generate_local_branch_name", return_value="feat_x_1"), \
         patch("opencode_pipeline.pipeline.create_or_checkout_branch", return_value=CmdResult(0, "", "")), \
         patch("opencode_pipeline.pipeline.run_task", side_effect=fake_run_task), \
         patch("opencode_pipeline.pipeline._test_with_autocorrect",
               return_value=AutocorrectOutcome(CmdResult(0, "tests ok", ""), 0)), \
         patch("opencode_pipeline.git_ops._push",
               side_effect=AssertionError("git push appelé en livraison locale (interdit)")):
        outcome = run_pipeline(config, local_task=task, local_sink=sink)

    # ce que fait le finally de main() : persistance du rapport
    sink.finalize()

    # --- la tâche est allée JUSQU'AU COMMIT, sans push ni MR ---
    assert outcome["outcome"] == "completed"
    assert outcome["tasks_ok"] == 1 and outcome["tasks_ko"] == 0
    result = outcome["repo_results"][0]
    assert result["status"] == "delivered_local" and result["mr_url"] is None
    assert result["patch"] == "feat_x_1.patch"
    commits = subprocess.run(["git", "log", "--oneline", "main..feat_x_1"],
                             cwd=repo_dir, check=True, capture_output=True, text=True).stdout.strip()
    assert len(commits.splitlines()) == 1          # exactement le commit de la tâche

    # --- le verrou est libéré : un second acquire réussit (puis re-libéré) ---
    acquired, _msg = acquire_lock(config.lock_file, stale_minutes=5)
    assert acquired is True
    release_lock(config.lock_file)

    # --- résultats locaux : rapport + patch, 0600 ---
    results_dir = config.data_dir / "results" / task_id
    report = results_dir / "report.md"
    patch_file = results_dir / "feat_x_1.patch"
    assert report.is_file() and patch_file.is_file()
    assert report.stat().st_mode & 0o777 == 0o600
    assert patch_file.stat().st_mode & 0o777 == 0o600
    contenu = report.read_text(encoding="utf-8")
    assert "Livraison locale" in contenu and "feat_x_1.patch" in contenu
    assert "Aucun push, aucune MR" in contenu

    # --- le patch s'applique sur un clone neuf de la branche de base (critère d'acceptation) ---
    clone = tmp_path / "clone-neuf"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(repo_dir), str(clone)],
                   check=True, capture_output=True)
    subprocess.run(["git", "apply", "--check", str(patch_file)], cwd=clone, check=True, capture_output=True)

    # V2-L10A: observe the real engine's local history, then independently
    # replay its actual patch in this disposable test clone. Agent and test
    # execution remain doubles; this is not a runtime/security qualification.
    evidence = extract_history(config.state_root, task_id, "todo-backend", outcome["run_id"])
    assert evidence["pipeline_run_id"] == outcome["run_id"]
    assert evidence["T1_seconds"] >= 0
    assert evidence["T2_seconds"] is None and evidence["T3_seconds"] is None
    assert evidence["patch_name"] == patch_file.name
    assert evidence["independent_acceptance"] is None
    base = subprocess.run(["git", "rev-parse", "main"], cwd=repo_dir,
                          check=True, capture_output=True, text=True).stdout.strip()
    assert verify_start(clone, base) == base
    criterion = {"acceptance": [{"path": "src/app.py", "sha256": hashlib.sha256(b"v2\n").hexdigest()}]}
    assert not check_criteria(criterion, clone)
    independent = replay(clone, {**criterion, "commit": base}, patch_file.parent,
                         patch_name=patch_file.name)
    assert independent["criteria_passed"] is True
    assert independent["functional_tests_executed"] is False
    assert verify_start(clone, base) == base
    subprocess.run(["git", "apply", str(patch_file)], cwd=clone, check=True, capture_output=True)
    assert check_criteria(criterion, clone)


def test_rapport_ecrit_meme_si_run_echoue(tmp_path, monkeypatch):
    """Le finally de main() écrit le rapport même sur exception du run."""
    import main as main_module

    data_dir = _env_isolee(tmp_path, monkeypatch)
    task_path = tmp_path / "taches" / "002-echec.md"
    task_path.parent.mkdir(parents=True, exist_ok=True)
    task_path.write_text(_VALID_BODY, encoding="utf-8")

    def boom(*a, **k):
        raise RuntimeError("panne moteur")

    monkeypatch.setattr("sys.argv", ["main.py", "--task-file", str(task_path)])
    monkeypatch.setattr(main_module, "run_startup_checks", lambda *a, **k: True)
    monkeypatch.setattr(main_module, "deny_proc_inspection", lambda: True)
    monkeypatch.setattr(main_module, "run_pipeline", boom)
    assert main_module.main() == 1
    report = data_dir / "results" / "002-echec" / "report.md"
    assert report.is_file()
    assert report.stat().st_mode & 0o777 == 0o600
