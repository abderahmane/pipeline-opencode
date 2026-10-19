"""Tests du lot 41 — état durable du run et reprise après interruption.

Couverture demandée par le lot :
- écriture atomique de l'état (lecteur = ancien contenu complet ou nouveau, jamais un mélange) ;
- interruption simulée APRÈS chaque étape importante (sélection, IA, tests, commit/push,
  MR, mise à jour de statut) : le fichier d'état décrit la dernière étape confirmée ;
- reprise après arrêt brutal : archivage `outcome="interrupted"`, historique préservé ;
- reprise d'une tâche déjà terminée, deux tentatives simultanées, état tronqué/malformé,
  historique incomplet, verrou périmé, divergence locale/GitLab (réconciliation).
"""
from __future__ import annotations

import json
import os
import time
from unittest.mock import patch

import pytest

from opencode_pipeline import history, run_state
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.lock import acquire_lock, release_lock
from opencode_pipeline.pipeline import (
    AutocorrectOutcome,
    run_pipeline,
)

OK = CmdResult(0, "", "")


# ---------------------------------------------------------------------------
# Outils
# ---------------------------------------------------------------------------

def _issue(iid=9, repo="todo-backend"):
    """Issue GitLab brute (format structuré), comme la fixture sample_issue."""
    return {
        "iid": iid,
        "labels": ["status::todo", f"repo::{repo}"],
        "description": "## Description\nAjouter un truc\n\n## Prompt\nFais le truc",
        "title": "Ajouter un truc",
        "milestone": None,
        "state": "opened",
    }


class FakeGitLab:
    """Enregistre les appels au lieu de contacter GitLab (avec branch_exists, lot 41)."""

    def __init__(self, issues=None, branches=None, orphans=None, mr_error=None, statuses_error=None):
        self.issues = issues or []
        self.branches = branches if branches is not None else {}  # (project, branch) -> True/False/None
        self.orphans = orphans or []
        self.mr_error = mr_error
        self.statuses_error = statuses_error
        self.statuses: list[tuple] = []
        self.notes: list[tuple] = []
        self.mrs: list[dict] = []
        self.branch_checks: list[tuple] = []

    def list_todo_issues(self, project):
        return self.issues

    def get_issue(self, project, iid):
        return None

    def list_issues_by_label(self, project, label, updated_before=None):
        return self.orphans

    def list_label_events(self, project, iid):
        return []

    def list_system_notes(self, project, iid):
        return []

    def current_username(self):
        return "pipeline-bot"

    def set_status(self, project, iid, add_label, remove_labels):
        self.statuses.append((iid, add_label, list(remove_labels)))

    def set_status_confirmed(self, project, iid, add_label, remove_labels, expected_text_fingerprint=None):
        if self.statuses_error is not None:
            raise self.statuses_error
        self.set_status(project, iid, add_label, remove_labels)

    def post_note(self, project, iid, body):
        self.notes.append((iid, body))

    def create_merge_request(self, project, source_branch, target_branch, title, description, draft):
        if self.mr_error is not None:
            raise self.mr_error
        mr = {"web_url": f"https://gitlab.example/{project}/-/merge_requests/{len(self.mrs) + 1}", "iid": len(self.mrs) + 1}
        self.mrs.append(mr)
        return mr

    def branch_exists(self, project, branch):
        self.branch_checks.append((project, branch))
        return self.branches.get((project, branch))

    def statuses_of(self, iid):
        return [s[1] for s in self.statuses if s[0] == iid]


class FakeTelegram:
    def __init__(self):
        self.messages: list[str] = []
        self.suppressed_count = 0

    def send_message(self, chat_id, text, parse_mode="Markdown", bypass_rate_limit=False):
        self.messages.append(text)
        return True


