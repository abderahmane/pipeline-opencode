"""Lot 91 : la sonde de permissions survit à l'échauffement du premier lancement.

Constat réel (build de l'image durcie sur GitHub Actions, étape 16/16) : le
premier `opencode debug config` d'une image fraîche a dépassé les 90 s du délai
de la sonde (« timed out after 90 seconds ») et le build a échoué « non
vérifiable », alors que la sonde suivante passait en quelques secondes — le
premier appel avait déjà écrit l'initialisation sur disque (dossier de données
de opencode, chargement du plugin ECC). Correctifs du lot : réessais après
timeout dans _probe (le premier appel sert d'échauffement — deux tentatives
au lot 91, étendues à quatre au lot 105 : chaque appel expiré échauffe le
suivant, le dernier mesure) et étape d'échauffement bornée dans le
Dockerfile avant la sonde strict.

Les tests n'appellent JAMAIS le vrai opencode : un faux binaire exécutable
(scripts Python temporaires) simule le premier appel lent via un compteur
d'appels partagé par fichier, et la config résolue est la config inline réelle
du pipeline complétée des instructions — exactement ce qu'un opencode sain
renvoie.
"""
from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import pytest

from opencode_pipeline.agent_permissions import (
    OPENCODE_INLINE_CONFIG,
    agent_permission_env,
    agent_rules_path,
    verify_with_opencode,
)

# Lot 105 : 1 s au lieu de 3 s — la boucle porte désormais quatre tentatives par
# sonde, le test « toujours lent » dormirait 24 s avec l'ancienne valeur. Toujours
# plus long que le timeout des tests (0,5 s) : le rapport de force est intact.
DODO = 1

FAUX_OPENCODE = "\n".join([
    "#!/usr/bin/env python3",
    "import json, os, sys, time",
    'n = int(open(os.environ["FAUX_COMPTEUR"]).read() or "0") + 1',
    'open(os.environ["FAUX_COMPTEUR"], "w").write(str(n))',
    "if n in {" + "{APPELS_LENTS}" + "}:",
    '    sys.stderr.write("demarrage: initialisation du dossier de donnees\\n")',
    '    time.sleep(float(os.environ["FAUX_DODO"]))',
    'print(os.environ["FAUX_CONFIG"])',
])


@pytest.fixture()
def faux_opencode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Fabrique un faux binaire opencode ; renvoie (chemin, chemin du compteur)."""
    compteur = tmp_path / "appels"
    compteur.write_text("0", encoding="utf-8")

    def _fabrique(appeles_lents: set[int], config: dict[str, Any] | None = None) -> Path:
        cfg = json.loads(agent_permission_env({})[OPENCODE_INLINE_CONFIG])
        rules_file = agent_rules_path({})
        if rules_file is not None:
            cfg["instructions"] = [str(rules_file)]
        if config is not None:
            cfg = config
        script = tmp_path / "faux-opencode"
        script.write_text(FAUX_OPENCODE.replace("{APPELS_LENTS}", ",".join(map(str, sorted(appeles_lents)))),
                          encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        monkeypatch.setenv("FAUX_COMPTEUR", str(compteur))
        monkeypatch.setenv("FAUX_DODO", str(DODO))
        monkeypatch.setenv("FAUX_CONFIG", json.dumps(cfg))
        return script

    return _fabrique, compteur


def _compteur(compteur: Path) -> int:
    return int(compteur.read_text(encoding="utf-8") or "0")


def test_premier_appel_lent_reussi_apres_reessai(faux_opencode, monkeypatch):
    """Le cas du build réel : appel 1 expiré, appel 2 rapide → la sonde doit passer."""
    fabrique, compteur = faux_opencode
    script = fabrique({1})  # seul le tout premier appel est lent
    resultats = verify_with_opencode(opencode_bin=str(script), timeout=0.5)
    assert len(resultats) == 2
    assert resultats[0][1] is True, resultats[0][2]
    assert resultats[1][1] is True, resultats[1][2]
    # sonde 1 : 2 appels (échauffement + mesure) ; sonde 2 : 1 appel, non ralenti
    assert _compteur(compteur) == 3


def test_timeout_permanent_echec_ferme_avec_diagnostic(faux_opencode):
    """TOUTES les tentatives expirées restent un échec (lot 81 maintenu), avec un
    diagnostic qui dit l'échauffement et le nombre de tentatives — quatre
    depuis le lot 105 (garde réalignée : elle continue de verrouiller)."""
    fabrique, compteur = faux_opencode
    script = fabrique({1, 2, 3, 4, 5, 6, 7, 8})  # tous les appels lents (2 sondes × 4 tentatives, lot 105)
    resultats = verify_with_opencode(opencode_bin=str(script), timeout=0.5)
    assert len(resultats) == 2
    for label, ok, detail in resultats:
        assert ok is None, label
        assert "tentative 4/4" in detail
        assert "échauffement" in detail
        assert "timed out after" not in detail  # plus le brut subprocess
    assert _compteur(compteur) == 8  # 4 tentatives par sonde (lot 105)


def test_stderr_du_blocage_present_dans_le_diagnostic(faux_opencode):
    """Ce que opencode a écrit sur stderr avant de bloquer aide au diagnostic
    (fichier, pas pipe : sur POSIX le contenu d'un pipe est perdu au timeout)."""
    fabrique, _compteur = faux_opencode
    script = fabrique({1, 2, 3, 4, 5})
    resultats = verify_with_opencode(opencode_bin=str(script), timeout=0.5)
    _, _, detail = resultats[0]
    assert "stderr : demarrage: initialisation" in detail


def test_dockerfile_echauffe_opencode_avant_la_sonde():
    """L'étape d'échauffement (bornée, consultative) précède la sonde
    strict, qui reste l'autorité du build."""
    dockerfile = Path(__file__).resolve().parent.parent / "Dockerfile"
    if not dockerfile.is_file():  # image de test : le Dockerfile n'y est pas copié
        return
    texte = dockerfile.read_text("utf-8")
    echauffement = 'RUN python3 smoke_test.py --warmup "$OPENCODE_WARMUP_SECONDS"'
    assert echauffement in texte
    assert "ARG OPENCODE_WARMUP_SECONDS=180" in texte
    assert texte.index(echauffement) < texte.index("smoke_test.py --permissions")
    assert "ARG PERMISSIONS_PROBE=strict" in texte  # la sonde reste l'autorité


def test_timeout_du_git_init_non_concerne():
    """Le réessai ne concerne que opencode : git init conserve son délai propre
    (30 s) et son échec reste immédiat — aucune boucle dessus."""
    import inspect

    from opencode_pipeline import agent_permissions as ap
    source = inspect.getsource(ap._probe)
    assert source.count("git\", \"init") == 1
    assert "timeout=30" in source
