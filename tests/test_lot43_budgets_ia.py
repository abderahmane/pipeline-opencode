"""Lot 43 : budgets IA et maîtrise des tentatives.

Les 9 scénarios obligatoires du cahier des charges, chacun mappé à un test :
1.  Budget épuisé pendant le développement   → test_budget_epuise_pendant_le_developpement
2.  Budget épuisé pendant l'auto-correction  → test_budget_epuise_pendant_l_auto_correction
3.  Répétition de la même erreur             → test_repetition_de_la_meme_erreur
4.  Diff inchangé entre deux tentatives      → test_diff_inchange_entre_deux_tentatives
5.  Timeout fournisseur                      → test_timeout_fournisseur_degradation_controlee
6.  Erreur 429                               → test_erreur_429_reprise_en_file_et_degradation
7.  Métadonnées de coût indisponibles        → test_metadonnees_de_cout_indisponibles
8.  Arrêt propre sans perte des logs         → test_arret_propre_sans_perte_des_logs
9.  Reprise avec budget déjà partiellement   → test_reprise_budget_partiellement_consomme
    consommé                                    + test_reprise_refusee_au_dela_du_budget

Compléments : compteurs et registre (TaskBudget, Ledger, on_attempt), détection
de stérilité (stale_correction_verdict), budget du run (tâches puis repos),
comptage des tentatives antérieures (history.count_runs_for_issue), et l'invariant
« jamais de changement de modèle automatique ».

Aucun test ne touche un vrai fournisseur IA : les appels passent par des doubles
déterministes (_run_task_guarded, run_tests, _run_ai) et une horloge injectée
(monkeypatch de budgets.now) — aucun sommeil réel, aucun coût caché.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from opencode_pipeline import budgets, history, rate_limit
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.opencode_runner import (
    EXIT_UPSTREAM_AUTH,
    classify_provider_failure,
    run_task,
)
from opencode_pipeline.pipeline import (
    AutocorrectOutcome,
    _run_tasks,
    _test_commit_push,
    _test_with_autocorrect,
    run_pipeline,
)


@pytest.fixture
def config(tmp_path):
    data = tmp_path / "data"
    (data / "todo-backend").mkdir(parents=True)
    (data / "todo-frontend").mkdir(parents=True)
    cfg = Config(repos=[RepoConfig("todo-backend", "node"), RepoConfig("todo-frontend", "angular")],
                 data_dir=data, gitlab_token="fake-token", telegram_bot_token="fake-token",
                 telegram_chat_id="1", tasks_project="fake/tasks", secret_scan_enabled=False)
    cfg.timeout_dev_sec = 60
    cfg.timeout_test_sec = 60
    cfg.test_fix_max_attempts = 3
    cfg.test_fix_max_total_sec = 600
    return cfg


class FakeGitLab:
    def __init__(self, issues=None):
        self.issues = issues or []
        self.statuses: list[tuple[int, str, list[str]]] = []
        self.notes: list[tuple[int, str]] = []

    def list_todo_issues(self, project):
        return self.issues

    def list_issues_by_label(self, project, label, updated_before=None):
        return []

    def get_issue(self, project, iid):
        return next((i for i in self.issues if i["iid"] == iid), None)

    def set_status(self, project, iid, add, remove):
        self.statuses.append((iid, add, list(remove)))

    def set_status_confirmed(self, project, iid, add, remove, expected_text_fingerprint=None):
        self.set_status(project, iid, add, remove)

    def post_note(self, project, iid, body):
        self.notes.append((iid, body))


class FakeTelegram:
    def __init__(self):
        self.messages: list[str] = []
        self.suppressed_count = 0

    def send_message(self, chat_id, body, **kwargs):
        self.messages.append(body)


def _converted(row=9, repo="todo-backend", groupe=""):
    return {"row_number": row, "Repo": repo, "Groupe": groupe,
            "Description": "tâche", "Prompt": "prompt"}


def _clock(monkeypatch, start=0.0):
    """Horloge déterministe : budgets.now() lit clock[0] (les tests avancent la main)."""
    clock = [start]
    monkeypatch.setattr(budgets, "now", lambda: clock[0])
    return clock


def _git_repo(path: Path) -> None:
    """Dépôt git réel minimal (snapshot_tree y fonctionne : add -A + write-tree)."""
    import subprocess
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    (path / "a.txt").write_text("initial\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Budget épuisé pendant le développement
# ---------------------------------------------------------------------------

def test_budget_epuise_pendant_le_developpement(config, monkeypatch):
    """Tâche multi-repo : le 1er appel consomme le budget, le 2e n'est PAS lancé —
    la tâche échoue avec une note explicite au lieu de consommer encore."""
    clock = _clock(monkeypatch)
    config.task_budget_total_sec = 2   # un appel dev coûte 2 (horloge factice)
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)
    dev_calls: list[tuple[str, str]] = []

    def fake_dev(repo_dir, *args, **kwargs):
        dev_calls.append((Path(repo_dir).name, args[2]))   # (repo, modèle)
        clock[0] += 2.0
        callback = kwargs.get("on_attempt")   # le double simule le callback de run_task
        if callback is not None:
            callback(1, 1, 0, 2.0, args[2])   # lot 70 : le modèle réel est transmis
        return 0, "ok"

    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", fake_dev)
    stop: dict = {}
    budgets_out: dict[int, budgets.TaskBudget] = {}
    _, results = _run_tasks(config, gitlab, telegram, [_converted(repo="todo-backend,todo-frontend")],
                            ["todo-backend", "todo-frontend"], "feat_x",
                            budgets_out=budgets_out, stop_out=stop)
    assert results[0]["success"] is False
    assert [repo for repo, _ in dev_calls] == ["todo-backend"]   # le 2e appel n'a jamais eu lieu
    assert any(add == "status::error" for _, add, _ in gitlab.statuses)
    note = next(body for _, body in gitlab.notes if "Budget IA de la tâche épuisé" in body)
    assert "durée totale dépassée" in note
    assert "1 appel(s) IA" in note
    budget = budgets_out[9]
    assert budget.ai_calls == 1 and budget.ai_seconds == 2.0
    assert stop == {}   # tâche échouée individuellement : pas un arrêt du lot


def test_budget_de_tache_desactive_par_defaut(config):
    """TASK_BUDGET_TOTAL_SEC=0 (défaut) : aucun plafond supplémentaire — comportement historique."""
    budget = budgets.TaskBudget.from_config(config, 9)
    assert budget.total_sec is None
    assert not budget.exhausted()
    assert budget.exhausted_reason() is None
    config.task_budget_total_sec = 90
    budget = budgets.TaskBudget.from_config(config, 9)
    assert budget.total_sec == 90.0
    assert budget.remaining_sec() == pytest.approx(90.0, abs=1.0)


# ---------------------------------------------------------------------------
# 2. Budget épuisé pendant l'auto-correction
# ---------------------------------------------------------------------------

def test_budget_epuise_pendant_l_auto_correction(config, tmp_path, monkeypatch):
    """Le budget IA de la tâche liée au repo est épuisé : la boucle de correction
    ne lance AUCUN appel et s'arrête avec la raison budget_tache."""
    _clock(monkeypatch, start=100.0)
    config.task_budget_total_sec = 50
    budget = budgets.TaskBudget.from_config(config, 9)
    budget.started = 100.0 - 60.0   # 60 s déjà consommées avant même les tests
    repo = tmp_path / "repo-node"
    repo.mkdir()
    monkeypatch.setattr("opencode_pipeline.pipeline.run_tests",
                        lambda *a, **k: CmdResult(1, "", "AssertionError: boom"))

    def _guard(*args, **kwargs):
        raise AssertionError("l'IA de correction ne doit pas être lancée : budget épuisé")

    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", _guard)
    out = _test_with_autocorrect(config, "todo-backend", repo, "node", task_budgets=[budget])
    assert out.result.ok is False
    assert out.attempts == 0
    assert out.stop_reason == budgets.STOP_TASK_BUDGET
    assert "budget IA de la tâche" in budgets.stop_reason_label(out.stop_reason)