def _run(config, gitlab, telegram, *, target_issue=None, resume=False, run_task=(0, "ok"),
         tests=None, commit=OK, branch=OK,
         mr_error=None, statuses_error=None):
    """Lance run_pipeline avec clients simulés et étapes distantes patchées.
    `statuses_error` : exception levée par set_status_confirmed (mise à jour de statut).
    Lot 83 (B008) : le défaut CmdResult(...) est construit ICI (appel de fonction
    interdit dans les défauts d'argument — évaluation unique partagée)."""
    if tests is None:
        tests = (CmdResult(0, "tests ok", ""), 0)
    with patch("opencode_pipeline.pipeline.GitLabClient", return_value=gitlab), \
         patch("opencode_pipeline.pipeline.TelegramClient", return_value=telegram), \
         patch("opencode_pipeline.pipeline.generate_local_branch_name", return_value="feat_x_1"), \
         patch("opencode_pipeline.pipeline.create_or_checkout_branch",
               **({"side_effect": branch} if isinstance(branch, BaseException) else {"return_value": branch})), \
         patch("opencode_pipeline.pipeline.run_task",
               **({"side_effect": run_task} if isinstance(run_task, BaseException)
                  else {"return_value": run_task})), \
         patch("opencode_pipeline.pipeline._test_with_autocorrect", return_value=AutocorrectOutcome(*tests)), \
         patch("opencode_pipeline.pipeline.has_changes", return_value=True), \
         patch("opencode_pipeline.pipeline.excluded_untracked_files", return_value=[]), \
         patch("opencode_pipeline.pipeline.commit_and_push",
               **({"side_effect": commit} if isinstance(commit, BaseException) else {"return_value": commit})):
        gitlab.mr_error = mr_error
        gitlab.statuses_error = statuses_error
        return run_pipeline(config, target_issue=target_issue, resume=resume)


def _phases(config):
    data = json.loads(config.run_state_file.read_text(encoding="utf-8"))
    return [p["phase"] for p in data["phases"]]


def _craft_state(config, record):
    config.run_state_file.parent.mkdir(parents=True, exist_ok=True)
    run_state._write_atomic(config.run_state_file, json.dumps(record, ensure_ascii=False))


def _interrupted_records(config):
    return [r for r in history.read_records(config) if r.get("outcome") == "interrupted"]


# ---------------------------------------------------------------------------
# Écriture et cycle de vie de l'état (unitaire)
# ---------------------------------------------------------------------------

def test_begin_writes_state_file_with_started_phase(config):
    run_state.begin(config, run_id="abc123", target_issue=9, attempt_no=1)
    data = json.loads(config.run_state_file.read_text(encoding="utf-8"))
    assert data["schema"] == run_state.SCHEMA
    assert data["run_id"] == "abc123"
    assert data["target_issue"] == 9
    assert data["attempt_no"] == 1
    assert data["attempt_id"] != ""          # identifiant distinct de la tentative
    assert data["phases"][-1]["phase"] == run_state.PHASE_STARTED
    assert data["outcome"] is None
    mode = config.run_state_file.stat().st_mode & 0o777
    assert mode == 0o600                     # même durcissement que les autres fichiers d'état


def test_mark_records_phases_context_and_branch(config):
    run_state.begin(config, run_id="r1", target_issue=None, attempt_no=1)
    run_state.mark(config, run_state.PHASE_TASKS_SELECTED, issues=[9, 10])
    run_state.mark(config, run_state.PHASE_BRANCHES_READY, branch="feat_x_1", detail="repos=todo-backend")
    run_state.mark(config, run_state.PHASE_AGENT_STARTED, issue=9)
    run_state.mark(config, run_state.PHASE_PUSH_ATTEMPTED, repo="todo-backend", detail="issues=9")
    data = json.loads(config.run_state_file.read_text(encoding="utf-8"))
    phases = [p["phase"] for p in data["phases"]]
    assert phases == ["started", "tasks_selected", "branches_ready", "agent_started", "push_attempted"]
    assert data["issues"] == [9, 10]
    assert data["branch_name"] == "feat_x_1"
    assert data["phases"][-1]["repo"] == "todo-backend"
    assert data["phases"][-1]["detail"] == "issues=9"


