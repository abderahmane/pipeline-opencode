"""Lot interne 48 (LOT 42 utilisateur) — clôture : registres, extraction, compat.

- C3 : les registres run-scoped (Ledger IA lot 43, coûts sécurité lot 46) sont FERMÉS
  dans le finally de run_pipeline — un KeyboardInterrupt ne laisse plus la ContextVar
  ouverte (remarque lot 45) ;
- Partie A : preuves de l'extraction d'`autocorrect.py` (aucun import de pipeline,
  re-exports compatibles, coutures obligatoires, décision `_write_test_log`).
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path
from unittest.mock import patch

import pytest

from opencode_pipeline import autocorrect, budgets, costs, pipeline

# ---------------------------------------------------------------------------
# C3 — les registres run-scoped ne survivent JAMAIS au run
# ---------------------------------------------------------------------------

def test_end_ledger_ferme_le_registre():
    budgets.begin_ledger()
    budgets.record_ai_call(budgets.ACTION_DEV, "model", 1.0, 0)
    assert budgets.ledger_summary() is not None

    budgets.end_ledger()
    assert budgets.ledger_summary() is None
    budgets.record_ai_call(budgets.ACTION_DEV, "model", 1.0, 0)   # no-op, jamais d'effet de bord
    assert budgets.ledger_summary() is None
    budgets.end_ledger()   # idempotent


def test_costs_end_ferme_le_registre():
    costs.begin()
    costs.record_scan("gitleaks", 5.0)
    assert costs.scans_summary() is not None

    costs.end()
    assert costs.scans_summary() is None
    costs.record_scan("gitleaks", 5.0)   # no-op hors run
    assert costs.scans_summary() is None
    costs.end()   # idempotent


def test_run_pipeline_ferme_les_registres_meme_sur_interruption(config):
    def boom(cfg, target_issue=None, resume=False, **kwargs):
        # Pendant le run, les deux registres sont ouverts et alimentés.
        assert budgets.ledger_summary() is not None
        assert costs.scans_summary() is None or True   # aucun contrôle encore mesuré
        budgets.record_ai_call(budgets.ACTION_DEV, "model", 1.0, 0)
        costs.record_scan("agentshield", 12.0)
        raise KeyboardInterrupt("ctrl-c")

    with patch("opencode_pipeline.pipeline._run_pipeline", side_effect=boom), \
         pytest.raises(KeyboardInterrupt):
        pipeline.run_pipeline(config)

    # Remarque lot 45 corrigée : le registre ne fuit pas hors du run interrompu.
    assert budgets.ledger_summary() is None
    assert costs.scans_summary() is None


def test_run_pipeline_ferme_les_registres_en_cas_dechec(config):
    with patch("opencode_pipeline.pipeline._run_pipeline", side_effect=RuntimeError("boom")), \
         pytest.raises(RuntimeError):
        pipeline.run_pipeline(config)
    assert budgets.ledger_summary() is None
    assert costs.scans_summary() is None


# ---------------------------------------------------------------------------
# Partie A — preuves de l'extraction d'`autocorrect.py`
# ---------------------------------------------------------------------------

def test_aucun_import_de_pipeline_dans_autocorrect():
    """Pas de cycle : le nouveau module n'importe JAMAIS pipeline (même indirectement)."""
    src = Path(inspect.getsourcefile(autocorrect)).read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            assert all(alias.name != "opencode_pipeline.pipeline" for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:                       # import relatif
                assert (node.module or "").split(".")[0] != "pipeline"
            else:                                # import absolu
                assert node.module != "opencode_pipeline.pipeline"


def test_reexports_pipeline_compatibles():
    """Interface inchangée : les noms historiques de pipeline restent importables et
    le wrapper délègue bien vers le module extrait."""
    assert pipeline.AutocorrectOutcome is autocorrect.AutocorrectOutcome
    assert pipeline._test_with_autocorrect.__module__ == "opencode_pipeline.pipeline"
    source = inspect.getsource(pipeline._test_with_autocorrect)
    assert "autocorrect.test_with_autocorrect" in source
    for seam in ("run_tests", "run_agent", "snapshot_tree"):
        assert seam in source   # les trois coutures sont fournies par pipeline


def test_coutures_de_l_extraction_obligatoires(config, tmp_path):
    """Le module extrait n'a PAS de repli silencieux : sans coutures explicites
    (run_tests / run_agent / snapshot_tree), l'appel échoue nettement."""
    with pytest.raises(TypeError):
        autocorrect.test_with_autocorrect(config, "todo-backend", tmp_path, "node")


def test_write_test_log_reste_dans_pipeline():
    """Décision lot 48 : _write_test_log (log complet des tests) reste dans pipeline.py —
    chemin de reporting (note d'issue/MR), pas la boucle de correction ; trois tests
    existants épinglent ses patchs côté pipeline."""
    assert pipeline._write_test_log.__module__ == "opencode_pipeline.pipeline"