def test_budget_de_toutes_les_taches_liest_la_correction(config, tmp_path, monkeypatch):
    """Un repo lié à DEUX tâches : la correction continue tant qu'AU MOINS une
    tâche a du budget, et s'arrête quand TOUTES sont épuisées (le repo est
    corrigé pour toutes, pas pour une seule)."""
    clock = _clock(monkeypatch)
    config.task_budget_total_sec = 100
    b1 = budgets.TaskBudget.from_config(config, 9)
    b2 = budgets.TaskBudget.from_config(config, 10)
    b1.started = clock[0] - 200.0   # b1 hors budget
    b2.started = clock[0]           # b2 a encore tout son budget
    repo = tmp_path / "repo-node"
    repo.mkdir()
    calls = {"tests": 0}

    def fake_tests(repo_dir, repo_type, timeout):
        calls["tests"] += 1
        return CmdResult(1, "", f"AssertionError: essai {calls['tests']}")

    def fake_fix(*args, **kwargs):
        clock[0] += 10.0
        return 0, "corrigé"

    monkeypatch.setattr("opencode_pipeline.pipeline.run_tests", fake_tests)
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", fake_fix)
    monkeypatch.setattr("opencode_pipeline.pipeline.snapshot_tree", lambda *a, **k: None)
    out = _test_with_autocorrect(config, "todo-backend", repo, "node", task_budgets=[b1, b2])
    # Tant que b2 a du budget, la boucle tourne (bornée par test_fix_max_attempts=3).
    assert out.attempts == 3
    assert out.stop_reason is None   # arrêt par la borne historique, pas par le budget
    # Puis les deux budgets épuisés → arrêt immédiat, zéro appel.
    b2.started = clock[0] - 500.0
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("budget épuisé")))
    out2 = _test_with_autocorrect(config, "todo-backend", repo, "node", task_budgets=[b1, b2])
    assert out2.attempts == 0 and out2.stop_reason == budgets.STOP_TASK_BUDGET