def test_mark_outside_a_run_is_a_noop(config):
    run_state.mark(config, run_state.PHASE_TASKS_SELECTED, issues=[9])
    assert not config.run_state_file.exists()


def test_finish_removes_the_file(config):
    run_state.begin(config, run_id="r1", target_issue=None, attempt_no=1)
    assert config.run_state_file.exists()
    run_state.finish(config)
    assert not config.run_state_file.exists()
    run_state.mark(config, run_state.PHASE_TASKS_SELECTED, issues=[9])  # plus de contexte : no-op
    assert not config.run_state_file.exists()


def test_mark_interrupted_keeps_the_file_with_outcome(config):
    run_state.begin(config, run_id="r1", target_issue=9, attempt_no=1)
    run_state.mark(config, run_state.PHASE_AGENT_STARTED, issue=9)
    run_state.mark_interrupted(config, "interrompu (KeyboardInterrupt )")
    assert config.run_state_file.exists()    # CONSERVÉ : le run suivant l'archivera
    data = json.loads(config.run_state_file.read_text(encoding="utf-8"))
    assert data["outcome"] == "interrupted"
    assert data["phases"][-1]["phase"] == run_state.PHASE_INTERRUPTED
    assert data["phases"][-2]["phase"] == run_state.PHASE_AGENT_STARTED


def test_write_failure_leaves_no_context_and_no_file(config, monkeypatch):
    def boom(path, text):
        raise OSError("disque plein")
    monkeypatch.setattr(run_state, "_write_atomic", boom)
    run_state.begin(config, run_id="r1", target_issue=None, attempt_no=1)
    run_state.mark(config, run_state.PHASE_TASKS_SELECTED, issues=[9])   # ne lève pas
    assert not config.run_state_file.exists()


def test_replace_failure_keeps_previous_complete_state(config, monkeypatch):
    run_state.begin(config, run_id="r1", target_issue=None, attempt_no=1)
    before = config.run_state_file.read_text(encoding="utf-8")
    real_replace = os.replace

    def boom(src, dst):
        raise OSError("replace interrompu")
    monkeypatch.setattr(run_state.os, "replace", boom)
    run_state.mark(config, run_state.PHASE_TASKS_SELECTED, issues=[9])   # échec best-effort
    monkeypatch.setattr(run_state.os, "replace", real_replace)
    assert config.run_state_file.read_text(encoding="utf-8") == before   # ancien contenu INTACT
    leftovers = [p for p in config.run_state_file.parent.iterdir() if p.name.startswith(".run-state-")]
    assert leftovers == []                                               # aucun temporaire abandonné


def test_symlink_on_state_file_is_replaced_not_followed(config):
    target = config.data_dir / "cible-exterieure.txt"
    target.write_text("contenu précieux", encoding="utf-8")
    config.run_state_file.unlink(missing_ok=True)
    os.symlink(target, config.run_state_file)
    run_state.begin(config, run_id="r1", target_issue=None, attempt_no=1)
    run_state.mark(config, run_state.PHASE_TASKS_SELECTED, issues=[9])
    assert config.run_state_file.is_symlink() is False                   # le lien a été remplacé
    assert target.read_text(encoding="utf-8") == "contenu précieux"      # la cible est intacte
    assert config.run_state_file.resolve() != target.resolve()


def test_next_attempt_no_counts_previous_interrupted_records(config):
    history.append_record(config, {"run_id": "a", "outcome": "interrupted", "target_issue": 9})
    history.append_record(config, {"run_id": "b", "outcome": "interrupted", "target_issue": 9})
    history.append_record(config, {"run_id": "c", "outcome": "interrupted", "target_issue": 12})
    history.append_record(config, {"run_id": "d", "outcome": "completed", "target_issue": 9})
    assert run_state.next_attempt_no(config, 9) == 3
    assert run_state.next_attempt_no(config, 12) == 2
    assert run_state.next_attempt_no(config, None) == 1


