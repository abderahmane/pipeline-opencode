"""Tests du lot 45 — observabilité et amélioration du viewer.

Couverture demandée par le lot (côté Python) :
- corrélation : `attempt_id` + phases horodatées (horodatages RÉELS) consignés
  dans l'historique pour un run réussi COMME pour un run interrompu ;
- masquage : un secret de l'environnement qui fuirait dans un message d'erreur
  ou dans le détail d'une phase est remplacé avant l'écriture en historique ;
- garde de taille : les phases sont sacrifiées AVANT l'enregistrement entier ;
- timeouts : le registre IA distingue le code 124 (délai local) des autres échecs ;
- compatibilité : les anciens enregistrements (sans les nouveaux champs) restent
  lisibles par les fonctions existantes.

Le viewer lui-même est couvert par tests/test_viewer_observabilite.cjs (Node).
"""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from opencode_pipeline import budgets, history, run_state
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.pipeline import AutocorrectOutcome, _record_history, run_pipeline

OK = CmdResult(0, "", "")


# ---------------------------------------------------------------------------
# Outils (mêmes conventions que test_lot41)
# ---------------------------------------------------------------------------

def _issue(iid=9, repo="todo-backend"):
    return {
        "iid": iid,
        "labels": ["status::todo", f"repo::{repo}"],
        "description": "## Description\nAjouter un truc\n\n## Prompt\nFais le truc",
        "title": "Ajouter un truc",
        "milestone": None,
        "state": "opened",
    }


class FakeGitLab:
    def __init__(self, issues=None):
        self.issues = issues or []
        self.branches = {}
        self.statuses: list[tuple] = []
        self.notes: list[tuple] = []
        self.mrs: list[dict] = []

    def list_todo_issues(self, project):
        return self.issues

    def get_issue(self, project, iid):
        return None

    def list_issues_by_label(self, project, label, updated_before=None):
        return []

    def list_label_events(self, project, iid):
        return []

    def list_system_notes(self, project, iid):
        return []

    def current_username(self):
        return "pipeline-bot"

    def set_status(self, project, iid, add_label, remove_labels):
        self.statuses.append((iid, add_label, list(remove_labels)))

    def set_status_confirmed(self, project, iid, add_label, remove_labels, expected_text_fingerprint=None):
        self.set_status(project, iid, add_label, remove_labels)

    def post_note(self, project, iid, body):
        self.notes.append((iid, body))

    def create_merge_request(self, project, source_branch, target_branch, title, description, draft):
        mr = {"web_url": f"https://gitlab.example/{project}/-/merge_requests/{len(self.mrs) + 1}",
              "iid": len(self.mrs) + 1}
        self.mrs.append(mr)
        return mr

    def branch_exists(self, project, branch):
        return self.branches.get((project, branch))


class FakeTelegram:
    def __init__(self):
        self.messages: list[str] = []
        self.suppressed_count = 0

    def send_message(self, chat_id, text, parse_mode="Markdown", bypass_rate_limit=False):
        self.messages.append(text)
        return True


def _run(config, gitlab, telegram, *, target_issue=None, resume=False, run_task=(0, "ok"),
         tests=None, commit=OK):
    # Lot 83 (B008) : le défaut CmdResult(...) est construit ICI (appel de
    # fonction interdit dans les défauts d'argument — évaluation unique partagée).
    if tests is None:
        tests = (CmdResult(0, "tests ok", ""), 0)
    with patch("opencode_pipeline.pipeline.GitLabClient", return_value=gitlab), \
         patch("opencode_pipeline.pipeline.TelegramClient", return_value=telegram), \
         patch("opencode_pipeline.pipeline.generate_local_branch_name", return_value="feat_x_1"), \
         patch("opencode_pipeline.pipeline.create_or_checkout_branch", return_value=OK), \
         patch("opencode_pipeline.pipeline.run_task",
               **({"side_effect": run_task} if isinstance(run_task, BaseException)
                  else {"return_value": run_task})), \
         patch("opencode_pipeline.pipeline._test_with_autocorrect", return_value=AutocorrectOutcome(*tests)), \
         patch("opencode_pipeline.pipeline.has_changes", return_value=True), \
         patch("opencode_pipeline.pipeline.excluded_untracked_files", return_value=[]), \
         patch("opencode_pipeline.pipeline.commit_and_push",
               **({"side_effect": commit} if isinstance(commit, BaseException) else {"return_value": commit})):
        return run_pipeline(config, target_issue=target_issue, resume=resume)


