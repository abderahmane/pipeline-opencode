"""Fixtures partagées pour toute la suite de tests."""
from __future__ import annotations

import os

import pytest

from opencode_pipeline import cgroups
from opencode_pipeline.config import Config, RepoConfig


@pytest.fixture(autouse=True)
def _filet_cgroup_tests(monkeypatch, tmp_path):
    """Lot 84 : les commandes de l'agent EXIGENT un cgroup délégué (échec fermé).
    Les tests qui lancent de VRAIS processus à travers les chemins de l'agent
    (agent_server.execute, opencode_runner._run_ai, suites de tests...) doivent
    donc trouver un filet. Dans l'image de test où la délégation existe, le VRAI
    cgroup est utilisé (aucun masquage — le filet est créé puis immédiatement
    nettoyé, c'est seulement une sonde) ; hors image (machine de développement :
    racine absente ou en lecture seule), un filet FONCTIONNEL de substitution est
    fourni pour toute la durée du test. Les tests ciblés sur l'exigence elle-même
    (refus quand le filet manque) re-monkeypatchent create_run_cgroup après la
    fixture — leur patch gagne — ou passent un `environ` explicite, qui court-
    circuite la substitution et garde le comportement réel.

    Lot 94 : la sonde de lisibilité readiness() suit la même règle — substituée
    hors image (un contrat /health réel ne doit pas dépendre du hasard de la
    machine de dev), réelle avec un `environ` explicite (tests ciblés lot 94)."""
    reel = cgroups.create_run_cgroup()
    if reel is not None:
        reel.kill_and_clean()   # simple sonde : rien ne doit traîner
        yield
        return

    vrai_create = cgroups.create_run_cgroup
    # Chemin JAMAIS créé (les faux attach/kill_and_clean sont neutres) : les tests
    # qui affirment l'état exact de tmp_path ne voient aucun dossier de plus.
    racine = tmp_path / "cgroup-delegue"

    class _FauxCgroup(cgroups.RunCgroup):
        """Filet de substitution : attach réussi, nettoyage neutre. La vraie
        mécanique de confinement reste testée dans test_lot73 (arbre cgroup
        synthétique avec cgroup.controllers/cgroup.procs en fichiers réels)."""

        def attach(self, pid: int) -> bool:
            return True

        def kill_and_clean(self) -> int:
            return 0

    def _create_ou_reel(environ=None):
        # Un environ explicite = test ciblé sur la lecture de config réelle.
        if environ is not None:
            return vrai_create(environ)
        return _FauxCgroup(racine / "run")

    vrai_readiness = cgroups.readiness

    def _readiness_ou_reelle(environ=None):
        if environ is not None:
            return vrai_readiness(environ)
        return True, "filet de substitution (tests) : sous-groupe factice prêt"

    monkeypatch.setattr(cgroups, "create_run_cgroup", _create_ou_reel)
    monkeypatch.setattr(cgroups, "readiness", _readiness_ou_reelle)
    yield


@pytest.fixture
def config(tmp_path):
    """Config isolée dans un dossier temporaire, avec deux repos factices déjà
    créés sur disque (todo-backend, todo-frontend) — pas de token réel, pas de
    dry_run forcé (chaque test décide s'il en a besoin)."""
    data_dir = tmp_path / "data"
    (data_dir / "todo-backend").mkdir(parents=True)
    (data_dir / "todo-frontend").mkdir(parents=True)
    return Config(
        repos=[
            RepoConfig("todo-backend", "node"),
            RepoConfig("todo-frontend", "angular"),
        ],
        data_dir=data_dir,
        gitlab_token="fake-gitlab-token",
        telegram_bot_token="fake-telegram-token",
        telegram_chat_id="12345",
        namespace="abdasidi",
        tasks_project="abdasidi/taches-demo",
        secret_scan_enabled=False,   # lot 15 : gitleaks testé à part (test_lot15_*)
    )


@pytest.fixture
def sample_issue():
    """Une issue GitLab valide, format structuré (## Description / ## Prompt)."""
    return {
        "iid": 9,
        "labels": ["status::todo", "repo::todo-backend"],
        "description": "## Description\nAjouter un endpoint ping\n\n## Prompt\nAjoute GET /ping qui retourne pong.",
        "title": "Endpoint ping",
        "milestone": None,
        "state": "opened",
    }


@pytest.fixture
def sample_issue_grouped():
    """Deux issues partageant le même Groupe (milestone), pour tester select_batch."""
    return [
        {
            "iid": 5,
            "labels": ["status::todo", "repo::todo-backend"],
            "description": "## Prompt\nTâche A",
            "title": "A",
            "milestone": {"title": "sprint-demo"},
            "state": "opened",
        },
        {
            "iid": 6,
            "labels": ["status::todo", "repo::todo-frontend"],
            "description": "## Prompt\nTâche B",
            "title": "B",
            "milestone": {"title": "sprint-demo"},
            "state": "opened",
        },
    ]


def pytest_configure(config):
    """Ancien nom du compilateur TypeScript : repris, jamais ignoré en silence."""
    from opencode_pipeline import v2_legacy_names

    value = v2_legacy_names.resolve('V2_TEST_TYPESCRIPT')
    if value:
        os.environ['V2_TEST_TYPESCRIPT'] = value