# ---------------------------------------------------------------------------
# 3. Répétition de la même erreur (et correction qui réintroduit le problème)
# ---------------------------------------------------------------------------

def test_repetition_de_la_meme_erreur(config, tmp_path, monkeypatch):
    """Dépôt git réel : la 1re correction ajoute un fichier (nouvel état, la boucle
    continue), la 2e le supprime — retour à l'état d'échec initial avec la MÊME
    erreur : « répétition », la boucle s'arrête avant d'épuiser ses essais."""
    repo = tmp_path / "repo-git"
    _git_repo(repo)
    fix_calls = []

    def fake_fix(repo_dir, *args, **kwargs):
        fix_calls.append(len(fix_calls))
        target = repo / "b.txt"
        if len(fix_calls) == 1:
            target.write_text("tentative 1\n", encoding="utf-8")   # nouvel état
        else:
            target.unlink()   # réintroduit l'état initial exact
        return 0, "corrigé"

    monkeypatch.setattr("opencode_pipeline.pipeline.run_tests",
                        lambda *a, **k: CmdResult(1, "", "AssertionError: boom"))
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", fake_fix)
    out = _test_with_autocorrect(config, "todo-backend", repo, "node")
    assert out.attempts == 2                       # arrêté avant le 3e essai disponible
    assert out.stop_reason == budgets.STOP_REPETITION
    assert len(fix_calls) == 2
    assert "même échec réobtenu" in budgets.stop_reason_label(out.stop_reason)


# ---------------------------------------------------------------------------
# 4. Diff inchangé entre deux tentatives
# ---------------------------------------------------------------------------

def test_diff_inchange_entre_deux_tentatives(config, tmp_path, monkeypatch):
    """La correction prétend avoir réussi mais n'a modifié AUCUN fichier :
    retester l'identique ne peut pas donner un autre résultat — arrêt immédiat."""
    repo = tmp_path / "repo-git"
    _git_repo(repo)
    fix_calls = []

    def fake_fix(repo_dir, *args, **kwargs):
        fix_calls.append(len(fix_calls))
        return 0, "corrigé (rien fait)"   # le dépôt ne bouge pas

    monkeypatch.setattr("opencode_pipeline.pipeline.run_tests",
                        lambda *a, **k: CmdResult(1, "", "AssertionError: boom"))
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", fake_fix)
    out = _test_with_autocorrect(config, "todo-backend", repo, "node")
    assert out.attempts == 1
    assert out.stop_reason == budgets.STOP_DIFF_UNCHANGED
    assert len(fix_calls) == 1
    assert "aucun fichier" in budgets.stop_reason_label(out.stop_reason)


def test_etat_jamais_vu_avec_diff_reel_n_arrete_pas_la_boucle(config, tmp_path, monkeypatch):
    """Chaque correction produit un état d'échec NOUVEAU : pas de stérilité prouvée,
    la boucle va jusqu'à sa borne historique (test_fix_max_attempts) — on n'arrête
    que du prouvé, jamais du probable."""
    repo = tmp_path / "repo-git"
    _git_repo(repo)
    for i in range(5):
        (repo / f"fix_{i}.txt").write_text("", encoding="utf-8")   # pré-rempli : la correction en supprime un
    fix_calls = []

    def fake_fix(repo_dir, *args, **kwargs):
        fix_calls.append(len(fix_calls))
        candidate = repo / f"fix_{len(fix_calls) - 1}.txt"
        candidate.unlink()   # chaque passage change vraiment l'arbre
        return 0, "corrigé"

    monkeypatch.setattr("opencode_pipeline.pipeline.run_tests",
                        lambda *a, **k: CmdResult(1, "", f"AssertionError: échec n°{len(fix_calls)}"))
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", fake_fix)
    out = _test_with_autocorrect(config, "todo-backend", repo, "node")
    assert out.attempts == 3
    assert out.stop_reason is None


# ---------------------------------------------------------------------------
# 5. Timeout fournisseur → dégradation contrôlée
# ---------------------------------------------------------------------------

