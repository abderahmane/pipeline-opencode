"""Lot 122 : garde-fous du mode autonome (cron + merge automatique) et rythme de 45 minutes.

Deux opt-in (faux par défaut dans Config, vrais par défaut dans le workflow `pipeline-flutter`) :
- STOP_IF_OPEN_MR : aucune issue ne démarre tant qu'une MR ouverte du pipeline attend son merge ;
- STOP_IF_ERROR : aucune issue ne démarre tant qu'une issue status::error du même repo attend l'opérateur.
Une lecture GitLab impossible bloque (échec fermé). Le cron 45 minutes couvre bien 32 déclenchements par jour.
"""
from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from opencode_pipeline import history, pipeline
from opencode_pipeline.gitlab_client import GitLabClient

from test_pipeline_flow import FakeGitLab, FakeTelegram, _run

REPO = Path(__file__).resolve().parent.parent
FLUTTER = (REPO / ".github" / "workflows" / "pipeline-flutter.yml").read_text(encoding="utf-8")


class AutoGitLab(FakeGitLab):
    """FakeGitLab qui répond par label et expose les MR ouvertes."""

    def __init__(self, issues, errored=None, open_mrs=None, errored_exc=None, mrs_none=False, user_exc=None):
        super().__init__(issues)
        self.errored = errored or []
        self.open_mrs = open_mrs or []
        self.errored_exc = errored_exc
        self.mrs_none = mrs_none
        self.user_exc = user_exc
        self.mr_queries: list[tuple] = []

    def list_issues_by_label(self, project, label, updated_before=None):
        if label == "status::error":
            if self.errored_exc:
                raise self.errored_exc
            return self.errored
        return []

    def list_open_merge_requests(self, project, target_branch, author_username=None):
        self.mr_queries.append((project, target_branch, author_username))
        return None if self.mrs_none else self.open_mrs

    def current_username(self):
        if self.user_exc:
            raise self.user_exc
        return "pipeline-bot"


def _batch(repo="todo-backend"):
    return [{"row_number": 9, "Repo": repo, "Groupe": "", "Description": "d", "Prompt": "p"}]


# --- configuration ----------------------------------------------------------------------------------------------


def test_defauts_config_inchanges(config):
    assert config.stop_if_open_mr is False and config.stop_if_error is False


def test_flags_lus_dans_l_environnement(monkeypatch):
    from opencode_pipeline.config import Config
    monkeypatch.setenv("STOP_IF_OPEN_MR", "true")
    monkeypatch.setenv("STOP_IF_ERROR", "1")
    cfg = Config(repos=[], data_dir=Path("/tmp"))
    assert cfg.stop_if_open_mr is True and cfg.stop_if_error is True


# --- décision ---------------------------------------------------------------------------------------------------


def test_sans_flags_aucune_lecture(config):
    gitlab = AutoGitLab([], errored=[{"iid": 3, "labels": ["repo::todo-backend"]}], open_mrs=[{"iid": 1}])
    assert pipeline._autonomous_block_reason(config, gitlab, _batch()) is None
    assert gitlab.mr_queries == []


def test_issue_en_erreur_du_meme_repo_bloque(config):
    config.stop_if_error = True
    gitlab = AutoGitLab([], errored=[{"iid": 3, "labels": ["status::error", "repo::todo-backend"]}])
    outcome, message, numbers = pipeline._autonomous_block_reason(config, gitlab, _batch())
    assert outcome == "blocked_error" and numbers == [3] and "#3" in message


def test_issue_en_erreur_d_un_autre_repo_ou_sans_repo_ne_bloque_pas(config):
    config.stop_if_error = True
    gitlab = AutoGitLab([], errored=[
        {"iid": 3, "labels": ["status::error", "repo::todo-frontend"]},
        {"iid": 4, "labels": ["status::error"]},
    ])
    assert pipeline._autonomous_block_reason(config, gitlab, _batch()) is None


