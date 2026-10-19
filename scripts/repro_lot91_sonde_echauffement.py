#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 91, sonde de permissions et échauffement opencode) — état lot 90.

Constat réel : le build de l'image durcie sur GitHub Actions a échoué à l'étape
16/16 (`smoke_test.py --permissions --mode strict`) — « `opencode debug config`
impossible : ... timed out after 90 seconds » sur la sonde « repo sans config »,
alors que la sonde suivante « refus maintenus malgré un opencode.json hostile »
passait en quelques secondes. Cause : le premier lancement complet d'opencode
dans une image fraîche (initialisation de son dossier de données, chargement du
plugin ECC) dépasse le délai ; une fois chaud, tout passe. Un timeout du premier
appel n'est donc pas un verdict — et le build paie un échec fermé pour rien.

Prouve les 3 manques de l'état lot 90 :
  1. REESSAI — _probe rend son verdict au premier timeout : aucun réessai alors
     que l'appel suivant, réchauffé, aurait passé (c'est exactement ce que le
     build réel a montré).
  2. ECHAUFF-DF — le Dockerfile ne réchauffe pas opencode avant la sonde : le
     premier lancement complet paie son initialisation DANS le délai de 90 s de
     la sonde, au lieu d'une étape sans délai qui reste dans la couche.
  3. DIAG — le diagnostic d'échec est le brut subprocess (« Command ... timed
     out after 90 seconds ») : rien ne dit ni combien de tentatives ont eu lieu,
     ni qu'un réchauffement rendrait l'appel rapide — et le stderr écrit avant
     le blocage est perdu (pipe capturé, perdu par subprocess.run sur POSIX).

Exécution : python3 scripts/repro_lot91_sonde_echauffement.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/3 défauts prouvés — attendu 3/3 AVANT correctif, 0/3 APRÈS.

Le faux opencode utilisé ici ne dort que 3 s contre un délai de sonde de 0,5 s :
le rapport de force est le même qu'en build réel (premier appel > délai), sans
payer 90 s par appel.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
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


# --- faux opencode (config réelle du pipeline, premier appel ralenti) ----------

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
    dossier = Path(tempfile.mkdtemp(prefix="repro-lot91-"))
    compteur = dossier / "appels"
    compteur.write_text("0", encoding="utf-8")
    script = dossier / "opencode-factice"
    script.write_text(FAUX_OPENCODE.replace("{APPELS_LENTS}", ",".join(map(str, sorted(appeles_lents)))),
                      encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    os.environ["FAUX_COMPTEUR"] = str(compteur)
    os.environ["FAUX_DODO"] = "3"
    os.environ["FAUX_CONFIG"] = json.dumps(cfg)
    return script


def _verifie(script: Path) -> list[tuple[str, bool | None, str]]:
    sys.path.insert(0, str(RACINE))
    import opencode_pipeline.agent_permissions as ap  # module de la racine sondée

    resultats = ap.verify_with_opencode(opencode_bin=str(script), timeout=1)
    subprocess.run(["rm", "-rf", str(script.parent)], check=False)
    return resultats


# ---------------------------------------------------------------- 1. REESSAI
def repro_reessai() -> None:
    """Timeout du premier appel : verdict immédiat au lieu d'un réessai."""
    script = _fabrique_faux_opencode({1})  # seul le tout premier appel est lent
    resultats = _verifie(script)
    if not resultats:
        constat("REESSAI", True, "verify_with_opencode n'a rien renvoyé (module injoignable ?)")
        return
    label, ok, detail = resultats[0]
    if ok is None and "timed out" in detail:
        constat(
            "REESSAI",
            True,
            f"premier appel expiré → verdict « non vérifiable » immédiat ({detail}) : "
            "aucun réessai alors que l'appel suivant, réchauffé, passe "
            "(c'est exactement l'échec du build réel)",
        )
    elif ok is True:
        constat(
            "REESSAI",
            False,
            f"premier appel expiré puis réessai réussi → « {label} » passe",
        )
    else:
        constat("REESSAI", True, f"résultat inattendu : ok={ok}, {detail}")


# ---------------------------------------------------------- 2. ECHAUFF-DF
def repro_echauffement_dockerfile() -> None:
    dockerfile = RACINE / "Dockerfile"
    if not dockerfile.is_file():
        constat("ECHAUFF-DF", True, f"{dockerfile} absent : pas d'échauffement possible")
        return
    texte = dockerfile.read_text("utf-8")
    echauffement = "RUN opencode debug config >/dev/null 2>&1 || true"
    sonde = texte.find("smoke_test.py --permissions")
    position = texte.find(echauffement)
    if position == -1 or sonde == -1 or position > sonde:
        constat(
            "ECHAUFF-DF",
            True,
            "aucune étape d'échauffement de opencode avant la sonde de permissions : "
            "le premier lancement complet paie son initialisation (dossier de "
            "données, plugin ECC) DANS le délai de 90 s de la sonde",
        )
    else:
        constat(
            "ECHAUFF-DF",
            False,
            "étape d'échauffement sans délai (`|| true`) avant la sonde : "
            "l'initialisation prend le temps qu'il faut et reste dans la couche",
        )


# ---------------------------------------------------------------- 3. DIAG
def repro_diagnostic() -> None:
    """Diagnostic du timeout : brut subprocess, stderr perdu, rien sur l'échauffement."""
    script = _fabrique_faux_opencode({1, 2, 3, 4, 5})  # tous les appels sont lents
    resultats = _verifie(script)
    if not resultats:
        constat("DIAG", True, "verify_with_opencode n'a rien renvoyé (module injoignable ?)")
        return
    _, _ok, detail = resultats[0]
    if "échauffement" not in detail:
        constat(
            "DIAG",
            True,
            f"diagnostic sans information exploitable ({detail}) : ni le nombre de "
            "tentatives, ni le stderr écrit avant le blocage (perdu dans un pipe "
            "capturé sur POSIX), ni le fait qu'un réchauffement rendrait l'appel rapide",
        )
    else:
        constat(
            "DIAG",
            False,
            "diagnostic complet : tentatives, échauffement et stderr du blocage",
        )


def main() -> int:
    print(f"Repro lot 91 sur : {RACINE}")
    repro_reessai()
    repro_echauffement_dockerfile()
    repro_diagnostic()
    total = len(DEFAUTS)
    print(f"\n{total}/3 défauts prouvés (attendu : 3/3 AVANT lot 91, 0/3 APRÈS)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
