"""Lot 105 : l'échauffement de la sonde de permissions s'étend à quatre tentatives.

Constat opérateur réel (`make smoke`, machine hôte lente) : la sonde « refus
appliqués par opencode (repo sans config) » a dépassé 90 s DEUX fois —
« tentative 1/2 » puis « tentative 2/2 » — et a été condamnée « non
vérifiable » (échec fermé du smoke), alors que la sonde suivante (« refus
maintenus malgré un opencode.json hostile ») répondait : le réchauffement
effectif d'opencode finit par aboutir, il a simplement dépassé 2 × 90 s.
Chaque appel expiré a déjà écrit une partie de l'initialisation sur disque :
chaque tentative supplémentaire est un échauffement. Correctif : la boucle de
_probe porte quatre tentatives (_ESSAIS_SONDE) — les trois premières
échauffent, la quatrième mesure ; la nature du verdict ne change pas (opencode
muet après 4 × timeout s : « non vérifiable », échec fermé lot 81 ; échec
rapide code != 0 : immédiat, aucune boucle dessus).

Les tests n'appellent JAMAIS le vrai opencode : même mécanique que le lot 91
(fixture faux_opencode réimportée de test_lot91_sonde_echauffement, motif lot
103 « un seul helper »), un faux binaire exécutable simule les appels lents
via un compteur d'appels partagé par fichier, et la config résolue est la
config inline réelle du pipeline complétée des instructions — exactement ce
qu'un opencode sain renvoie.
"""
from __future__ import annotations

import inspect
import stat

from test_lot91_sonde_echauffement import _compteur
from test_lot91_sonde_echauffement import faux_opencode as _fixture_faux_opencode

from opencode_pipeline.agent_permissions import _ESSAIS_SONDE, verify_with_opencode

# Lot 105 : la fixture du lot 91 est réexportée sous son nom d'origine (motif
# lot 103 : un seul helper) ; l'affectation rend l'usage visible pour ruff —
# une fixture pytest est résolue par le nom du paramètre de test, que l'analyse
# statique ne compte pas comme une utilisation de l'import.
faux_opencode = _fixture_faux_opencode

# Un opencode malade meurt vite (code 1) : le diagnostic « a échoué (code 1) »
# doit arriver au PREMIER appel — les lots 81/94 le veulent sans réessais.
FAUX_ECHOUANT = "\n".join([
    "#!/usr/bin/env python3",
    "import os, sys",
    'n = int(open(os.environ["FAUX_COMPTEUR"]).read() or "0") + 1',
    'open(os.environ["FAUX_COMPTEUR"], "w").write(str(n))',
    "sys.stderr.write('erreur plugin: impossible de charger\\n')",
    "sys.exit(1)",
])


def test_chaud_au_troisieme_appel_les_deux_sondes_passent(faux_opencode):
    """Le constat opérateur exact : deux appels expirés (2 × délai), le troisième
    répond → les DEUX sondes passent (la condamnation du lot 104 est révolue)."""
    fabrique, compteur = faux_opencode
    script = fabrique({1, 2})  # les deux premiers appels sont lents (échauffements)
    resultats = verify_with_opencode(opencode_bin=str(script), timeout=0.5)
    assert len(resultats) == 2
    assert resultats[0][1] is True, resultats[0][2]
    assert resultats[1][1] is True, resultats[1][2]
    # sonde 1 : 3 appels (2 échauffements + mesure) ; sonde 2 : 1 appel, déjà chaud
    assert _compteur(compteur) == 4


def test_chaud_au_quatrieme_appel_la_derniere_tentative_mesure(faux_opencode):
    """Trois échauffements expirés, la quatrième tentative (la dernière) répond :
    la sonde passe exactement à la borne du nouveau contrat."""
    fabrique, compteur = faux_opencode
    script = fabrique({1, 2, 3})
    resultats = verify_with_opencode(opencode_bin=str(script), timeout=0.5)
    assert resultats[0][1] is True, resultats[0][2]
    assert resultats[1][1] is True, resultats[1][2]
    assert _compteur(compteur) == 5  # 4 appels sonde 1 + 1 appel sonde 2


def test_muet_apres_quatre_tentatives_reste_echec_ferme(faux_opencode):
    """Opencode qui ne répond JAMAIS : « non vérifiable » après les quatre
    tentatives (échec fermé lot 81 — l'extension n'ouvre aucune brèche), avec
    un diagnostic qui dit combien de tentatives et quelle durée totale."""
    fabrique, compteur = faux_opencode
    script = fabrique({1, 2, 3, 4, 5, 6, 7, 8})  # 2 sondes × 4 tentatives
    resultats = verify_with_opencode(opencode_bin=str(script), timeout=0.5)
    for label, ok, detail in resultats:
        assert ok is None, label
        assert "tentative 4/4" in detail
        assert "4 tentatives de 0.5 s" in detail
        assert "échauffement" in detail
    assert _compteur(compteur) == 8


def test_chaque_echauffement_est_imprime(faux_opencode, capsys):
    """Chaque appel expiré avant le dernier imprime son échauffement
    (« tentative k/N ») : l'opérateur voit le réchauffement avancer au lieu
    d'un silence de 4 × 90 s."""
    fabrique, _compteur = faux_opencode
    script = fabrique({1, 2})  # sonde 1 : deux échauffements puis mesure
    resultats = verify_with_opencode(opencode_bin=str(script), timeout=0.5)
    assert resultats[0][1] is True
    sorti = capsys.readouterr().out
    assert "tentative 1/4" in sorti and "échauffement" in sorti
    assert "tentative 2/4" in sorti
    assert "tentative 3/4" not in sorti  # la 3e tentative répond : rien n'est imprimé


def test_echec_rapide_code_1_reste_immediat(faux_opencode):
    """Un opencode qui meurt vite (code 1) n'est PAS réessayé : le diagnostic
    « a échoué (code 1) » arrive au premier appel (lots 81/94 — un opencode
    défaillant est détecté sans attendre quatre délais)."""
    fabrique, compteur = faux_opencode
    script = fabrique(set())  # pose FAUX_COMPTEUR etc., binaire sain en place
    script.write_text(FAUX_ECHOUANT, encoding="utf-8")  # le même binaire devient malade
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    resultats = verify_with_opencode(opencode_bin=str(script), timeout=0.5)
    label, ok, detail = resultats[0]
    assert ok is None, (label, detail)
    assert "a échoué (code 1)" in detail
    assert "stderr : erreur plugin" in detail
    assert _compteur(compteur) == 2  # 1 appel PAR sonde (2 sondes) : aucune boucle sur un échec rapide


def test_verrous_structurels_de_la_boucle_etendue():
    """La constante vaut 4, le délai par défaut reste 90 s et la boucle de _probe
    s'appuie dessus : réduire les tentatives ou le délai doit casser CE test."""
    from opencode_pipeline import agent_permissions as ap

    assert _ESSAIS_SONDE == 4
    signature = inspect.signature(ap.verify_with_opencode)
    assert signature.parameters["timeout"].default == 90
    source = inspect.getsource(ap._probe)
    assert "range(1, _ESSAIS_SONDE + 1)" in source
    assert "Lot 105" in source  # le commentaire qui dit pourquoi