def _last_record(config):
    records = history.read_records(config)
    assert records, "aucun enregistrement d'historique"
    return records[-1]


# ---------------------------------------------------------------------------
# run_state : finish() retourne l'état, phases_snapshot() lecture seule
# ---------------------------------------------------------------------------

def test_finish_retourne_l_etat_avec_attempt_id_et_phases(config):
    run_state.begin(config, run_id="abc123def456", target_issue=9, attempt_no=2)
    run_state.mark(config, run_state.PHASE_TASKS_SELECTED, issues=[9])
    run_state.mark(config, run_state.PHASE_AGENT_STARTED, issue=9)
    returned = run_state.finish(config)
    assert isinstance(returned, dict)
    assert returned["run_id"] == "abc123def456"
    assert re.fullmatch(r"[0-9a-f]{12}", returned["attempt_id"] or "")
    assert returned["attempt_no"] == 2
    phases = [p["phase"] for p in returned["phases"]]
    assert phases == ["started", "tasks_selected", "agent_started"]
    assert returned["issues"] == [9]
    # Le fichier disparaît toujours et le contexte est fermé (marks suivants no-op).
    assert not config.run_state_file.exists()
    run_state.mark(config, run_state.PHASE_BRANCHES_READY)
    assert not config.run_state_file.exists()
    assert run_state.state_snapshot() is None


def test_finish_hors_d_un_run_retourne_none(config):
    assert run_state.finish(config) is None
    assert run_state.state_snapshot() is None


def test_state_snapshot_est_une_copie_defensive(config):
    run_state.begin(config, run_id="r1", target_issue=None, attempt_no=1)
    run_state.mark(config, run_state.PHASE_TASKS_SELECTED, issues=[9])
    snapshot = run_state.state_snapshot()
    assert snapshot is not None
    assert re.fullmatch(r"[0-9a-f]{12}", snapshot["attempt_id"] or "")
    assert len(snapshot["phases"]) == 2
    snapshot["phases"].clear()
    snapshot["phases"].append({"phase": "piqué"})
    again = run_state.state_snapshot()
    assert again is not None and len(again["phases"]) == 2
    assert all(p["phase"] in ("started", "tasks_selected") for p in again["phases"])


def test_state_snapshot_sur_run_interrompu_contient_le_marqueur(config):
    run_state.begin(config, run_id="r1", target_issue=9, attempt_no=1)
    run_state.mark(config, run_state.PHASE_AGENT_STARTED, issue=9)
    run_state.mark_interrupted(config, "trop tard")
    snapshot = run_state.state_snapshot()
    assert snapshot is not None
    assert snapshot["phases"][-1]["phase"] == run_state.PHASE_INTERRUPTED
    assert snapshot["phases"][-1]["detail"] == "trop tard"
    # Le fichier reste présent (preuve de run tué), le contexte reste ouvert.
    assert config.run_state_file.exists()


# ---------------------------------------------------------------------------
# Historique : corrélation (attempt_id + phases horodatées)
# ---------------------------------------------------------------------------

def test_run_reussi_consigne_attempt_id_et_phases_horodatees(config):
    outcome = _run(config, FakeGitLab([_issue()]), FakeTelegram(), target_issue=9)
    assert outcome["outcome"] == "completed"
    record = _last_record(config)
    assert record["outcome"] == "completed"
    assert re.fullmatch(r"[0-9a-f]{12}", record["attempt_id"] or "")
    phases = record["phases"]
    names = [p["phase"] for p in phases]
    assert names[0] == "started"
    assert "tasks_selected" in names and "mr_created" in names
    for entry in phases:
        parsed = datetime.fromisoformat(entry["at"])
        assert parsed.tzinfo is not None
        assert set(entry) <= {"phase", "at", "issue", "repo", "detail"}
    stamps = [datetime.fromisoformat(p["at"]) for p in phases]
    assert stamps == sorted(stamps), "les horodatages réels doivent être non décroissants"
    mr_created = [p for p in phases if p["phase"] == "mr_created"]
    assert mr_created[0]["repo"] == "todo-backend"


