"""Lot 70 : corrections des trois écarts du fallback de modèles (revue opérateur).

Écart 1 — budgets : TASK_BUDGET_TOTAL_SEC et RUN_BUDGET_TOTAL_SEC n'étaient
vérifiés qu'AVANT chaque appel, jamais ENTRE les tentatives internes de
run_task (reprises techniques comme bascules de fallback) : 3 modèles × 2
essais × 1800 s pouvaient tenir ~3 h contre un budget de tâche d'1 h. De plus,
MODEL_FALLBACK_TIMEOUT_SEC remplaçait TIMEOUT_DEV_SEC sans le dire.
→ run_task reçoit une échéance absolue (deadline_monotonic), vérifiée avant
  CHAQUE nouvelle tentative (la première reste sous la garde de l'appelant),
  avec délai de la tentative plafonné au temps restant, et le remplacement du
  délai est annoncé dans les logs.

Écart 2 — registre : on_attempt ne recevait pas le modèle utilisé ; le registre
consignait toujours config.model_dev — la traçabilité lot 43 était fausse dès
la première bascule. → run_task transmet le modèle réel (5e argument) et le
pipeline le consigne.

Écart 3 — état du dépôt : après un timeout ou une erreur serveur au milieu
d'un appel, les fichiers déjà modifiés restaient en place et la tentative
suivante (même modèle OU modèle de secours) démarrait sur ce dépôt à moitié
travaillé, sans remise à zéro ni signalisation. → remise à l'état d'ENTRÉE
(reset --hard + clean -fd, fichiers ignorés préservés) quand le dépôt était
propre à l'entrée, et note systématique au prompt des tentatives suivantes.

Les tests vérifient les COMMANDES générées (prompt par tentative, --model,
timeout par tentative) et le nombre EXACT de tentatives, sur exécuteur simulé
(aucun réseau) et sur dépôts git RÉELS pour la restauration d'état.
"""
from __future__ import annotations

import contextvars
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from opencode_pipeline import budgets
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.model_fallback import (
    FallbackPolicy,
    classify_model_failure,
    new_report,
)
from opencode_pipeline.opencode_runner import (
    _NOTE_ETAT_DEPOT,
    classify_failure,
    classify_provider_failure,
    run_task,
)
from opencode_pipeline.pipeline import _run_tasks

PRINCIPAL = "opencode/qwen3.8-flash"
SECONDAIRE = "opencode/deepseek-v4.1-flash-free"
TERCIAIRE = "opencode/glm-5.3-flash-free"
ERREUR_5XX = "Unexpected server error, please retry"
ERREUR_402 = "402 Upstream request failed: Insufficient account funds"


@pytest.fixture
def cfg(tmp_path):
    data = tmp_path / "data"
    (data / "todo-frontend").mkdir(parents=True)
    return Config(repos=[RepoConfig("todo-frontend", "angular")], data_dir=data,
                  state_dir=tmp_path / "state", gitlab_token="t",
                  telegram_bot_token="t", telegram_chat_id="1",
                  tasks_project="fake/tasks", secret_scan_enabled=False)


@pytest.fixture
def politique():
    """Politique de test : budgets courts, attentes quasi nulles (pas de sommeil réel)."""
    return FallbackPolicy(
        models=(SECONDAIRE, TERCIAIRE), max_attempts_per_model=2,
        max_retries_transient=1, backoff_base_sec=0.01, backoff_max_sec=0.02,
        rate_limit_wait_sec=0.01,
    )


class ExecuteurSimule:
    """Exécuteur OpenCode simulé : script de (sortie, code | « TIMEOUT ») par
    appel, commandes/timeouts capturés, PROPRETÉ du dépôt mesurée AU MOMENT de
    chaque appel, effets de bord joués avant la réponse (le travail partiel de
    l'IA). Aucun réseau, aucun sous-processus IA."""

    def __init__(self, script: list[tuple[str, object]], actions=None):
        self.script = list(script)
        self.actions = list(actions or [])
        self.modeles: list[str] = []
        self.cmds: list[list[str]] = []
        self.timeouts: list[object] = []
        self.etats: list[str | None] = []   # git status --porcelain vu par CHAQUE tentative

    def __call__(self, cmd: list[str], **kwargs):
        self.cmds.append(list(cmd))
        self.modeles.append(cmd[cmd.index("--model") + 1])
        self.timeouts.append(kwargs.get("timeout"))
        cwd = Path(kwargs.get("cwd"))
        if (cwd / ".git").exists():
            r = subprocess.run(["git", "status", "--porcelain=v1"], cwd=cwd,
                               capture_output=True, text=True)
            self.etats.append(r.stdout.strip())
        else:
            self.etats.append(None)
        if self.actions:
            action = self.actions.pop(0)
            if action is not None:
                action(cwd)   # simule le travail PARTIEL de la tentative
        sortie, code = self.script.pop(0)
        if sortie:
            kwargs["stdout"].write(sortie)
        if code == "TIMEOUT":
            raise subprocess.TimeoutExpired(cmd, 10)
        return subprocess.CompletedProcess(cmd, int(code), stdout="", stderr="")


