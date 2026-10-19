#!/usr/bin/env python3
"""Reproduction préalable du lot 81 — smoke test, barrière de publication, outils npm.

Exécuté sur le code D'AVANT correctif, il prouve les quatre constats mesurables :
  1. smoke_test : un opencode faux qui échoue partout sauf --version laisse la sonde
     « tout passe » (les résultats None sont affichés « non vérifiable » sans échec) ;
  2. publish_gate.classify_path classe AGENTS.md / opencode.json / .mcp.json /
     .opencode/... en « code » ordinaire (la barrière les publie) ;
  3. sync-args.js --check ignore un ARG dupliqué (ARG ECC_VERSION=0.0.0 ajouté après
     le vrai) — sortie 0 ;
  4. compare-lock.js : un lockfileVersion différent ou une dépendance indirecte
     modifiée passent (sortie 0), un simple réordonnancement alerte à tort (sortie 1).

Après correctif : 1 → échec, 2 → config_agent, 3 → sortie 1, 4 → sorties inversées.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path("/home/z/my-project/build_user_zip/merged")
OUTILS = REPO / "docker" / "npm-tools"


def constat_1_smoke() -> bool:
    """True si le défaut est PRÉSENT (sonde permissive)."""
    sys.path.insert(0, str(REPO))
    import opencode_pipeline.agent_permissions as ap
    import smoke_test

    ap.verify_with_opencode = lambda **_: [  # type: ignore[method-assign]
        ("refus appliqués par opencode (repo sans config)", None,
         "`opencode debug config` a échoué (code 1)"),
        ("refus maintenus malgré un opencode.json hostile", None,
         "`opencode debug config` a échoué (code 1)"),
    ]
    return smoke_test.run_permission_probe(strict=True)


def constat_2_barriere() -> list[str]:
    """Catégories actuelles des fichiers de config d'agent."""
    sys.path.insert(0, str(REPO))
    from opencode_pipeline.publish_gate import classify_path

    return [classify_path(p, "M")[0] for p in
            ("AGENTS.md", "opencode.json", ".mcp.json", ".opencode/agent/revue.md")]


def constat_3_sync_args(tmp: Path) -> int:
    """Code de sortie de sync-args --check face à un ARG dupliqué.

    Les ARG portent les VRAIES valeurs du lockfile : la seule anomalie du
    Dockerfile est le doublon « ARG ECC_VERSION=0.0.0 »."""
    lock = json.loads((OUTILS / "package-lock.json").read_text(encoding="utf-8"))
    paquets = lock["packages"]
    valeurs = {
        "OPENCODE_AI_VERSION": paquets["node_modules/opencode-ai"]["version"],
        "OPENCODE_AI_SHA512": paquets["node_modules/opencode-ai"]["integrity"],
        "ECC_VERSION": paquets["node_modules/ecc-universal"]["version"],
        "ECC_SHA512": paquets["node_modules/ecc-universal"]["integrity"],
        "AGENTSHIELD_VERSION": paquets["node_modules/ecc-agentshield"]["version"],
        "AGENTSHIELD_SHA512": paquets["node_modules/ecc-agentshield"]["integrity"],
    }
    lignes = "".join(f"ARG {nom}={valeur}\n" for nom, valeur in valeurs.items())
    dockerfile = tmp / "Dockerfile"
    dockerfile.write_text(
        "FROM node\n" + lignes + "ARG ECC_VERSION=0.0.0\n"   # piège : doublon juste après
        "RUN npm ci\n", encoding="utf-8")
    r = subprocess.run(
        ["node", str(OUTILS / "sync-args.js"), "--check",
         str(OUTILS / "package-lock.json"), str(dockerfile)],
        capture_output=True, text=True)
    if r.returncode == 0:
        print("  (sync-args n'a rien vu :)", (r.stdout or r.stderr).strip()[:120])
    else:
        print("  (sync-args a signalé :", (r.stdout or r.stderr).strip()[:200], ")")
    return r.returncode


def _lock(tmp: Path, nom: str, mutateur) -> Path:
    donnees = json.loads((OUTILS / "package-lock.json").read_text(encoding="utf-8"))
    mutateur(donnees)
    cible = tmp / nom
    cible.write_text(json.dumps(donnees, indent=2), encoding="utf-8")
    return cible


def constat_4_compare_lock(tmp: Path) -> dict[str, int]:
    """Sorties de compare-lock face à trois changements réels + un réordonnancement."""
    def _version(d):
        d["lockfileVersion"] = 2

    def _dep_indirecte(d):
        entrees = d["packages"]
        cles = [k for k in entrees if k not in ("", "node_modules/opencode-ai",
                                                "node_modules/ecc-universal",
                                                "node_modules/ecc-agentshield")]
        for k in cles:
            if isinstance(entrees[k].get("dependencies"), dict) and entrees[k]["dependencies"]:
                premier = next(iter(entrees[k]["dependencies"]))
                entrees[k]["dependencies"][premier] = "^9.9.9"
                return
        raise RuntimeError("aucune dépendance indirecte à muter")

    def _reordonne(d):
        d["packages"][""]["dependencies"] = dict(
            reversed(list(d["packages"][""]["dependencies"].items())))

    resultats = {}
    for nom, mute in (("lockfileVersion", _version),
                      ("dependance_indirecte", _dep_indirecte),
                      ("reordonnancement", _reordonne)):
        commis = _lock(tmp, f"commis-{nom}.json", lambda d: None)
        recalcule = _lock(tmp, f"recalcule-{nom}.json", mute)
        r = subprocess.run(["node", str(OUTILS / "compare-lock.js"),
                            str(commis), str(recalcule)], capture_output=True, text=True)
        resultats[nom] = r.returncode
    return resultats


def main() -> int:
    print("— Constat 1 : smoke_test, sonde avec un opencode qui échoue partout sauf --version")
    tout_passe = constat_1_smoke()
    print(f"  run_permission_probe(strict=True) → {tout_passe} "
          f"({'DÉFAUT PRÉSENT : « tout passe »' if tout_passe else 'échec fermé (corrigé)'})")
    print("— Constat 2 : classify_path sur la config d'agent")
    cats = constat_2_barriere()
    defect2 = all(c == "code" for c in cats)
    print(f"  {[c for c in cats]} ({'DÉFAUT PRÉSENT : code ordinaire' if defect2 else 'config_agent (corrigé)'})")
    with tempfile.TemporaryDirectory(prefix="repro-lot81-") as brut:
        tmp = Path(brut)
        print("— Constat 3 : sync-args --check avec ARG ECC_VERSION dupliqué")
        code_sync = constat_3_sync_args(tmp)
        print(f"  sortie {code_sync} ({'DÉFAUT PRÉSENT : doublon invisible' if code_sync == 0 else 'doublon signalé (corrigé)'})")
        print("— Constat 4 : compare-lock.js face aux changements réels et au réordonnancement")
        res = constat_4_compare_lock(tmp)
        for nom, sortie in res.items():
            verdict = ("DÉFAUT PRÉSENT : changement réel invisible" if sortie == 0 and nom != "reordonnancement"
                       else "alerte à tort (défaut d'origine)" if sortie == 1 and nom == "reordonnancement"
                       else "corrigé")
            print(f"  {nom} → sortie {sortie} ({verdict})")
        defects = [tout_passe, defect2, code_sync == 0,
                   res["lockfileVersion"] == 0 or res["dependance_indirecte"] == 0,
                   res["reordonnancement"] == 1]
    print(f"\nDéfauts présents : {sum(1 for d in defects if d)}/5 (attendu avant correctif : 5)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