def test_run_interrompu_consigne_les_phases_et_le_marqueur(config):
    # Comme dans le lot 41 : KeyboardInterrupt traverse les filets par tâche et
    # atteint le cycle de vie du run (mark_interrupted, puis relance).
    with pytest.raises(KeyboardInterrupt):
        _run(config, FakeGitLab([_issue()]), FakeTelegram(), target_issue=9,
             run_task=KeyboardInterrupt())
    record = _last_record(config)
    assert record["outcome"] == "error"
    assert "interrompu (KeyboardInterrupt" in record["error"]
    phases = record["phases"]
    assert phases[-1]["phase"] == run_state.PHASE_INTERRUPTED
    assert "KeyboardInterrupt" in (phases[-1].get("detail") or "")
    # L'identifiant de tentative est là aussi (le contexte était vivant).
    assert re.fullmatch(r"[0-9a-f]{12}", record["attempt_id"] or "")


def test_secret_dans_les_messages_d_erreur_est_masque(config, monkeypatch):
    # Une valeur secrète de l'environnement qui fuirait dans le champ `error` de
    # l'historique ou dans le détail d'une phase est remplacée avant l'écriture.
    secret = "sv-cle-configuree-123456"
    monkeypatch.setenv("PIPELINE_TEST_SECRET", secret)
    started = datetime.now(UTC)
    state_record = {"attempt_id": "f" * 12,
                    "phases": [{"phase": run_state.PHASE_INTERRUPTED, "at": started.isoformat(),
                                "issue": None, "repo": None,
                                "detail": f"interrompu pendant le push avec {secret}"}]}
    _record_history(config, started, 1.0, 9,
                    {"outcome": "error", "branch_name": None, "tasks_total": 0, "tasks_ok": 0,
                     "tasks_ko": 0, "repo_results": [], "error": f"git a échoué : {secret}"},
                    state_record=state_record)
    record = _last_record(config)
    assert secret not in record["error"] and "***" in record["error"]
    detail = record["phases"][-1]["detail"]
    assert secret not in detail and "***" in detail
    assert re.fullmatch(r"[0-9a-f]{12}", record["attempt_id"] or "")


def test_run_sans_etat_durable_n_ecrit_pas_les_nouveaux_champs(config, monkeypatch):
    # Si l'état de run n'a pas pu être ouvert (disque, etc.), l'historique reste
    # écrit SANS attempt_id ni phases : jamais bloquant, jamais de fausses données.
    monkeypatch.setattr(run_state, "_save", lambda state: False)
    run_state._CURRENT.set(None)   # le run précédent a pu laisser un contexte ouvert
    outcome = _run(config, FakeGitLab([_issue()]), FakeTelegram(), target_issue=9)
    assert outcome["outcome"] == "completed"
    record = _last_record(config)
    assert "attempt_id" not in record and "phases" not in record


# ---------------------------------------------------------------------------
# Historique : garde de taille — les phases partent avant l'enregistrement
# ---------------------------------------------------------------------------