def executer(
    monkeypatch, exe: ExecuteurSimule, politique_: FallbackPolicy | None,
    dossier: Path, *, log: Path | None = None, max_tries: int = 1, timeout: int = 10,
    deadline: float | None = None, on_attempt=None,
) -> tuple[int, dict | None]:
    """run_task sur exécuteur simulé ; retourne (code, rapport si fallback).
    log : chemin du fichier de log — HORS du dépôt pour les tests git (il ne
    doit pas polluer l'état de l'arbre mesuré par l'exécuteur)."""
    log = log or (dossier / "run.log")
    rapport = new_report(PRINCIPAL, politique_) if politique_ is not None else None
    code, _ = run_task(
        dossier, "prompt de test", PRINCIPAL, timeout, log,
        fallback=politique_, fallback_report=rapport, max_tries=max_tries,
        retry_wait=0, deadline_monotonic=deadline, on_attempt=on_attempt,
    )
    return code, rapport


def sans_sommeils(monkeypatch) -> None:
    monkeypatch.setattr("opencode_pipeline.opencode_runner.time.sleep", lambda s: None)


def repo_git(dossier: Path) -> str:
    """Dépôt git réel minimal, propre, avec un commit initial. Retourne son sha."""
    dossier.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=dossier, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.local"], cwd=dossier, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=dossier, check=True)
    (dossier / ".gitignore").write_text("gen/\n", encoding="utf-8")
    (dossier / "a.txt").write_text("initial\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=dossier, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=dossier, check=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=dossier,
                          capture_output=True, text=True).stdout.strip()


def dirty_tracked(cwd: Path) -> None:
    """Travail partiel typique : fichier suivi modifié + fichier nouveau."""
    (cwd / "a.txt").write_text("moitié modifiée\n", encoding="utf-8")
    (cwd / "b_nouveau.txt").write_text("partiel\n", encoding="utf-8")


# ============================================================ écart 1 : budgets

def test_e1_echeance_passee_aucune_bascule_ni_reprise(tmp_path, monkeypatch, politique):
    """Écart 1 : l'échéance dépassée interdit TOUTE nouvelle tentative — le 402
    du principal aurait déclenché une bascule, il n'en est RIEN : 1 seul appel,
    échec final signalé, budget_stop tracé dans le rapport structuré."""
    sans_sommeils(monkeypatch)
    exe = ExecuteurSimule([(ERREUR_402, 1), ("", 0)])   # le succès n'est JAMAIS consommé
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, rapport = executer(monkeypatch, exe, politique, tmp_path,
                             deadline=time.monotonic() - 1.0)
    assert exe.modeles == [PRINCIPAL]                  # exact : la tentative 2 n'a jamais eu lieu
    assert code != 0 and rapport["success"] is False
    assert rapport["attempts"] == 1
    assert rapport["budget_stop"] and "tentative 2" in rapport["budget_stop"]
    assert len(exe.script) == 1                        # le script restant prouve l'absence d'appel