def test_timeout_fournisseur_degradation_controlee(config, monkeypatch):
    """Trois tâches, PROVIDER_FAILURES_STOP=1 : la 1re tâche en timeout (124)
    déclenche l'arrêt PROPRE du lot — les autres restent status::todo, jamais
    de changement de modèle, la raison remonte au run."""
    config.provider_failures_stop = 1
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)
    models: list[str] = []

    def fake_dev(repo_dir, *args, **kwargs):
        models.append(args[1])   # (prompt, modèle, timeout, log)
        return 124, "[TIMEOUT] la tâche a dépassé le délai imparti"

    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", fake_dev)
    stop: dict = {}
    batch = [_converted(9), _converted(10), _converted(11)]
    _, results = _run_tasks(config, gitlab, telegram, batch, ["todo-backend"], "feat_x", stop_out=stop)
    assert [r["row_number"] for r in results] == [9]          # seules les tâches DÉMARRÉES figurent
    assert stop["reason"] == "provider_unavailable"
    assert stop["remaining_rows"] == [10, 11]
    # Tâche 1 : échec individuel normal (status::error + note).
    assert any(iid == 9 and add == "status::error" for iid, add, _ in gitlab.statuses)
    # Tâches 2 et 3 : AUCUNE action distante — elles restent status::todo.
    assert all(iid == 9 for iid, _, _ in gitlab.statuses)
    assert all(iid == 9 for iid, _ in gitlab.notes)
    message = next(m for m in telegram.messages if "Fournisseur IA indisponible" in m)
    assert "status::todo" in message and "ne change pas de modèle" in message
    assert "fallback optionnel" in message  # lot 82 : la nuance est honnête
    # Invariant : le modèle est TOUJOURS celui de la config (pas de bascule automatique).
    assert models and set(models) == {config.model_dev}


def test_fournisseur_retabli_rompt_la_serie(config, monkeypatch):
    """Un échec fournisseur puis un succès : le compteur repart de zéro — la
    dégradation (plafond 2) ne se déclenche PAS sur F, SUCCÈS, F. Chaque tâche
    a son repo : un échec n'écarte pas le repo des tâches suivantes."""
    config.provider_failures_stop = 2
    config.repos.append(RepoConfig("todo-api", "node"))
    (config.data_dir / "todo-api").mkdir(exist_ok=True)
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)
    outputs = iter([(124, "[TIMEOUT] dépassé"), (0, "ok"), (124, "[TIMEOUT] dépassé")])
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded",
                        lambda *a, **k: next(outputs))
    stop: dict = {}
    batch = [_converted(9, repo="todo-backend"), _converted(10, repo="todo-frontend"),
             _converted(11, repo="todo-api")]
    _, results = _run_tasks(config, gitlab, telegram, batch,
                            ["todo-backend", "todo-frontend", "todo-api"], "feat_x", stop_out=stop)
    assert [r["success"] for r in results] == [False, True, False]
    assert "reason" not in stop   # la série a été rompue par le succès : pas d'arrêt


def test_erreur_permanente_ne_declenche_pas_la_degradation(config, monkeypatch):
    """401 / modèle inconnu : c'est une CONFIG à corriger, pas une panne — chaque
    tâche échoue individuellement (comportement historique), pas d'arrêt du lot."""
    config.provider_failures_stop = 1
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded",
                        lambda *a, **k: (1, "Error: status 401 unauthorized — invalid api key"))
    stop: dict = {}
    batch = [_converted(9), _converted(10)]
    _, results = _run_tasks(config, gitlab, telegram, batch,
                            ["todo-backend", "todo-frontend"], "feat_x", stop_out=stop)
    assert [r["success"] for r in results] == [False, False]   # les deux tâches traitées
    assert stop == {}


# ---------------------------------------------------------------------------
# 6. Erreur 429
# ---------------------------------------------------------------------------

def test_erreur_429_reprise_en_file_et_degradation(config, monkeypatch):
    """429 : la tâche est remise en status::todo (lot 37, anti-boucle) ET compte
    comme indisponibilité fournisseur — au plafond, le lot s'arrête proprement."""
    config.provider_failures_stop = 1
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded",
                        lambda *a, **k: (1, "Error: status 429 — too many requests"))
    stop: dict = {}
    batch = [_converted(9), _converted(10)]
    _, results = _run_tasks(config, gitlab, telegram, batch, ["todo-backend"], "feat_x", stop_out=stop)
    # La tâche 1 est remise en file, PAS en erreur.
    assert ("status::todo", ["status::in_progress"]) in [(s[1], s[2]) for s in gitlab.statuses]
    assert not any(add == "status::error" for _, add, _ in gitlab.statuses)
    assert rate_limit.backoff_active(config, 9)
    # La tâche 2 n'a pas été démarrée : le fournisseur est indisponible.
    assert stop["reason"] == "provider_unavailable" and stop["remaining_rows"] == [10]
    assert all(iid == 9 for iid, _, _ in gitlab.statuses)


# ---------------------------------------------------------------------------
# 7. Métadonnées de coût indisponibles
# ---------------------------------------------------------------------------