def test_phases_are_bounded(config):
    run_state.begin(config, run_id="r1", target_issue=None, attempt_no=1)
    for i in range(run_state._MAX_PHASES + 40):
        run_state.mark(config, f"phase_{i}")
    data = json.loads(config.run_state_file.read_text(encoding="utf-8"))
    assert len(data["phases"]) == run_state._MAX_PHASES
    assert data["phases"][-1]["phase"] == f"phase_{run_state._MAX_PHASES + 39}"


# ---------------------------------------------------------------------------
# Récupération d'un run interrompu (unitaire)
# ---------------------------------------------------------------------------

def _crashed_state(run_id="run-crash", target=9, attempt_no=1, phases=None, branch="feat_x_1"):
    return {
        "schema": run_state.SCHEMA,
        "run_id": run_id,
        "attempt_id": "att-1",
        "attempt_no": attempt_no,
        "pid": 1234,
        "started_at": "2026-10-16T10:00:00+00:00",
        "updated_at": "2026-10-16T10:05:00+00:00",
        "target_issue": target,
        "issues": [target],
        "branch_name": branch,
        "phases": phases or [{"phase": "started", "at": "t", "issue": None, "repo": None, "detail": None}],
        "outcome": None,
    }


def test_recovery_without_state_file_does_nothing(config):
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    assert run_state.recover_interrupted_run(config, gitlab, telegram) == 0
    assert history.read_records(config) == []


def test_recovery_archives_interrupted_run_with_last_confirmed_phase(config):
    _craft_state(config, _crashed_state(phases=[
        _crashed_state()["phases"][0],
        {"phase": run_state.PHASE_AGENT_STARTED, "at": "t1", "issue": 9, "repo": None, "detail": None},
    ]))
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    assert run_state.recover_interrupted_run(config, gitlab, telegram) == 1
    assert not config.run_state_file.exists()        # effacé après archivage
    records = history.read_records(config)
    assert len(records) == 1
    archive = records[0]
    assert archive["outcome"] == "interrupted"
    assert archive["run_id"] == "run-crash"          # même identifiant que le run tué
    assert archive["attempt_no"] == 1
    interrupted = archive["interrupted"]
    assert interrupted["last_confirmed_phase"] == run_state.PHASE_AGENT_STARTED
    assert interrupted["pending"] == {"agent_started": [9]}   # ambiguïté expliquée
    assert interrupted["malformed"] is False
    assert interrupted["reconciliation"] == []
    assert telegram.messages                         # l'opérateur est prévenu
    assert gitlab.statuses == [] and gitlab.notes == []   # AUCUNE action distante aveugle


def test_recovery_reconciles_pending_pushes_without_relaunching(config):
    _craft_state(config, _crashed_state(phases=[
        _crashed_state()["phases"][0],
        {"phase": run_state.PHASE_PUSH_ATTEMPTED, "at": "t1", "issue": None, "repo": "todo-backend", "detail": "issues=9"},
    ]))
    # Branche absente : le push n'a PAS eu lieu — constat archivé, rien n'est relancé.
    gitlab = FakeGitLab(branches={("abdasidi/todo-backend", "feat_x_1"): False})
    telegram = FakeTelegram()
    run_state.recover_interrupted_run(config, gitlab, telegram)
    archive = history.read_records(config)[0]
    (verdict,) = archive["interrupted"]["reconciliation"]
    assert verdict["repo"] == "todo-backend"
    assert verdict["remote"] == "absent"
    assert "n'a pas eu lieu" in verdict["decision"]
    assert gitlab.branch_checks == [("abdasidi/todo-backend", "feat_x_1")]
    assert gitlab.statuses == [] and gitlab.notes == [] and gitlab.mrs == []


def test_recovery_reconciles_push_present_on_remote(config):
    _craft_state(config, _crashed_state(phases=[
        {"phase": run_state.PHASE_PUSH_ATTEMPTED, "at": "t1", "issue": None, "repo": "todo-backend", "detail": None},
    ]))
    gitlab = FakeGitLab(branches={("abdasidi/todo-backend", "feat_x_1"): True})
    run_state.recover_interrupted_run(config, gitlab, FakeTelegram())
    (verdict,) = history.read_records(config)[0]["interrupted"]["reconciliation"]
    assert verdict["remote"] == "present"
    assert "probablement eu lieu" in verdict["decision"] and "aucune relance" in verdict["decision"]