def test_e1_echeance_passee_borne_aussi_les_reprises_historiques(tmp_path, monkeypatch):
    """Écart 1 : le contrôle vaut SANS fallback — une reprise technique
    (max_tries=3) ne dépasse pas non plus l'échéance : 1 appel, pas 3."""
    sans_sommeils(monkeypatch)
    exe = ExecuteurSimule([(ERREUR_5XX, 1), ("", 0), ("", 0)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, _ = executer(monkeypatch, exe, None, tmp_path,
                       max_tries=3, deadline=time.monotonic() - 1.0)
    assert exe.modeles == [PRINCIPAL, PRINCIPAL][:1]   # exact : la reprise n'a jamais eu lieu
    assert code != 0


def test_e1_delai_de_la_tentative_plafonne_au_temps_restant(tmp_path, monkeypatch, caplog):
    """Écart 1 : l'échéance n'interdit pas seulement de NOUVELLES tentatives,
    elle PLAFONNE leur délai — la tentative 2 part avec le temps restant (~5 s),
    jamais avec la fenêtre complète de l'appelant (60 s)."""
    sans_sommeils(monkeypatch)
    exe = ExecuteurSimule([(ERREUR_5XX, 1), ("", 0)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, _ = executer(monkeypatch, exe, None, tmp_path, max_tries=2, timeout=60,
                       deadline=time.monotonic() + 5.0)
    assert code == 0 and exe.modeles == [PRINCIPAL, PRINCIPAL]
    assert exe.timeouts[0] == 60                       # la première tentative : délai de l'appelant
    assert 1 <= exe.timeouts[1] <= 5                   # la seconde : plafonnée au temps restant
    assert "plafonnée" in caplog.text and "[IA][BUDGET]" in caplog.text


def test_e1_premiere_tentative_sous_la_garde_de_l_appelant(tmp_path, monkeypatch):
    """Écart 1 : la PREMIÈRE tentative n'est pas recontrôlée (l'appelant a déjà
    vérifié le budget avant l'appel, sémantique historique lot 43) : même avec
    une échéance dépassée, l'appel part avec SON délai complet et peut réussir."""
    sans_sommeils(monkeypatch)
    exe = ExecuteurSimule([("", 0)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, _ = executer(monkeypatch, exe, None, tmp_path,
                       deadline=time.monotonic() - 1.0)
    assert code == 0 and exe.modeles == [PRINCIPAL]
    assert exe.timeouts == [10]


def test_e1_model_fallback_timeout_remplace_et_previent(tmp_path, monkeypatch, caplog):
    """Écart 1 : MODEL_FALLBACK_TIMEOUT_SEC remplace le délai de l'appelant pour
    TOUTES les tentatives (principal comme secours) — désormais ANNONCÉ dans
    les logs (plus de remplacement silencieux de TIMEOUT_DEV_SEC)."""
    sans_sommeils(monkeypatch)
    politique = FallbackPolicy(models=(SECONDAIRE,), max_attempts_per_model=2,
                               backoff_base_sec=0.01, backoff_max_sec=0.02,
                               rate_limit_wait_sec=0.01, timeout_sec=7)
    exe = ExecuteurSimule([(ERREUR_5XX, 1), (ERREUR_5XX, 1), ("", 0)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, rapport = executer(monkeypatch, exe, politique, tmp_path, max_tries=1, timeout=60)
    assert code == 0 and exe.modeles == [PRINCIPAL, PRINCIPAL, SECONDAIRE]
    assert exe.timeouts == [7, 7, 7]                   # TOUTES les tentatives, pas seulement les secours
    assert rapport["model"] == SECONDAIRE
    assert "remplace le délai de l'appelant" in caplog.text


def test_e1_echeance_transmise_est_le_min_des_budgets(cfg, monkeypatch):
    """Écart 1 (câblage pipeline) : l'échéance passée à run_task est la PLUS
    PROCHE du budget de la tâche (TASK_BUDGET_TOTAL_SEC) et du run
    (RUN_BUDGET_TOTAL_SEC) ; sans plafond, None — comportement inchangé."""
    horloge = [1000.0]
    monkeypatch.setattr(budgets, "now", lambda: horloge[0])
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)
    capturees: list = []

    def fake_dev(repo_dir, *args, **kwargs):
        capturees.append(kwargs.get("deadline_monotonic"))
        callback = kwargs.get("on_attempt")
        if callback is not None:
            callback(1, 1, 0, 2.0, args[2])
        return 0, "ok"

    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", fake_dev)
    gitlab, telegram = FakeGitLab(), FakeTelegram()

    cfg.task_budget_total_sec = 100
    _run_tasks(cfg, gitlab, telegram, [_converted()], ["todo-frontend"], "feat_x",
               run_deadline=horloge[0] + 50, stop_out={})
    assert capturees[-1] == pytest.approx(1050.0)      # le run est le plus proche

    capturees.clear()
    _run_tasks(cfg, gitlab, telegram, [_converted()], ["todo-frontend"], "feat_x",
               run_deadline=horloge[0] + 500, stop_out={})
    assert capturees[-1] == pytest.approx(1100.0)      # le budget de la tâche est le plus proche

    capturees.clear()
    cfg.task_budget_total_sec = 0
    _run_tasks(cfg, gitlab, telegram, [_converted()], ["todo-frontend"], "feat_x",
               run_deadline=None, stop_out={})
    assert capturees[-1] is None                       # aucun plafond : strictement inchangé


# ============================================================ écart 2 : registre

def test_e2_registre_consigne_le_modele_reel_de_chaque_tentative(cfg, monkeypatch):
    """Écart 2 : le registre lot 43 consigne le modèle RÉELLEMENT utilisé par
    tentative (secours compris) — plus jamais config.model_dev par défaut quand
    la chaîne de fallback a basculé."""
    monkeypatch.setattr(budgets, "_LEDGER", contextvars.ContextVar("ledger70", default=None))
    budgets.begin_ledger()
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)

    def fake_dev(repo_dir, *args, **kwargs):
        callback = kwargs["on_attempt"]
        callback(1, 2, 1, 2.0, SECONDAIRE)             # tentative 1 : échec sur le secours
        callback(2, 2, 0, 3.0, TERCIAIRE)              # tentative 2 : succès sur le suivant
        return 0, "ok"

    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", fake_dev)
    _run_tasks(cfg, FakeGitLab(), FakeTelegram(), [_converted()], ["todo-frontend"], "feat_x")
    resume = budgets.ledger_summary()
    assert resume["by_action"]["dev"]["models"] == sorted([SECONDAIRE, TERCIAIRE])
    assert resume["retries"] == 1                      # la tentative 2 est une reprise technique


def test_e2_on_attempt_recoit_la_chaine_complete(tmp_path, monkeypatch, politique):
    """Écart 2 (contrat run_task) : on_attempt reçoit le modèle de CHAQUE
    tentative — principal puis secours — dans l'ordre réel d'exécution."""
    sans_sommeils(monkeypatch)
    exe = ExecuteurSimule([(ERREUR_402, 1), ("", 0)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    vus: list[tuple[int, int, int, str]] = []
    code, _ = executer(monkeypatch, exe, politique, tmp_path,
                       on_attempt=lambda n, m, c, d, mo: vus.append((n, c, d >= 0.0, mo)))
    assert code == 0
    assert [(n, c, mo) for n, c, _, mo in vus] == [(1, 1, PRINCIPAL), (2, 0, SECONDAIRE)]


# ============================================================ écart 3 : état du dépôt

def test_e3_reprise_meme_modele_redemarre_sur_depot_propre(tmp_path, monkeypatch):
    """Écart 3 : la tentative 1 a modifié des fichiers puis échoué — la reprise
    démarre sur l'état d'ENTRÉE restauré (a.txt intact, b_nouveau.txt disparu),
    et le travail partiel ne survit pas à l'appel."""
    depot = tmp_path / "depot"
    repo_git(depot)
    exe = ExecuteurSimule([(ERREUR_5XX, 1), ("", 0)], actions=[dirty_tracked, None])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, _ = executer(monkeypatch, exe, None, depot, log=tmp_path / "run.log", max_tries=2)
    assert code == 0 and exe.modeles == [PRINCIPAL, PRINCIPAL]
    assert exe.etats[0] == ""                          # entrée propre (garantie de restauration)
    assert exe.etats[1] == ""                          # la tentative 2 démarre PROPRE
    assert (depot / "a.txt").read_text("utf-8") == "initial\n"
    assert not (depot / "b_nouveau.txt").exists()


def test_e3_bascule_fallback_redemarre_sur_depot_propre(tmp_path, monkeypatch, politique):
    """Écart 3 (le cœur de l'écart) : le modèle de secours ne repart PAS d'un
    travail à moitié fait — le dépôt est remis à l'état d'entrée avant la
    bascule, exactement comme pour une reprise même-modèle."""
    depot = tmp_path / "depot"
    repo_git(depot)
    exe = ExecuteurSimule([(ERREUR_402, 1), ("", 0)], actions=[dirty_tracked, None])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, rapport = executer(monkeypatch, exe, politique, depot, log=tmp_path / "run.log")
    assert code == 0 and exe.modeles == [PRINCIPAL, SECONDAIRE]
    assert exe.etats[0] == "" and exe.etats[1] == ""   # le secours voit un dépôt propre
    assert (depot / "a.txt").read_text("utf-8") == "initial\n"
    assert not (depot / "b_nouveau.txt").exists()
    assert rapport["model"] == SECONDAIRE and rapport["success"] is True


def test_e3_commits_de_la_tentative_perdue_abandones(tmp_path, monkeypatch):
    """Écart 3 : si la tentative perdue a COMMITÉ, le commit part avec elle —
    la tentative suivante redémarre sur le sha d'entrée, arbre propre."""
    def commit_partiel(cwd: Path) -> None:
        dirty_tracked(cwd)
        subprocess.run(["git", "add", "-A"], cwd=cwd, check=True)
        subprocess.run(["git", "commit", "-qm", "travail partiel"], cwd=cwd, check=True)

    depot = tmp_path / "depot"
    repo_git(depot)
    sha_initial = subprocess.run(["git", "rev-parse", "HEAD"], cwd=depot,
                                 capture_output=True, text=True).stdout.strip()
    exe = ExecuteurSimule([(ERREUR_5XX, 1), ("", 0)], actions=[commit_partiel, None])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, _ = executer(monkeypatch, exe, None, depot, log=tmp_path / "run.log", max_tries=2)
    assert code == 0 and exe.etats[1] == ""
    sha_final = subprocess.run(["git", "rev-parse", "HEAD"], cwd=depot,
                               capture_output=True, text=True).stdout.strip()
    assert sha_final == sha_initial                    # le commit perdu est abandonné


def test_e3_depot_sale_a_l_entree_jamais_restaure_mais_signale(tmp_path, monkeypatch):
    """Écart 3 (garde-fou) : un dépôt DÉJÀ sale à l'entrée n'est JAMAIS
    restauré (on ne peut pas distinguer le travail de l'utilisateur de celui de
    l'IA — un reset --hard écraserait sa modification, un clean -fd supprimerait
    son fichier non suivi). Preuve : le fichier non suivi UTILISATEUR survit à
    la reprise, et le modèle est prévenu par le prompt."""
    depot = tmp_path / "depot"
    repo_git(depot)
    (depot / "c_utilisateur.txt").write_text("travail UTILISATEUR non suivi\n", encoding="utf-8")
    exe = ExecuteurSimule([(ERREUR_5XX, 1), ("", 0)], actions=[dirty_tracked, None])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, _ = executer(monkeypatch, exe, None, depot, log=tmp_path / "run.log", max_tries=2)
    assert code == 0 and exe.modeles == [PRINCIPAL, PRINCIPAL]
    assert "c_utilisateur.txt" in exe.etats[1]         # le non suivi UTILISATEUR n'est pas nettoyé
    assert (depot / "c_utilisateur.txt").read_text("utf-8") == "travail UTILISATEUR non suivi\n"
    assert (depot / "a.txt").read_text("utf-8") == "moitié modifiée\n"   # pas de reset --hard non plus
    assert (depot / "b_nouveau.txt").exists()          # le travail partiel de l'IA reste (pas de clean)
    assert "Note du pipeline" in exe.cmds[1][-1]        # ...et le modèle est prévenu


def test_e3_dossier_non_git_note_au_prompt_sans_exception(tmp_path, monkeypatch):
    """Écart 3 (dégradation gracieuse) : hors dépôt git, pas de restauration
    possible — aucune exception, et le prompt des tentatives suivantes porte la
    note (la première reste intacte)."""
    exe = ExecuteurSimule([(ERREUR_5XX, 1), ("", 0)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, _ = executer(monkeypatch, exe, None, tmp_path, max_tries=2)
    assert code == 0 and exe.modeles == [PRINCIPAL, PRINCIPAL]
    assert exe.cmds[0][-1] == "prompt de test"          # tentative 1 : prompt PUR
    assert exe.cmds[1][-1].startswith("prompt de test")
    assert "Note du pipeline" in exe.cmds[1][-1]


def test_e3_note_sur_bascule_fallback(tmp_path, monkeypatch, politique):
    """Écart 3 : la note accompagne la BASCULE (tentative sur le secours),
    pas seulement la reprise même-modèle."""
    exe = ExecuteurSimule([(ERREUR_402, 1), ("", 0)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, _ = executer(monkeypatch, exe, politique, tmp_path)
    assert code == 0 and exe.modeles == [PRINCIPAL, SECONDAIRE]
    assert exe.cmds[0][-1] == "prompt de test"
    assert "Note du pipeline" in exe.cmds[1][-1]


def test_e3_git_casse_note_sans_crash(tmp_path, monkeypatch):
    """Écart 3 (robustesse) : si le dépôt devient inutilisable PENDANT la
    tentative (git cassé), la restauration échoue sans lever — la note au
    prompt prend le relais et la chaîne continue."""
    depot = tmp_path / "depot"
    repo_git(depot)

    def casser_git(cwd: Path) -> None:
        shutil.rmtree(cwd / ".git")

    exe = ExecuteurSimule([(ERREUR_5XX, 1), ("", 0)], actions=[casser_git, None])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, _ = executer(monkeypatch, exe, None, depot, log=tmp_path / "run.log", max_tries=2)
    assert code == 0 and exe.modeles == [PRINCIPAL, PRINCIPAL]
    assert "Note du pipeline" in exe.cmds[1][-1]


def test_e3_fichiers_ignores_jamais_effaces_par_la_restauration(tmp_path, monkeypatch):
    """Écart 3 (limite documentée, testée) : la restauration (reset --hard +
    clean -fd) ne touche JAMAIS les fichiers ignorés — le gen/old.txt présent à
    l'entrée survit, et la note couvre ce que la restauration ne garantit pas."""
    depot = tmp_path / "depot"
    repo_git(depot)
    (depot / "gen").mkdir()
    (depot / "gen" / "old.txt").write_text("généré avant l'appel\n", encoding="utf-8")
    exe = ExecuteurSimule([(ERREUR_5XX, 1), ("", 0)],
                          actions=[lambda c: (dirty_tracked(c),
                                              (c / "gen" / "new.txt").write_text("x")),
                                   None])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, _ = executer(monkeypatch, exe, None, depot, log=tmp_path / "run.log", max_tries=2)
    assert code == 0 and exe.etats[1] == ""            # arbre suivi restauré
    assert (depot / "a.txt").read_text("utf-8") == "initial\n"
    assert (depot / "gen" / "old.txt").exists()        # l'ignoré d'entrée n'est pas effacé
    assert (depot / "gen" / "new.txt").exists()        # ...ni celui de la tentative perdue
    assert "Note du pipeline" in exe.cmds[1][-1]        # la note signale ce résidu possible


def test_e3_note_sans_motif_d_erreur():
    """Écart 3 : la note ne contient AUCUN motif classable — elle ne doit jamais
    contaminer la classification du segment de log de la tentative suivante."""
    assert classify_model_failure(1, _NOTE_ETAT_DEPOT) == "unknown"
    assert classify_failure(_NOTE_ETAT_DEPOT) is None
    assert classify_provider_failure(1, _NOTE_ETAT_DEPOT) is False


# ============================================================ non-régression

def test_non_regression_sans_fallback_sans_echeance(tmp_path, monkeypatch):
    """Sans fallback ni échéance : reprise historique inchangée — même modèle
    rejoué avec le délai complet de l'appelant ; seule la note d'état (écart 3,
    voulue) accompagne la tentative 2."""
    sans_sommeils(monkeypatch)
    exe = ExecuteurSimule([(ERREUR_5XX, 1), ("", 0)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, _ = executer(monkeypatch, exe, None, tmp_path, max_tries=2, timeout=30)
    assert code == 0 and exe.modeles == [PRINCIPAL, PRINCIPAL]
    assert exe.timeouts == [30, 30]                    # aucun plafond sans échéance
    assert exe.cmds[0][-1] == "prompt de test"
    assert "Note du pipeline" in exe.cmds[1][-1]


def test_non_regression_succes_premier_appel_rapport_vierge(tmp_path, monkeypatch, politique):
    """Succès du principal : aucun budget_stop, aucun essai supplémentaire, le
    rapport structuré reste celui du lot 69 (budget_stop=None)."""
    sans_sommeils(monkeypatch)
    exe = ExecuteurSimule([("", 0)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, rapport = executer(monkeypatch, exe, politique, tmp_path,
                             deadline=time.monotonic() + 3600.0)
    assert code == 0 and exe.modeles == [PRINCIPAL]
    assert rapport["success"] is True and rapport["attempts"] == 1
    assert rapport["budget_stop"] is None


# ============================================================ harnais pipeline

class FakeGitLab:
    def __init__(self):
        self.statuses: list[tuple[int, str, list[str]]] = []
        self.notes: list[tuple[int, str]] = []

    def set_status(self, project, iid, add, remove):
        self.statuses.append((iid, add, list(remove)))

    def set_status_confirmed(self, project, iid, add, remove, expected_text_fingerprint=None):
        self.set_status(project, iid, add, remove)

    def post_note(self, project, iid, body):
        self.notes.append((iid, body))


class FakeTelegram:
    def __init__(self):
        self.messages: list[str] = []

    def send_message(self, chat_id, body, **kwargs):
        self.messages.append(body)


def _converted(row=9, repo="todo-frontend", groupe=""):
    return {"row_number": row, "Repo": repo, "Groupe": groupe,
            "Description": "tâche", "Prompt": "prompt"}