def test_metadonnees_de_cout_indisponibles(monkeypatch):
    """Le registre ne consigne QUE du mesurable (durées, appels, échecs, modèles) :
    aucune clé de coût ni de jetons, nulle part — le fournisseur n'expose rien."""
    monkeypatch.setattr(budgets, "_LEDGER", __import__("contextvars").ContextVar("t", default=None))
    budgets.begin_ledger()
    budgets.record_ai_call(budgets.ACTION_DEV, "glm-flash/glm-5.3-flash", 1.5, 0, attempt=1, issue=9)
    budgets.record_ai_call(budgets.ACTION_DEV, "glm-flash/glm-5.3-flash", 2.0, 1, attempt=2, issue=9)
    budgets.record_ai_call(budgets.ACTION_FIX, "glm-flash/glm-5.3-flash", 0.5, 0)
    summary = budgets.ledger_summary()
    # Lot 45 : le compteur de timeouts (code 124) s'ajoute aux métriques observables.
    assert set(summary) == {"calls", "retries", "failed", "timeouts", "total_sec", "by_action"}
    assert summary["calls"] == 3 and summary["failed"] == 1 and summary["retries"] == 1
    assert set(summary["by_action"]["dev"]) == {"calls", "failed", "timeouts", "total_sec", "models"}
    dump = json.dumps(summary)
    assert "cost" not in dump and "token" not in dump and "price" not in dump
    # Jusque dans la forme des données : le modèle AiCall n'a AUCUN champ de coût.
    assert not any("cost" in name or "token" in name for name in budgets.AiCall.__dataclass_fields__)


def test_le_registre_de_run_atterrit_dans_l_historique(config, monkeypatch):
    """Un run complet écrit son résumé de consommation (`ai`) dans l'historique —
    et ce résumé ne contient que du mesurable."""
    _clock(monkeypatch)
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)
    monkeypatch.setattr("opencode_pipeline.pipeline.GitLabClient", lambda *a, **k: gitlab)
    monkeypatch.setattr("opencode_pipeline.pipeline.TelegramClient", lambda *a, **k: telegram)
    monkeypatch.setattr("opencode_pipeline.pipeline._create_branches", lambda *a, **k: list(a[2]))
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", lambda *a, **k: (0, "ok"))
    result = run_pipeline(config, target_issue=9)
    record = history.read_records(config)[-1]
    assert record["run_id"] == result["run_id"]
    assert "ai" in record and record["ai"]["calls"] == 0   # _run_task_guarded dérivé : aucun appel réel consigné
    assert "cost" not in json.dumps(record["ai"])


# ---------------------------------------------------------------------------
# 8. Arrêt propre sans perte des logs
# ---------------------------------------------------------------------------

def test_arret_propre_sans_perte_des_logs(config, monkeypatch):
    """Dégradation fournisseur au milieu d'un run COMPLET : le run se termine
    normalement, l'historique est écrit (raison + logs + registre), le fichier de
    log IA existe sur disque et le récapitulatif part malgré tout."""
    config.provider_failures_stop = 1
    clock = _clock(monkeypatch)
    gitlab = FakeGitLab(issues=[
        {"iid": 9, "labels": ["status::todo", "repo::todo-backend"], "title": "A",
         "description": "## Prompt\nFais A.", "milestone": {"title": "sprint"}, "state": "opened",
         "author": {"username": "alice"}},
        {"iid": 10, "labels": ["status::todo", "repo::todo-frontend"], "title": "B",
         "description": "## Prompt\nFais B.", "milestone": {"title": "sprint"}, "state": "opened",
         "author": {"username": "alice"}},
    ])
    telegram = FakeTelegram()
    allocated: list[Path] = []
    import opencode_pipeline.run_logs as run_logs_module
    real_allocate = run_logs_module.allocate_log

    def tracking_allocate(log_dir, stem, **kwargs):
        path = real_allocate(log_dir, stem, **kwargs)
        allocated.append(path)
        return path

    monkeypatch.setattr("opencode_pipeline.pipeline.GitLabClient", lambda *a, **k: gitlab)
    monkeypatch.setattr("opencode_pipeline.pipeline.TelegramClient", lambda *a, **k: telegram)
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)
    monkeypatch.setattr("opencode_pipeline.pipeline._create_branches", lambda *a, **k: list(a[2]))
    monkeypatch.setattr(run_logs_module, "allocate_log", tracking_allocate)

    def fake_dev(repo_dir, *args, **kwargs):
        clock[0] += 1.0
        return 124, "[TIMEOUT] la tâche a dépassé le délai imparti"

    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", fake_dev)
    result = run_pipeline(config)   # ne lève JAMAIS : l'arrêt est propre
    assert result["outcome"] == "no_repos_to_test"   # tâche 1 échouée → aucun repo à tester
    record = history.read_records(config)[-1]
    assert record["stopped_reason"] == "provider_unavailable"
    assert record["logs"] == result["logs"] and record["logs"]   # le manifeste du run est préservé
    for entry in record["logs"]:
        assert (config.log_dir / entry["name"]).exists()   # chaque log déclaré existe sur disque
    assert allocated   # le log IA de la tâche démarrée a bien été créé
    assert "ai" in record   # le registre du run a été ouvert et archivé
    assert any("Fournisseur IA indisponible" in m for m in telegram.messages)
    assert any("Run terminé" in m for m in telegram.messages)   # le récapitulatif part quand même


