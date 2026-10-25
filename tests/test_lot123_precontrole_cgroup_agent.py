"""Lot 123 : le précontrôle ne vérifie pas le cgroup du conteneur `pipeline` en mode agent.

Constat (run GitHub, mode agent) : « Confinement cgroup des commandes de l'agent — création du sous-groupe refusée
sous /sys/fs/cgroup (Errno 30, lecture seule) ». Le conteneur `pipeline` n'a volontairement aucun montage cgroup en
mode agent ; le confinement est celui du conteneur `agent`, contrôlé via /health par check_agent_isolation.
"""
from __future__ import annotations

import pytest
import requests

from opencode_pipeline import agent_runner, config_check

LABEL = "Confinement cgroup des commandes de l'agent"


class _Reponse:
    status_code = 200
    ok = True
    text = ""

    def json(self):
        return {"username": "x", "ok": True, "result": {"username": "bot"}}


@pytest.fixture
def reseau_factice(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Reponse())


def _lancer(config, monkeypatch, *, agent: bool):
    appels = []
    monkeypatch.setattr(config_check.cgroups, "readiness",
                        lambda environ=None: appels.append(1) or (False, "refusé (Errno 30)"))
    if agent:
        monkeypatch.setenv(agent_runner.URL_ENV, "http://agent:8765")
        monkeypatch.setenv(agent_runner.TOKEN_ENV, "x" * 32)
    else:
        monkeypatch.delenv(agent_runner.URL_ENV, raising=False)
    # l'isolation de l'agent (réseau) est couverte ailleurs : neutralisée ici
    monkeypatch.setattr(config_check, "check_agent_isolation", lambda *a, **k: [])
    return [r for r in config_check.run_all_checks(config)], appels


def test_mode_agent_ne_verifie_pas_le_cgroup_du_conteneur_pipeline(config, monkeypatch, reseau_factice):
    resultats, appels = _lancer(config, monkeypatch, agent=True)
    assert appels == [], "readiness() ne doit pas être appelé dans le conteneur pipeline en mode agent"
    assert LABEL not in [r.label for r in resultats]


def test_mode_mono_conteneur_inchange(config, monkeypatch, reseau_factice):
    resultats, appels = _lancer(config, monkeypatch, agent=False)
    assert appels, "le mono-conteneur doit toujours faire le VRAI attach"
    cgroup = [r for r in resultats if r.label == LABEL]
    assert len(cgroup) == 1 and cgroup[0].ok is False and cgroup[0].critical


def test_le_filet_de_l_agent_reste_controle_en_mode_agent(config):
    """Le contrôle n'est pas supprimé, il est fait au bon endroit : /health du service agent."""
    env = {agent_runner.URL_ENV: "http://agent:8765", agent_runner.TOKEN_ENV: "x" * 32}
    ko = {"secrets": [], "cgroup": {"ready": False, "required": True, "detail": "refusé"}}
    ok = {"secrets": [], "cgroup": {"ready": True, "required": True, "detail": "attach vérifié"}}
    refus = config_check.check_agent_isolation(config, env, health=lambda: ko)[0]
    assert refus.ok is False and "TOUTE commande" in refus.detail
    assert config_check.check_agent_isolation(config, env, health=lambda: ok)[0].ok is True
