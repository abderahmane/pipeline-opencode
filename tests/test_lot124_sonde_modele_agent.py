"""Lot 124 : la sonde de modèle (MODEL_PROBE_ENABLED) ne part plus d'un dossier hors de l'espace de l'agent.

Constat (run GitHub, mode agent) : « Sonde de modèle — lancement impossible : service agent : HTTP 400 cwd hors de
/data ». La sonde utilisait un dossier temporaire du conteneur `pipeline`, refusé par le service agent."""
from __future__ import annotations

import subprocess
from pathlib import Path

from opencode_pipeline import agent_runner, opencode_runner


def _espion(monkeypatch):
    vus: list[dict] = []

    def faux(cmd, **kw):
        cwd = Path(kw["cwd"])
        vus.append({"cwd": cwd, "existait": cwd.is_dir(), "parent": cwd.parent})
        return subprocess.CompletedProcess(cmd, 0, "OK", "")

    monkeypatch.setattr(opencode_runner, "_run_ai", faux)
    return vus


def test_mode_agent_le_dossier_de_la_sonde_est_sous_l_espace_partage(monkeypatch, tmp_path):
    monkeypatch.setenv(agent_runner.URL_ENV, "http://agent:8765")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    vus = _espion(monkeypatch)
    ok, _ = opencode_runner.probe_model("m/test", timeout=5)
    assert ok is True
    assert vus[0]["parent"] == tmp_path and vus[0]["existait"]
    assert vus[0]["cwd"].name.startswith(".opencode-probe-")
    assert not vus[0]["cwd"].exists(), "le dossier jetable doit être supprimé"
    assert list(tmp_path.iterdir()) == []


def test_mode_local_inchange_dossier_temporaire_systeme(monkeypatch, tmp_path):
    monkeypatch.delenv(agent_runner.URL_ENV, raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    vus = _espion(monkeypatch)
    assert opencode_runner.probe_model("m/test", timeout=5)[0] is True
    assert vus[0]["parent"] != tmp_path
    assert vus[0]["cwd"].name.startswith(".opencode-probe-")


def test_mode_agent_espace_absent_echec_lisible_sans_exception(monkeypatch, tmp_path):
    monkeypatch.setenv(agent_runner.URL_ENV, "http://agent:8765")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "inexistant"))
    _espion(monkeypatch)
    ok, detail = opencode_runner.probe_model("m/test", timeout=5)
    assert ok is False and "lancement impossible" in detail