# ---------------------------------------------------------------------------
# 9. Reprise d'une tâche avec budget déjà partiellement consommé
# ---------------------------------------------------------------------------

def _seed_runs(config, records: list[dict]) -> None:
    for record in records:
        history.append_record(config, record)


def test_reprise_budget_partiellement_consomme(config, monkeypatch):
    """1 tentative antérieure, plafond 2 : la reprise est AUTORISÉE (elle devient
    la tentative n°2) et se déroule normalement."""
    _seed_runs(config, [{"run_id": "r1", "outcome": "completed", "target_issue": 9}])
    config.resume_max_attempts = 2
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", lambda *a, **k: (0, "ok"))
    _, results = _run_tasks(config, gitlab, telegram, [_converted()], ["todo-backend"], "feat_x", resume=True)
    assert results[0]["success"] is True
    # Lot 71 : le label to_test n'est posé qu'après la publication — ici la
    # reprise réussie reste en in_progress (la transition to_test est testée
    # ailleurs, avec les résultats de publication).
    assert any(add == "status::in_progress" for _, add, _ in gitlab.statuses)
    assert not any(add == "status::error" for _, add, _ in gitlab.statuses)


def test_reprise_refusee_au_dela_du_budget(config, monkeypatch):
    """2 tentatives antérieures, plafond 2 : la reprise est REFUSÉE avant tout
    appel IA — status::error + note explicite, un humain doit arbitrer."""
    _seed_runs(config, [
        {"run_id": "r1", "outcome": "interrupted", "target_issue": 9},
        {"run_id": "r2", "outcome": "error", "issues": [9]},
    ])
    config.resume_max_attempts = 2
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)

    def _guard(*args, **kwargs):
        raise AssertionError("aucun appel IA : le budget de reprises est épuisé")

    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", _guard)
    _, results = _run_tasks(config, gitlab, telegram, [_converted()], ["todo-backend"], "feat_x", resume=True)
    assert results[0]["success"] is False
    assert any(add == "status::error" for _, add, _ in gitlab.statuses)
    note = next(body for _, body in gitlab.notes if "Budget de reprises épuisé" in body)
    assert "2 tentative(s) antérieure(s)" in note and "TASK_RESUME_MAX_ATTEMPTS=2" in note


def test_reprise_zero_plafond_interdit_toute_reprise(config, monkeypatch):
    """TASK_RESUME_MAX_ATTEMPTS=0 : même sans aucune tentative antérieure, la
    reprise est refusée (le mode --resume devient explicite côté opérateur)."""
    config.resume_max_attempts = 0
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("interdit")))
    _, results = _run_tasks(config, gitlab, telegram, [_converted()], ["todo-backend"], "feat_x", resume=True)
    assert results[0]["success"] is False
    assert any(add == "status::error" for _, add, _ in gitlab.statuses)


def test_mode_normal_n_consomme_pas_le_budget_de_reprises(config, monkeypatch):
    """Hors mode --resume, le comptage ne s'applique pas : une tâche déjà tentée
    deux fois peut être relancée normalement (label status::todo d'un humain)."""
    _seed_runs(config, [
        {"run_id": "r1", "outcome": "error", "target_issue": 9},
        {"run_id": "r2", "outcome": "error", "target_issue": 9},
    ])
    config.resume_max_attempts = 2
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", lambda *a, **k: (0, "ok"))
    _, results = _run_tasks(config, gitlab, telegram, [_converted()], ["todo-backend"], "feat_x")
    assert results[0]["success"] is True


# ---------------------------------------------------------------------------
# Budget du run (exécution globale)
# ---------------------------------------------------------------------------

def test_budget_du_run_arrete_entre_les_taches(config, monkeypatch):
    """RUN_BUDGET_TOTAL_SEC épuisé entre deux tâches : la suivante n'est PAS
    démarrée (reste status::todo), la raison remonte au run."""
    clock = _clock(monkeypatch)
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)

    def fake_dev(repo_dir, *args, **kwargs):
        clock[0] += 6.0
        return 0, "ok"

    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", fake_dev)
    stop: dict = {}
    batch = [_converted(9), _converted(10)]
    _, results = _run_tasks(config, gitlab, telegram, batch, ["todo-backend"], "feat_x",
                            run_deadline=clock[0] + 5.0, stop_out=stop)
    assert [r["success"] for r in results] == [True]
    assert stop["reason"] == "run_budget_exhausted" and stop["remaining_rows"] == [10]
    assert all(iid == 9 for iid, _, _ in gitlab.statuses)
    message = next(m for m in telegram.messages if "Budget du run épuisé" in m)
    assert "status::todo" in message