def test_garde_de_taille_les_phases_sont_sacrifiees_pas_l_enregistrement(config):
    started = datetime.now(UTC)
    outcome = {"outcome": "completed", "branch_name": "feat_x_1", "tasks_total": 1,
               "tasks_ok": 1, "tasks_ko": 0, "repo_results": [], "error": None}
    state_record = {
        "attempt_id": "a" * 12,
        "phases": [{"phase": f"p{i}", "at": started.isoformat(), "issue": None,
                    "repo": None, "detail": "x" * 1500} for i in range(20)],
    }
    # Plafond calibré : l'enregistrement SANS phases passe, AVEC phases dépasse.
    probe = {"run_id": "probe", "started_at": started.isoformat()}
    base_bytes = len((json.dumps(probe, ensure_ascii=False) + "\n").encode("utf-8"))
    with_phases = dict(probe, phases=state_record["phases"])
    with_phases_bytes = len((json.dumps(with_phases, ensure_ascii=False) + "\n").encode("utf-8"))
    config.history_record_max_bytes = base_bytes + (with_phases_bytes - base_bytes) // 2

    _record_history(config, started, 1.0, None, outcome, state_record=state_record)
    record = _last_record(config)
    assert record["run_id"] != "probe"
    assert "phases" not in record, "les phases trop lourdes doivent être retirées"
    assert record["attempt_id"] == "a" * 12, "l'attempt_id (minuscule) reste"
    assert record["outcome"] == "completed"

    # Et avec un plafond confortable, les phases sont bien là.
    config.history_record_max_bytes = 1024 * 1024
    _record_history(config, started, 1.0, None, outcome, state_record=state_record)
    record = _last_record(config)
    assert len(record["phases"]) == 20


def test_garde_de_taille_borne_defensive_sur_phases_dereglees(config):
    # Un fichier d'état trafiqué (phases au-delà de la borne) ne gonfle pas
    # l'historique : la borne défensive de run_state est réappliquée.
    started = datetime.now(UTC)
    state_record = {"attempt_id": "b" * 12,
                    "phases": [{"phase": f"p{i}", "at": started.isoformat(), "issue": None,
                                "repo": None, "detail": None} for i in range(500)]}
    config.history_record_max_bytes = 1024 * 1024
    _record_history(config, started, 1.0, None, {},
                    state_record=state_record)
    record = _last_record(config)
    assert len(record["phases"]) == run_state.MAX_PHASES


# ---------------------------------------------------------------------------
# Registre IA : timeouts distingués des autres échecs
# ---------------------------------------------------------------------------

def test_timeouts_comptes_separement_des_autres_echecs(monkeypatch):
    monkeypatch.setattr(budgets, "_LEDGER", __import__("contextvars").ContextVar("t", default=None))
    budgets.begin_ledger()
    budgets.record_ai_call(budgets.ACTION_DEV, "glm-flash/glm-5.3-flash", 10.0, 0)
    budgets.record_ai_call(budgets.ACTION_DEV, "glm-flash/glm-5.3-flash", 30.0, budgets.TIMEOUT_EXIT_CODE)
    budgets.record_ai_call(budgets.ACTION_DEV, "glm-flash/glm-5.3-flash", 30.0, budgets.TIMEOUT_EXIT_CODE)
    budgets.record_ai_call(budgets.ACTION_FIX, "glm-flash/glm-5.3-flash", 2.0, 1)
    summary = budgets.ledger_summary()
    assert summary["timeouts"] == 2
    assert summary["failed"] == 3                      # un timeout EST un échec aussi
    assert summary["by_action"]["dev"]["timeouts"] == 2
    assert summary["by_action"]["dev"]["failed"] == 2
    assert summary["by_action"]["fix"]["timeouts"] == 0
    assert summary["by_action"]["fix"]["failed"] == 1
    assert budgets.TIMEOUT_EXIT_CODE == 124            # convention opencode_runner


def test_timeout_consigne_dans_l_historique_du_run(config, monkeypatch):
    monkeypatch.setattr(budgets, "_LEDGER", __import__("contextvars").ContextVar("t", default=None))
    outcome = _run(config, FakeGitLab([_issue()]), FakeTelegram(), target_issue=9)
    budgets.begin_ledger()
    budgets.record_ai_call(budgets.ACTION_DEV, "glm-flash/glm-5.3-flash", 5.0, budgets.TIMEOUT_EXIT_CODE)
    started = datetime.now(UTC)
    _record_history(config, started, 1.0, 9, outcome, state_record=None)
    record = _last_record(config)
    assert record["ai"]["timeouts"] == 1
    assert record["ai"]["by_action"]["dev"]["timeouts"] == 1


