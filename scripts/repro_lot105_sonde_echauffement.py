#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 105, échauffement de la sonde étendu) — état lot 104.

Constat opérateur réel (`make smoke`, conteneur durci, machine hôte lente) :
la sonde « refus appliqués par opencode (repo sans config) » a dépassé 90 s
DEUX fois (« tentative 1/2 » puis « tentative 2/2 ») et a été condamnée
« non vérifiable » — échec fermé du smoke (« 💥 Au moins un test a échoué ») —
alors que la sonde suivante (« refus maintenus malgré un opencode.json
hostile ») répondait : le réchauffement effectif d'opencode finit par
aboutir, il a simplement dépassé 2 × 90 s. Chaque appel expiré a déjà écrit
une partie de l'initialisation sur disque : chaque tentative supplémentaire
est un échauffement — le lot 91 n'en avait prévu qu'une.

Prouve les 5 manques de l'état lot 104 :
  1. CHAUD-3E-APPEL — opencode qui ne répond qu'au TROISIÈME appel (le constat
     opérateur exact) : la sonde condamne « non vérifiable » au bout de deux
     tentatives au lieu de passer.
  2. CHAUD-4E-APPEL — opencode qui ne répond qu'au QUATRIÈME appel : même
     condamnation ; le lot 105 mesure exactement à cette borne.
  3. TENTATIVES-CITEES — opencode muet : le diagnostic parle « tentative 2/2 »
     sans jamais dire combien de tentatives le contrat accepte désormais.
  4. DUREE-ANNONCEE — le même diagnostic n'annonce ni le nombre total de
     tentatives ni la durée totale payée (l'opérateur ne sait pas combien de
     temps un opencode sain mais très lent peut encore prendre).
  5. ECHAUFF-MSG-ETENDU — chaque appel expiré s'imprime « tentative k/2 » : au
    -delà de deux appels l'opérateur ne verrait plus rien (silence total).

Exécution : python3 scripts/repro_lot105_sonde_echauffement.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/5 défauts prouvés — attendu 5/5 AVANT correctif (état lot 104),
            0/5 APRÈS.

Le faux opencode utilisé ici ne dort qu'une seconde contre un délai de sonde
de 0,5 s : le rapport de force est le même qu'en smoke réel (appel > délai),
sans payer 90 s par appel.
"""
from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else (os.environ.get("REPRO_ROOT") or Path(__file__).resolve().parent.parent)
).resolve()

DEFAUTS: list[str] = []


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[corrigé] {id_} : {preuve}")


# --- faux opencode (config réelle du pipeline, appels listés ralentis) --------

FAUX_OPENCODE = "\n".join([
    "#!/usr/bin/env python3",
    "import os, sys, time",
    'n = int(open(os.environ["FAUX_COMPTEUR"]).read() or "0") + 1',
    'open(os.environ["FAUX_COMPTEUR"], "w").write(str(n))',
    # accolades du set posées autour du placeholder (sinon : « if n in 1: » → TypeError)
    "if n in {" + "{APPELS_LENTS}" + "}:",
    '    sys.stderr.write("demarrage: initialisation du dossier de donnees\\n")',
    '    time.sleep(float(os.environ["FAUX_DODO"]))',
    'print(os.environ["FAUX_CONFIG"])',
])


def _fabrique_faux_opencode(appeles_lents: set[int]) -> Path:
    """Faux binaire opencode : réponses valides, sauf aux appels listés (lents)."""
    sys.path.insert(0, str(RACINE))
    import opencode_pipeline.agent_permissions as ap  # module de la racine sondée

    cfg = json.loads(ap.agent_permission_env({})[ap.OPENCODE_INLINE_CONFIG])
    rules_file = ap.agent_rules_path({})
    if rules_file is not None:
        cfg["instructions"] = [str(rules_file)]
    dossier = Path(tempfile.mkdtemp(prefix="repro-lot105-"))
    compteur = dossier / "appels"
    compteur.write_text("0", encoding="utf-8")
    script = dossier / "opencode-factice"
    script.write_text(FAUX_OPENCODE.replace("{APPELS_LENTS}", ",".join(map(str, sorted(appeles_lents)))),
                      encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    os.environ["FAUX_COMPTEUR"] = str(compteur)
    os.environ["FAUX_DODO"] = "1"
    os.environ["FAUX_CONFIG"] = json.dumps(cfg)
    return script


def _verifie(script: Path, capte_sortie: bool = False) -> tuple[list[tuple[str, bool | None, str]], str]:
    """Sonde la racine sondée avec le faux opencode ; capte_sortie : renvoie aussi
    les impressions d'échauffement (redirect_stdout — la sonde print direct)."""
    sys.path.insert(0, str(RACINE))
    import opencode_pipeline.agent_permissions as ap  # module de la racine sondée

    tampon = io.StringIO()
    if capte_sortie:
        with redirect_stdout(tampon):
            resultats = ap.verify_with_opencode(opencode_bin=str(script), timeout=0.5)
    else:
        resultats = ap.verify_with_opencode(opencode_bin=str(script), timeout=0.5)
    subprocess.run(["rm", "-rf", str(script.parent)], check=False)
    return resultats, tampon.getvalue()