def test_budget_du_run_arrete_entre_les_repos(config, monkeypatch):
    """Échéance dépassée au moment de la phase tests/push : les repos restants ne
    sont ni testés ni poussés (statut run_budget_exhausted) et leurs tâches sont
    prévenues par une note explicite."""
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    descriptions = [{"row_number": 9, "repos": ["todo-backend"], "description": "t"},
                    {"row_number": 10, "repos": ["todo-frontend"], "description": "t"}]
    stop: dict = {}
    results = _test_commit_push(config, gitlab, telegram, ["todo-backend", "todo-frontend"], "feat_x",
                                descriptions, run_deadline=0.0, stop_out=stop)   # 0.0 = déjà dépassé
    assert [r["status"] for r in results] == ["run_budget_exhausted", "run_budget_exhausted"]
    assert stop["reason"] == "run_budget_exhausted"
    assert {iid for iid, _ in gitlab.notes} == {9, 10}
    note = gitlab.notes[0][1]
    assert "Budget du run épuisé" in note and "status::todo" in note


# ---------------------------------------------------------------------------
# Compteurs, registre, callback par tentative
# ---------------------------------------------------------------------------

def test_run_task_consigne_chaque_tentative(tmp_path, monkeypatch):
    """on_attempt : appelé après CHAQUE tentative technique (n, max_tries, code,
    durée mesurée, modèle réellement utilisé — lot 70) — les reprises techniques
    sont traçables une par une, avec LE modèle de la tentative."""
    calls: list[tuple[int, int, int, float, str]] = []
    responses = iter([1, 0])

    class FakeProc:
        def __init__(self, code):
            self.returncode = code
            self.stdout = "ok"
            self.stderr = ""

    def fake_run_ai(cmd, **kwargs):
        return FakeProc(next(responses))

    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", fake_run_ai)
    log = tmp_path / "task.log"
    code, output = run_task(tmp_path, "prompt", "m/1", 30, log, max_tries=2, retry_wait=0,
                            on_attempt=lambda n, m, c, d, mo: calls.append((n, m, c, d, mo)))
    assert code == 0
    assert [(n, m, c) for n, m, c, _, _ in calls] == [(1, 2, 1), (2, 2, 0)]
    assert all(d >= 0.0 for _, _, _, d, _ in calls)
    assert [modele for _, _, _, _, modele in calls] == ["m/1", "m/1"]   # lot 70 : le modèle de CHAQUE tentative
    assert "[RETRY]" in log.read_text(encoding="utf-8")   # le log garde la trace des deux essais


def test_correction_comptabilisee_dans_le_budget(config, tmp_path, monkeypatch):
    """Une correction réussie est comptabilisée : corrections_used, durée réelle
    dans le budget de tâche, entrée `fix` dans le registre du run."""
    clock = _clock(monkeypatch, start=10.0)
    monkeypatch.setattr(budgets, "_LEDGER", __import__("contextvars").ContextVar("t2", default=None))
    budgets.begin_ledger()
    budget = budgets.TaskBudget.from_config(config, 9)
    budget.started = clock[0]
    repo = tmp_path / "repo-node"
    repo.mkdir()
    calls = {"tests": 0}

    def fake_tests(repo_dir, repo_type, timeout):
        calls["tests"] += 1
        return CmdResult(0, "ok", "") if calls["tests"] > 1 else CmdResult(1, "", "AssertionError: boom")

    def fake_fix(*args, **kwargs):
        clock[0] += 5.0
        return 0, "corrigé"

    monkeypatch.setattr("opencode_pipeline.pipeline.run_tests", fake_tests)
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", fake_fix)
    monkeypatch.setattr("opencode_pipeline.pipeline.snapshot_tree", lambda *a, **k: None)
    out = _test_with_autocorrect(config, "todo-backend", repo, "node", task_budgets=[budget])
    assert out.result.ok and out.attempts == 1
    assert budget.corrections_used == 1 and budget.ai_calls == 1 and budget.ai_seconds == 5.0
    summary = budgets.ledger_summary()
    assert summary["by_action"]["fix"]["calls"] == 1
    assert summary["by_action"]["fix"]["models"] == ["glm-flash/glm-5.3-flash"]