def test_mr_ouverte_bloque_et_filtre_sur_le_compte_du_pipeline(config):
    config.stop_if_open_mr = True
    gitlab = AutoGitLab([], open_mrs=[{"iid": 12}, {"iid": 7}])
    outcome, message, numbers = pipeline._autonomous_block_reason(config, gitlab, _batch())
    assert outcome == "blocked_open_mr" and numbers == [7, 12] and "!7" in message
    assert gitlab.mr_queries == [("abdasidi/todo-backend", config.target_branch("todo-backend"), "pipeline-bot")]


def test_aucune_mr_ouverte_laisse_passer(config):
    config.stop_if_open_mr = True
    assert pipeline._autonomous_block_reason(config, AutoGitLab([]), _batch()) is None


def test_lecture_des_mr_impossible_bloque(config):
    config.stop_if_open_mr = True
    outcome, message, _ = pipeline._autonomous_block_reason(config, AutoGitLab([], mrs_none=True), _batch())
    assert outcome == "blocked_unknown" and "todo-backend" in message


def test_lecture_des_issues_en_erreur_impossible_bloque(config):
    config.stop_if_error = True
    gitlab = AutoGitLab([], errored_exc=RuntimeError("boom"))
    outcome, message, _ = pipeline._autonomous_block_reason(config, gitlab, _batch())
    assert outcome == "blocked_unknown" and "boom" in message


def test_compte_inconnu_interroge_sans_filtre_d_auteur(config):
    config.stop_if_open_mr = True
    gitlab = AutoGitLab([], user_exc=RuntimeError("401"))
    assert pipeline._autonomous_block_reason(config, gitlab, _batch()) is None
    assert gitlab.mr_queries[0][2] is None


# --- intégration dans le run -----------------------------------------------------------------------------------


def _record(config):
    return history.read_records(config)[-1]


def test_run_bloque_sur_mr_ouverte_sans_lancer_l_ia(config, sample_issue):
    config.stop_if_open_mr = True
    gitlab, telegram = AutoGitLab([sample_issue], open_mrs=[{"iid": 5}]), FakeTelegram()
    checkout, run_task = _run(config, gitlab, telegram)
    assert _record(config)["outcome"] == "blocked_open_mr"
    run_task.assert_not_called()
    checkout.assert_not_called()
    assert gitlab.statuses == []
    assert telegram.messages == []          # attendre un merge est l'état normal : pas de notification


def test_run_bloque_sur_erreur_notifie_une_seule_fois(config, sample_issue):
    config.stop_if_error = True
    errored = [{"iid": 3, "labels": ["status::error", "repo::todo-backend"]}]
    telegram = FakeTelegram()
    for _ in range(3):
        checkout, run_task = _run(config, AutoGitLab([sample_issue], errored=errored), telegram)
        run_task.assert_not_called()
    assert _record(config)["outcome"] == "blocked_error"
    assert len([m for m in telegram.messages if "Run autonome suspendu" in m]) == 1
    # l'ensemble bloquant change : nouvelle notification
    errored.append({"iid": 8, "labels": ["status::error", "repo::todo-backend"]})
    _run(config, AutoGitLab([sample_issue], errored=errored), telegram)
    assert len([m for m in telegram.messages if "Run autonome suspendu" in m]) == 2


def test_run_reprend_et_efface_le_marqueur_quand_tout_est_libre(config, sample_issue):
    config.stop_if_error = True
    config.stop_if_open_mr = True
    errored = [{"iid": 3, "labels": ["status::error", "repo::todo-backend"]}]
    _run(config, AutoGitLab([sample_issue], errored=errored), FakeTelegram())
    assert (config.state_root / "autonomous-block.json").exists()
    gitlab = AutoGitLab([sample_issue])
    _, run_task = _run(config, gitlab, FakeTelegram())
    assert _record(config)["outcome"] == "completed"
    run_task.assert_called_once()
    assert not (config.state_root / "autonomous-block.json").exists()