def test_recovery_reconciles_push_when_gitlab_check_fails(config):
    _craft_state(config, _crashed_state(phases=[
        {"phase": run_state.PHASE_PUSH_ATTEMPTED, "at": "t1", "issue": None, "repo": "todo-backend", "detail": None},
    ]))
    gitlab = FakeGitLab(branches={("abdasidi/todo-backend", "feat_x_1"): None})   # vérification impossible
    run_state.recover_interrupted_run(config, gitlab, FakeTelegram())
    (verdict,) = history.read_records(config)[0]["interrupted"]["reconciliation"]
    assert verdict["remote"] == "unverified"
    assert "opérateur" in verdict["decision"]


def test_recovery_with_malformed_state_file_archives_and_continues(config):
    config.run_state_file.write_text('{"schema": 1, "run_id": "trun', encoding="utf-8")   # tronqué
    gitlab, telegram = FakeGitLab(), FakeTelegram()
    assert run_state.recover_interrupted_run(config, gitlab, telegram) == 1
    archive = history.read_records(config)[0]
    assert archive["outcome"] == "interrupted"
    assert archive["interrupted"]["malformed"] is True
    assert "non JSON" in archive["interrupted"]["reason"]
    assert not config.run_state_file.exists()
    # Le fichier vide est aussi toléré (écriture interrompue ou disque plein).
    config.run_state_file.write_text("", encoding="utf-8")
    assert run_state.recover_interrupted_run(config, gitlab, telegram) == 1
    assert "vide" in history.read_records(config)[-1]["interrupted"]["reason"]


def test_recovery_of_residual_completed_file_is_not_an_interruption(config):
    record = _crashed_state()
    record["outcome"] = "completed"
    _craft_state(config, record)
    run_state.recover_interrupted_run(config, FakeGitLab(), FakeTelegram())
    archive = history.read_records(config)[0]
    assert archive["outcome"] == "completed"
    assert "résidu" in archive["interrupted"]["reason"]


def test_recovery_tolerates_history_with_incomplete_events(config):
    # L'historique contient une ligne tronquée (crash pendant une écriture ancienne) :
    # l'archivage de l'état interrompu doit continuer à fonctionner.
    config.history_file.parent.mkdir(parents=True, exist_ok=True)
    with open(config.history_file, "a", encoding="utf-8") as f:
        f.write('{"run_id": "moitié", "outco')
    _craft_state(config, _crashed_state())
    assert run_state.recover_interrupted_run(config, FakeGitLab(), FakeTelegram()) == 1
    outcomes = [r.get("outcome") for r in history.read_records(config)]
    assert "interrupted" in outcomes          # la nouvelle archive est bien là


def test_recovery_logs_stale_old_format_lock_interplay(config):
    # Un verrou ancien format périmé ne bloque pas le run, et la récupération de
    # l'état interrompu se fait bien une fois le verrou remplacé (interplay lot 41).
    config.lock_file.write_text("2020-01-01T00:00:00Z pid=1\n", encoding="utf-8")
    os.utime(config.lock_file, (time.time() - 10_000, time.time() - 10_000))
    _craft_state(config, _crashed_state())
    gitlab, telegram = FakeGitLab([_issue(9)]), FakeTelegram()
    _run(config, gitlab, telegram, target_issue=9)
    assert len(_interrupted_records(config)) == 1
    assert not config.run_state_file.exists()   # archivé puis effacé par CE run


# ---------------------------------------------------------------------------
# Interruption simulée après chaque étape importante (intégration pipeline)
# ---------------------------------------------------------------------------

