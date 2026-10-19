"""Lot 36 : effort de raisonnement des modèles (`--variant <valeur>`).

- défaut high : chaque appel IA reçoit `--variant high`, au maximum de l'effort ;
- paramétrable (OPENCODE_REASONING_EFFORT) et drapeau surchargable (OPENCODE_EFFORT_FLAG) :
  opencode 1.18.34 épinglé (comme les 1.19.x) n'a ni --effort ni --reasoning-effort,
  l'effort passe par --variant (provider-specific reasoning effort) ;
- vide : aucun drapeau transmis (comportement antérieur, effort du fournisseur) ;
- la commande complète traverse le transport agent (lot 16) sans modification.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from opencode_pipeline import agent_server, opencode_runner
from opencode_pipeline.config_check import check_reasoning_effort
from opencode_pipeline.opencode_runner import (
    DEFAULT_EFFORT_FLAG,
    DEFAULT_EFFORT_VALUE,
    effort_arguments,
    generate_branch_name,
    run_task,
)

# --- effort_arguments() ---------------------------------------------------------------------------------


def test_defaut_high(monkeypatch):
    monkeypatch.delenv("OPENCODE_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("OPENCODE_EFFORT_FLAG", raising=False)
    assert DEFAULT_EFFORT_VALUE == "high"
    assert DEFAULT_EFFORT_FLAG == "--variant"
    assert effort_arguments() == ["--variant", "high"]


def test_valeur_parametrable_et_trimme(monkeypatch):
    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "  max  ")
    assert effort_arguments() == ["--variant", "max"]


def test_vide_aucun_drapeau(monkeypatch):
    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "")
    assert effort_arguments() == []
    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "   ")
    assert effort_arguments() == []


def test_drapeau_surchargable(monkeypatch):
    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "high")
    monkeypatch.setenv("OPENCODE_EFFORT_FLAG", "--reasoning-effort")
    assert effort_arguments() == ["--reasoning-effort", "high"]
    monkeypatch.setenv("OPENCODE_EFFORT_FLAG", "--effort")
    assert effort_arguments() == ["--effort", "high"]


def test_drapeau_mal_forme_repli_defaut(monkeypatch, caplog):
    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "high")
    opencode_runner._effort_warnings.clear()
    for mauvais in ("variant", "--", "--va riant", "--x=y"):
        monkeypatch.setenv("OPENCODE_EFFORT_FLAG", mauvais)
        assert effort_arguments() == ["--variant", "high"], mauvais
    messages = [record.getMessage() for record in caplog.records]
    assert any("OPENCODE_EFFORT_FLAG" in message for message in messages)


# --- injection dans les commandes opencode --------------------------------------------------------------


def _fake_run_ai(monkeypatch, retour_stdout: str = "") -> list[list[str]]:
    captures: list[list[str]] = []

    def fake(cmd: list[str], **kwargs):
        captures.append(list(cmd))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=retour_stdout, stderr="")

    monkeypatch.setattr(opencode_runner, "_run_ai", fake)
    return captures


def test_run_task_recoit_le_drapeau_par_defaut(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("OPENCODE_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("OPENCODE_EFFORT_FLAG", raising=False)
    captures = _fake_run_ai(monkeypatch)
    code, _ = run_task(tmp_path, "fais la tâche", "fournisseur/modele", 60, tmp_path / "ia.log")
    assert code == 0
    cmd = captures[0]
    assert cmd[0:2] == ["opencode", "run"]
    assert "--variant" in cmd and "high" in cmd
    assert cmd[-2:] == ["--", "fais la tâche"]  # lot 82 : prompt EN DERNIER après « -- »
    assert cmd.index("--variant") == len(cmd) - 4  # [drapeau, valeur] juste avant « -- » <prompt>


def test_run_task_mode_commande_ecc(monkeypatch, tmp_path: Path):
    """Les revues/commandes ECC (lot 16/31) passent aussi par l'effort."""
    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "max")
    captures = _fake_run_ai(monkeypatch)
    run_task(
        tmp_path, "rapporte sur le diff", "fournisseur/modele", 60, tmp_path / "ecc.log",
        command="security",
    )
    cmd = captures[0]
    assert "--variant" in cmd and "max" in cmd
    assert cmd[cmd.index("--command") + 1] == "security"
    assert cmd.index("--variant") < cmd.index("--command")


def test_run_task_vide_sans_variable(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "")
    captures = _fake_run_ai(monkeypatch)
    run_task(tmp_path, "prompt", "fournisseur/modele", 60, tmp_path / "ia.log")
    assert "--variant" not in captures[0]


def test_run_task_drapeau_personnalise_traverse(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "high")
    monkeypatch.setenv("OPENCODE_EFFORT_FLAG", "--reasoning-effort")
    captures = _fake_run_ai(monkeypatch)
    run_task(tmp_path, "prompt", "fournisseur/modele", 60, tmp_path / "ia.log")
    assert captures[0][-4:-2] == ["--reasoning-effort", "high"]  # lot 82 : options avant « -- »
    assert captures[0][-2:] == ["--", "prompt"]


def test_generate_branch_name_recoit_le_drapeau(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("OPENCODE_REASONING_EFFORT", raising=False)
    captures = _fake_run_ai(monkeypatch, retour_stdout="Correction du footer")
    generate_branch_name(tmp_path, "footer de page", "fournisseur/modele")
    cmd = captures[0]
    assert "--variant" in cmd and "high" in cmd


# --- transport agent (lot 16) : l'argv passe tel quel ---------------------------------------------------


def test_transport_agent_accepte_le_drapeau(tmp_path: Path):
    cmd = ["opencode", "run", "prompt", "--model", "f/m", "--variant", "high"]
    payload = {"cmd": cmd, "cwd": str(tmp_path), "timeout": 60}
    valide, cwd, timeout, env, merge_stderr = agent_server.validate_request(payload, tmp_path)
    assert valide == cmd
    assert cwd == tmp_path
    assert timeout == 60.0
    assert env == {}
    assert merge_stderr is False


def test_transport_agent_refuse_toujours_les_hors_liste(tmp_path: Path):
    with pytest.raises(agent_server.BadRequest):
        agent_server.validate_request({"cmd": ["sh", "-c", "echo"], "cwd": str(tmp_path)}, tmp_path)


# --- --check-config -------------------------------------------------------------------------------------


def test_check_defaut(monkeypatch):
    monkeypatch.delenv("OPENCODE_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("OPENCODE_EFFORT_FLAG", raising=False)
    check = check_reasoning_effort()
    assert check.ok and not check.critical
    assert "--variant" in check.detail and "high" in check.detail


def test_check_personnalise(monkeypatch):
    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "max")
    check = check_reasoning_effort()
    assert "--variant max" in check.detail


def test_check_drapeau_personnalise(monkeypatch):
    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "high")
    monkeypatch.setenv("OPENCODE_EFFORT_FLAG", "--reasoning-effort")
    check = check_reasoning_effort()
    assert "--reasoning-effort high" in check.detail
    assert "OPENCODE_EFFORT_FLAG personnalisé" in check.detail


def test_check_drapeau_mal_forme_signale(monkeypatch):
    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "high")
    monkeypatch.setenv("OPENCODE_EFFORT_FLAG", "variant")
    check = check_reasoning_effort()
    assert "ignoré" in check.detail and "--variant" in check.detail


def test_check_vide_informatif(monkeypatch):
    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "")
    check = check_reasoning_effort()
    assert check.ok and not check.critical
    assert "aucun drapeau" in check.detail