def test_ledger_borne_mais_agregat_complet(monkeypatch):
    """Au-delà de la cap, les entrées individuelles cessent mais l'agrégat reste
    exact : le registre ne peut pas gonfler l'historique indéfiniment."""
    monkeypatch.setattr(budgets, "_LEDGER", __import__("contextvars").ContextVar("t3", default=None))
    budgets.begin_ledger()
    monkeypatch.setattr(budgets, "_MAX_LEDGER_CALLS", 3)
    for i in range(5):
        budgets.record_ai_call(budgets.ACTION_DEV, "m/1", 1.0, 0 if i < 4 else 1)
    summary = budgets.ledger_summary()
    assert summary["calls"] == 3 and summary["truncated"] is True
    assert summary["by_action"]["dev"]["calls"] == 3


# ---------------------------------------------------------------------------
# Unitaires : détection de stérilité, classification fournisseur, historique
# ---------------------------------------------------------------------------

def test_stale_correction_verdict_unitaire():
    # Arbre inchangé → diff_unchanged, même si l'erreur diffère (aucun fichier modifié).
    verdict = budgets.stale_correction_verdict([], "err2", "treeA", "treeA")
    assert verdict == budgets.STOP_DIFF_UNCHANGED
    # (erreur, arbre) déjà vu → repetition.
    verdict = budgets.stale_correction_verdict([("err1", "treeA")], "err1", "treeA", "treeA")
    assert verdict == budgets.STOP_DIFF_UNCHANGED   # le diff inchangé prime (plus précis)
    verdict = budgets.stale_correction_verdict([("err1", "treeA")], "err1", "treeB", "treeA")
    assert verdict == budgets.STOP_REPETITION       # retour à l'état initial avec la même erreur
    # Données manquantes ou état nouveau : on ne conclut RIEN.
    assert budgets.stale_correction_verdict([("err1", "treeA")], "err1", None, None) is None
    assert budgets.stale_correction_verdict([("err1", "treeA")], "err9", "treeB", "treeC") is None


@pytest.mark.parametrize("exit_code,text,expected", [
    (124, "", True),                                   # timeout local
    (EXIT_UPSTREAM_AUTH, "", True),                    # auth amont de la passerelle
    (1, "Error: status 429 — too many requests", True),
    (1, "Error: status 502 Bad Gateway", True),
    (1, "UnknownError: Unexpected server error", True),
    (1, "Error: status 401 unauthorized — invalid api key", False),   # config fausse
    (1, "Error: model not found: glm-99", False),
    (1, "AssertionError: expected 2 to equal 3", False),
    (0, "", False),                                    # succès
])
def test_classify_provider_failure(exit_code, text, expected):
    assert classify_provider_failure(exit_code, text) is expected


def test_count_runs_for_issue(config):
    _seed_runs(config, [
        {"run_id": "r1", "outcome": "completed", "target_issue": 9},
        {"run_id": "r2", "outcome": "interrupted", "issues": [9, 10]},
        {"run_id": "r3", "outcome": "completed", "target_issue": 10},
        {"run_id": "r4", "outcome": "completed", "target_issue": 11},
    ])
    assert history.count_runs_for_issue(config, 9) == 2
    assert history.count_runs_for_issue(config, 10) == 2
    assert history.count_runs_for_issue(config, 99) == 0


def test_autocorrect_outcome_compatible_positionnel():
    """Les constructions positionnelles historiques (2 à 5 arguments) restent
    valides : stop_reason est un champ ADDITIF avec défaut."""
    ok = CmdResult(0, "ok", "")
    assert AutocorrectOutcome(ok, 0).stop_reason is None
    assert AutocorrectOutcome(ok, 2, (), None, None).stop_reason is None
    outcome = AutocorrectOutcome(CmdResult(1, "", "x"), 2, (), None, None, budgets.STOP_REPETITION)
    assert outcome.stop_reason == budgets.STOP_REPETITION


def test_task_budget_compteurs_unitaires(config, monkeypatch):
    clock = _clock(monkeypatch, start=0.0)
    config.task_budget_total_sec = 100
    config.opencode_max_tries = 2
    budget = budgets.TaskBudget.from_config(config, 9)
    budget.started = 0.0
    budget.record_call(30.0)                          # 1er appel dev
    budget.record_call(20.0, technical_retry=True)    # reprise technique
    budget.record_call(10.0, correction=True)         # correction
    assert budget.ai_calls == 3 and budget.technical_retries_used == 1 and budget.corrections_used == 1
    assert budget.ai_seconds == 60.0
    assert not budget.exhausted()
    clock[0] = 100.0
    assert budget.exhausted()
    reason = budget.exhausted_reason()
    assert "100s >= 100s" in reason and "1 correction(s)" in reason and "1 reprise(s) technique(s)" in reason
    summary = budget.summary()
    assert summary["row"] == 9 and summary["corrections_used"] == 1 and summary["total_sec"] == 100.0