# ------------------------------------------------------- 1. CHAUD-3E-APPEL
def repro_chaud_troisieme() -> None:
    """Deux appels expirés, le troisième répond : condamné au lieu de passer."""
    script = _fabrique_faux_opencode({1, 2})  # exactement le constat opérateur
    resultats, _ = _verifie(script)
    if not resultats:
        constat("CHAUD-3E-APPEL", True, "verify_with_opencode n'a rien renvoyé (module injoignable ?)")
        return
    label, ok, detail = resultats[0]
    if ok is None:
        constat(
            "CHAUD-3E-APPEL",
            True,
            f"deux appels expirés puis un appel qui répond → « non vérifiable » ({detail}) : "
            "la sonde condamne alors que le réchauffement effectif finit par aboutir "
            "(c'est exactement l'échec du smoke réel — la sonde suivante répondait)",
        )
    elif ok is True:
        constat(
            "CHAUD-3E-APPEL",
            False,
            f"deux appels expirés puis le troisième répond → « {label} » passe",
        )
    else:
        constat("CHAUD-3E-APPEL", True, f"résultat inattendu : ok={ok}, {detail}")


# ------------------------------------------------------- 2. CHAUD-4E-APPEL
def repro_chaud_quatrieme() -> None:
    """Trois appels expirés, le quatrième répond : condamné au lieu de passer."""
    script = _fabrique_faux_opencode({1, 2, 3})
    resultats, _ = _verifie(script)
    if not resultats:
        constat("CHAUD-4E-APPEL", True, "verify_with_opencode n'a rien renvoyé (module injoignable ?)")
        return
    label, ok, detail = resultats[0]
    if ok is None:
        constat(
            "CHAUD-4E-APPEL",
            True,
            f"trois appels expirés puis un appel qui répond → « non vérifiable » ({detail}) : "
            "le contrat ne couvre pas un réchauffement de trois délais",
        )
    elif ok is True:
        constat(
            "CHAUD-4E-APPEL",
            False,
            f"trois appels expirés puis le quatrième répond → « {label} » passe",
        )
    else:
        constat("CHAUD-4E-APPEL", True, f"résultat inattendu : ok={ok}, {detail}")


# ------------------------------- 3. TENTATIVES-CITEES et 4. DUREE-ANNONCEE
def repro_diagnostic() -> None:
    """Opencode muet : le diagnostic ne cite ni le nouveau contrat (tentatives)
    ni la durée totale payée."""
    script = _fabrique_faux_opencode({1, 2, 3, 4, 5, 6, 7, 8})  # 2 sondes × 4 tentatives
    resultats, _ = _verifie(script)
    if not resultats:
        constat("TENTATIVES-CITEES", True, "verify_with_opencode n'a rien renvoyé (module injoignable ?)")
        constat("DUREE-ANNONCEE", True, "verify_with_opencode n'a rien renvoyé (module injoignable ?)")
        return
    _, ok, detail = resultats[0]
    constat(
        "TENTATIVES-CITEES",
        ok is not None or "tentative 4/4" not in detail,
        f"diagnostic muet sur le contrat de tentatives ({detail}) : l'opérateur ne "
        "sait pas combien d'appels la sonde accepte de payer avant de condamner",
    )
    constat(
        "DUREE-ANNONCEE",
        ok is not None or "tentatives de" not in detail,
        f"diagnostic sans durée annoncée ({detail}) : ni le nombre total de "
        "tentatives, ni la durée totale — combien de temps un opencode sain mais "
        "très lent peut-il encore prendre ?",
    )


# ------------------------------------------------- 5. ECHAUFF-MSG-ETENDU
def repro_message_echauffement() -> None:
    """Les impressions d'échauffement s'arrêtent à « tentative 1/2 » : au-delà de
    deux appels, l'opérateur ne voit plus rien (silence total)."""
    script = _fabrique_faux_opencode({1, 2})
    _, sortie = _verifie(script, capte_sortie=True)
    if "tentative 1/4" not in sortie:
        constat(
            "ECHAUFF-MSG-ETENDU",
            True,
            f"impressions d'échauffement limitées à l'ancien contrat (reçu : "
            f"{sortie.strip()[:200] or 'rien'}) : au-delà de deux appels lents, plus "
            "aucun signal — un silence de 4 × 90 s sans newline est indiscernable "
            "d'un blocage",
        )
    else:
        constat(
            "ECHAUFF-MSG-ETENDU",
            False,
            "chaque appel expiré imprime « tentative k/4 — … échauffement » : le "
            "réchauffement est visible pendant qu'il avance",
        )


def main() -> int:
    print(f"Repro lot 105 sur : {RACINE}")
    repro_chaud_troisieme()
    repro_chaud_quatrieme()
    repro_diagnostic()
    repro_message_echauffement()
    total = len(DEFAUTS)
    print(f"\n{total}/5 défauts prouvés (attendu : 5/5 AVANT lot 105 = état lot 104, 0/5 APRÈS)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