def test_kill_during_agent_then_restart_archives_and_completes(config):
    """Interruption pendant l'IA : le fichier décrit l'ambiguïté, le run suivant
    archive (tentative n°1) puis se déroule normalement (tentative n°2)."""
    gitlab, telegram = FakeGitLab([_issue(9)]), FakeTelegram()
    with pytest.raises(KeyboardInterrupt):
        _run(config, gitlab, telegram, target_issue=9, run_task=KeyboardInterrupt())
    # Le run tué a conservé son état...
    assert config.run_state_file.exists()
    assert json.loads(config.run_state_file.read_text(encoding="utf-8"))["outcome"] == "interrupted"
    # ...et son propre enregistrement d'erreur (ce que le processus mourant savait).
    assert history.read_records(config)[-1]["outcome"] == "error"
    # Le run suivant archive puis se termine proprement.
    outcome2 = _run(config, FakeGitLab([_issue(9)]), FakeTelegram(), target_issue=9)
    assert outcome2["outcome"] == "completed"
    interrupted = _interrupted_records(config)
    assert len(interrupted) == 1
    # Interruption GRACEFUL (signal converti) : le processus mourant a pu noter la fin
    # de l'appel IA ("interrompu par un signal") et rendre l'issue à status::todo —
    # donc plus rien d'ambigu localement (un kill -9 laisserait au contraire
    # agent_started en suspens, cf. les tests unitaires de récupération).
    assert interrupted[0]["interrupted"]["last_confirmed_phase"] == run_state.PHASE_AGENT_FINISHED
    assert interrupted[0]["interrupted"]["pending"] == {}
    assert not config.run_state_file.exists()
    # Tentative n°2 : le run réussi porte bien le numéro incrémenté.
    completed = [r for r in history.read_records(config) if r.get("outcome") == "completed"][0]
    assert completed["attempt_no"] == 2


def test_kill_after_tasks_selection_then_restart(config):
    gitlab, telegram = FakeGitLab([_issue(9)]), FakeTelegram()
    with pytest.raises(SystemExit):
        _run(config, gitlab, telegram, target_issue=9,
             branch=SystemExit("kill pendant la création de branche"))
    assert config.run_state_file.exists()
    _run(config, FakeGitLab([_issue(9)]), FakeTelegram(), target_issue=9)
    archive = _interrupted_records(config)[0]
    assert archive["interrupted"]["last_confirmed_phase"] == run_state.PHASE_TASKS_SELECTED
    assert archive["interrupted"]["pending"] == {}      # aucune IA lancée : rien d'ambigu


def test_kill_during_push_window_reconciles_branch_absent(config):
    """Kill pendant la fenêtre commit+push : la réponse locale manque, le run suivant
    VÉRIFIE (branche absente) au lieu de supposer l'échec ou de relancer."""
    gitlab, telegram = FakeGitLab([_issue(9)]), FakeTelegram()
    with pytest.raises(SystemExit):
        _run(config, gitlab, telegram, target_issue=9, commit=SystemExit("kill pendant le push"))
    phases = _phases(config)
    assert run_state.PHASE_PUSH_ATTEMPTED in phases
    assert run_state.PHASE_PUSHED not in phases
    gitlab2 = FakeGitLab(branches={("abdasidi/todo-backend", "feat_x_1"): False})
    _run(config, gitlab2, FakeTelegram(), target_issue=9)
    (verdict,) = _interrupted_records(config)[0]["interrupted"]["reconciliation"]
    assert verdict["remote"] == "absent"


def test_kill_after_push_before_mr_leaves_no_pending(config):
    gitlab, telegram = FakeGitLab([_issue(9)]), FakeTelegram()
    with pytest.raises(SystemExit):
        _run(config, gitlab, telegram, target_issue=9, mr_error=SystemExit("kill après le push"))
    assert run_state.PHASE_PUSHED in _phases(config)
    _run(config, FakeGitLab(), FakeTelegram(), target_issue=9)
    archive = _interrupted_records(config)[0]
    assert archive["interrupted"]["pending"] == {}          # push confirmé : rien en suspens
    assert archive["interrupted"]["reconciliation"] == []
    assert archive["interrupted"]["last_confirmed_phase"] == run_state.PHASE_PUSHED