# ---------------------------------------------------------------------------
# Compatibilité : les anciens enregistrements restent lisibles
# ---------------------------------------------------------------------------

def test_anciens_enregistrements_sans_nouveaux_champs_restant_lisibles(config):
    old_rows = [
        {"run_id": "ancien1", "started_at": "2025-01-01T10:00:00+00:00", "finished_at": "2025-01-01T10:01:00+00:00",
         "duration_sec": 60.0, "dry_run": False, "target_issue": 3, "outcome": "completed",
         "branch_name": "feat_1", "tasks_total": 1, "tasks_ok": 1, "tasks_ko": 0,
         "repo_results": [{"repo_name": "todo-backend", "status": "mr_created", "mr_url": None}],
         "error": None, "logs": []},
        {"run_id": "ancien2", "started_at": "2025-01-02T10:00:00+00:00", "finished_at": "2025-01-02T10:02:00+00:00",
         "duration_sec": 120.0, "dry_run": False, "target_issue": 4, "outcome": "error",
         "branch_name": None, "tasks_total": 1, "tasks_ok": 0, "tasks_ko": 1,
         "repo_results": [{"repo_name": "todo-backend", "status": "tests_failed", "mr_url": None}],
         "error": "tests en échec", "logs": []},
    ]
    config.history_file.parent.mkdir(parents=True, exist_ok=True)
    config.history_file.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in old_rows) + "\n", encoding="utf-8")
    records = history.read_records(config)
    assert [r["run_id"] for r in records] == ["ancien1", "ancien2"]
    stats = history.compute_stats(records)
    assert stats["total_runs"] == 2 and stats["total_mr_created"] == 1
    # Et un nouveau run s'ajoute proprement à la suite, sans réécrire les anciens.
    _run(config, FakeGitLab([_issue(iid=5)]), FakeTelegram(), target_issue=5)
    records = history.read_records(config)
    assert [r["run_id"] for r in records][:2] == ["ancien1", "ancien2"]
    assert records[-1]["attempt_id"]


def test_lignes_tronquees_ou_malformees_ignorees(config):
    rows = json.dumps({"run_id": "bon", "outcome": "completed"}) + "\n"
    tronquee = json.dumps({"run_id": "coupe", "outcome": "com"})[:20] + "\n"   # JSON coupé
    binaire = "{\x00\xff pas du json\n"
    config.history_file.parent.mkdir(parents=True, exist_ok=True)
    config.history_file.write_text(rows + tronquee + binaire, encoding="utf-8")
    records = history.read_records(config)
    assert [r["run_id"] for r in records] == ["bon"]


# ---------------------------------------------------------------------------
# Divers : la chaîne complète reste bornée et best-effort
# ---------------------------------------------------------------------------

def test_phases_defectueuses_ne_cassent_jamais_l_historique(config):
    # Fichier d'état trafiqué, deux défauts distincts :
    # 1) entrées non dict → filtrées, les entrées valides restent ;
    started = datetime.now(UTC)
    state_record = {"attempt_id": "d" * 12,
                    "phases": [{"phase": "started", "at": started.isoformat()},
                               "une chaîne au lieu d'une entrée",
                               None,
                               {"phase": "espion", "at": started.isoformat()}]}
    config.history_record_max_bytes = 1024 * 1024
    _record_history(config, started, 1.0, None, {"outcome": "completed"}, state_record=state_record)
    record = _last_record(config)
    assert [p["phase"] for p in record["phases"]] == ["started", "espion"]
    assert record["attempt_id"] == "d" * 12

    # 2) contenu non sérialisable → la garde de taille retire les phases et
    #    l'enregistrement part quand même (best-effort, jamais bloquant).
    state_record = {"attempt_id": "e" * 12,
                    "phases": [{"phase": "started", "at": started.isoformat(), "object": object()}]}
    _record_history(config, started, 1.0, None, {"outcome": "completed"}, state_record=state_record)
    record = _last_record(config)
    assert "phases" not in record
    assert record["attempt_id"] == "e" * 12
    assert record["outcome"] == "completed"