def test_mode_cible_ignore_les_garde_fous(config, sample_issue):
    """Une demande explicite de l'opérateur (--issue N) prime : pas de garde-fou."""
    config.stop_if_open_mr = True
    config.stop_if_error = True
    gitlab = AutoGitLab([sample_issue], errored=[{"iid": 3, "labels": ["repo::todo-backend"]}], open_mrs=[{"iid": 5}])
    _, run_task = _run(config, gitlab, FakeTelegram(), target_issue=9)
    run_task.assert_called_once()
    assert gitlab.mr_queries == []


# --- client GitLab ---------------------------------------------------------------------------------------------


def _client():
    return GitLabClient("t", base_url="https://gitlab.example")


def test_client_liste_les_mr_ouvertes_et_ignore_les_forks():
    client = _client()
    mrs = [
        {"iid": 1, "source_project_id": 5, "target_project_id": 5},
        {"iid": 2, "source_project_id": 9, "target_project_id": 5},     # fork : ignorée
        {"iid": 3},                                                      # champs absents : conservée
    ]
    with patch.object(GitLabClient, "_get_all", return_value=mrs) as get_all:
        result = client.list_open_merge_requests("ns/repo", "main", "bot")
    assert [m["iid"] for m in result] == [1, 3]
    params = get_all.call_args.kwargs["params"]
    assert params["state"] == "opened" and params["target_branch"] == "main" and params["author_username"] == "bot"
    assert "ns%2Frepo/merge_requests" in get_all.call_args.args[0]


def test_client_sans_auteur_n_envoie_pas_le_filtre():
    with patch.object(GitLabClient, "_get_all", return_value=[]) as get_all:
        _client().list_open_merge_requests("ns/repo", "main")
    assert "author_username" not in get_all.call_args.kwargs["params"]


@pytest.mark.parametrize("effet", [requests.ConnectionError("x"), ValueError("y")])
def test_client_echec_de_lecture_retourne_none(effet):
    with patch.object(GitLabClient, "_get_all", side_effect=effet):
        assert _client().list_open_merge_requests("ns/repo", "main") is None


# --- workflow : rythme de 45 minutes et variables -------------------------------------------------------------


def _crons():
    return re.findall(r'^\s*- cron: "([^"]+)"', FLUTTER, re.M)


def _ecart(champ: str, borne_haute: int) -> set[int]:
    valeurs: set[int] = set()
    for part in champ.split(","):
        pas = 1
        if "/" in part:
            part, p = part.split("/")
            pas = int(p)
        if part == "*":
            a, b = 0, borne_haute
        elif "-" in part:
            a, b = map(int, part.split("-"))
        else:
            a = b = int(part)
        valeurs |= set(range(a, b + 1, pas))
    return valeurs


def test_cron_45_minutes_exact():
    crons = _crons()
    assert len(crons) == 3
    instants = sorted(
        h * 60 + m
        for c in crons
        for h in _ecart(c.split()[1], 23)
        for m in _ecart(c.split()[0], 59)
    )
    assert len(instants) == 32 and len(set(instants)) == 32
    ecarts = {b - a for a, b in zip(instants, instants[1:] + [instants[0] + 1440])}
    assert ecarts == {45}
    assert all(c.split()[2:] == ["*", "*", "*"] for c in crons)


def test_workflow_variables_des_garde_fous():
    assert "STOP_IF_OPEN_MR: ${{ vars.STOP_IF_OPEN_MR || 'true' }}" in FLUTTER
    assert "STOP_IF_ERROR: ${{ vars.STOP_IF_ERROR || 'true' }}" in FLUTTER
    assert 'ecrire STOP_IF_OPEN_MR "$STOP_IF_OPEN_MR"' in FLUTTER
    assert 'ecrire STOP_IF_ERROR "$STOP_IF_ERROR"' in FLUTTER