def test_handled_failure_of_status_update_is_not_an_interruption(config):
    """Une erreur GÉRÉE (statut non confirmé → tâche en échec) n'est pas une
    interruption : fin propre, fichier d'état supprimé, aucune archive."""
    gitlab, telegram = FakeGitLab([_issue(9)], statuses_error=RuntimeError("GitLab 500")), FakeTelegram()
    outcome = _run(config, gitlab, telegram, target_issue=9, statuses_error=RuntimeError("GitLab 500"))
    assert outcome["outcome"] == "no_repos_to_test"          # la tâche a échoué proprement
    assert not config.run_state_file.exists()
    assert _interrupted_records(config) == []


def test_clean_run_removes_state_file(config, sample_issue):
    gitlab, telegram = FakeGitLab([sample_issue]), FakeTelegram()
    _run(config, gitlab, telegram)
    assert not config.run_state_file.exists()
    assert _interrupted_records(config) == []
    record = [r for r in history.read_records(config) if r.get("outcome") == "completed"][0]
    assert record["attempt_no"] == 1


def test_two_concurrent_attempts_leave_the_state_untouched(config):
    """Deux tentatives simultanées : la seconde est refusée par le verrou AVANT de
    toucher à l'état (ni récupération, ni écrasement, ni archive)."""
    _craft_state(config, _crashed_state())                   # état d'un run tué
    assert acquire_lock(config.lock_file)[0]                 # le run A est "en cours"
    try:
        gitlab, telegram = FakeGitLab([_issue(9)]), FakeTelegram()
        outcome = _run(config, gitlab, telegram, target_issue=9)
        assert outcome["outcome"] == "locked"
        assert config.run_state_file.exists()                    # intact
        assert _interrupted_records(config) == []                # rien archivé par le run refusé
    finally:
        release_lock(config.lock_file)


def test_resume_of_completed_task_is_not_relaunched(config):
    """Reprise d'une tâche déjà terminée : aucun run précédent interrompu à
    archiver, la tâche n'est plus status::todo → diagnostic, pas de relance IA."""
    history.append_record(config, {"run_id": "old", "outcome": "completed",
                                   "target_issue": 9, "branch_name": "feat_old"})
    gitlab, telegram = FakeGitLab([]), FakeTelegram()        # l'issue n'est plus todo
    outcome = _run(config, gitlab, telegram, target_issue=9, resume=True)
    assert outcome["outcome"] == "target_not_found"
    assert _interrupted_records(config) == []
    assert not config.run_state_file.exists()


def test_divergent_local_state_does_not_touch_gitlab_labels(config):
    """Divergence locale/GitLab : l'état local croit une tâche en cours, GitLab
    l'a déjà remise en todo par un humain — la récupération locale ne modifie
    AUCUN label distant (décision humaine respectée, constat archivé)."""
    _craft_state(config, _crashed_state(phases=[
        {"phase": run_state.PHASE_AGENT_STARTED, "at": "t1", "issue": 9, "repo": None, "detail": None},
    ]))
    gitlab, telegram = FakeGitLab([]), FakeTelegram()     # issue 9 absente des todo : remise en todo ailleurs
    _run(config, gitlab, telegram, target_issue=9)
    assert gitlab.statuses == []                         # aucun label touché par la récupération
    assert len(_interrupted_records(config)) == 1        # le constat local reste archivé


def test_attempt_no_increments_across_consecutive_crashes(config):
    for _ in range(3):
        with pytest.raises(KeyboardInterrupt):
            _run(config, FakeGitLab([_issue(9)]), FakeTelegram(), target_issue=9,
                 run_task=KeyboardInterrupt())
    outcome = _run(config, FakeGitLab([]), FakeTelegram(), target_issue=9)
    assert outcome["outcome"] == "target_not_found"
    numbers = sorted(r.get("attempt_no") or 0 for r in _interrupted_records(config))
    assert numbers == [1, 2, 3]                          # l'historique des tentatives est préservé
