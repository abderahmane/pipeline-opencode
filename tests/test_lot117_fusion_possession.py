"""Lot 117 — fusion du pipeline.yml corrigé SUR GitHub avec l'état lot 115
de l'opérateur (possession cgroup).

Constat opérateur : le lot 115 (possession du sous-arbre cgroup) a été
appliqué chez lui, et .github/workflows/pipeline.yml a été corrigé
directement sur GitHub (avec Copilot, validé sur un run réel — « les configs
sont bons »). La fusion prend le zip lot 115 comme RÉFÉRENCE et le fichier
GitHub comme référence pour les étapes cgroup/preuve/auth, avec :

  (A) la fermeture des QUATRE régressions Copilot (déjà prouvée au lot 116 de
      l'atelier, ré-appliquée ici — invisibles de la suite d'alors) :
  1. SONDE-FILTRE-DANS-BOUCLE : la définition d'autorise ET le filtre étaient
     re-indentés DANS la boucle for du heredoc PYSONDE — filtrage cumulatif
     sur ensembles PARTIELS : une issue appariée par une entrée ultérieure
     était écartée pour toujours par une entrée antérieure (sonde plus
     restrictive que l'autorité aval → heures entières sautées, le poller ne
     rattrape pas). Les cas de parité lot 109 (portés ici) attrapent le
     défaut ; ce module EXÉCUTE le filtre du workflow sur les mêmes cas et
     prouve par une copie fidèle de la régression qu'ils la verrouillent.
  2. GATE-RESOLVE : l'étape « Lance le pipeline » portait
     `todo != 'resolve'` — TOUJOURS vrai : elle serait partie MÊME quand la
     sonde saute le run, avec docker-compose.egress.yml absent (checkout
     sauté) → job rouge CHAQUE heure, sans rien à faire.
  3. REMÈDE-TRONQUÉ : le message « service 'pipeline' ABSENT … » finissait par
     « la preuve app[...] » — un artefact de copier-coller, remède illisible.
  4. SECRET-DANS-ARGV : l'étape auth écrivait via
     `sudo sh -c "printf '%s' \"$OPENCODE_AUTH_JSON\" …"` — le secret,
     interpolé dans la chaîne -c, apparaissait dans /proc/<pid>/cmdline
     (lisible par tous), contre la règle d'en-tête du workflow lui-même.
     L'écriture passe par un fichier provisoire dans RUNNER_TEMP (hors
     workspace, jamais uploadé) + `sudo install`.

  (B) la RÉINTÉGRATION des garanties lot 115 que le fichier GitHub ne portait
      pas (il dérive d'un état antérieur au lot 115) :
  5. GARDIEN + VÉRIFICATION : matérialisation DURABLE de la slice
     (systemd-run --slice, gardien opencode-agent-keeper — qui REMPLACE la
     matérialisation fragile « systemctl start ») puis VÉRIFICATION
     fail-closed du chown (stat lu en retour, ::error:: + exit 1) ;
  6. MAILLON 1 BIS : ré-affirmation de la possession côté hôte (chown
     répertoire + cgroup.procs puis lecture stat, refus nommé) juste avant la
     sonde conteneur ;
  7. POSSESSION CONTENEUR : la sonde heredoc PYPREUVE appelle
     cgroups.possession_montage() sur PIPELINE_CGROUP_ROOT et sort en exit 4
     NOMMÉ (POSSESSION) entre le placement (3) et l'attach (1) — verdicts
     PAR MAILLON, succès aussi nommé ;
  8. le correctif opérateur lui-même reste verrouillé : slice SANS TIRET
     surchargée au niveau du job, chemins opencode dans le workspace, preuve
     par heredocs quotés (PARENT_ATTENDU par l'environnement), diagnostics
     hôte sur tout échec.

Hermétique : lecture du workflow (lecteur lot 102, sans dépendance YAML),
extraction des heredocs, exécutions subprocess locales — AUCUNE dépendance à
docker, root, sudo ni réseau.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from test_lot101_workflow_pipeline_env import _lire_workflow

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "pipeline.yml"
COMPOSE_EGRESS = REPO / "docker-compose.egress.yml"

SLICE = "opencodeagent.slice"


def texte_workflow() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def workflow_parse() -> dict:
    return _lire_workflow(WORKFLOW)


def etape_par_nom(workflow: dict, prefixe: str) -> dict:
    trouves = [s for s in workflow["jobs"]["pipeline"]["steps"] if s.get("name", "").startswith(prefixe)]
    assert trouves, f"étape introuvable : {prefixe}"
    return trouves[0]


def bloc_heredoc_run(run: str, nom: str) -> str:
    """Le corps d'un hérédoc QUOTÉ d'un bloc run (déjà dédenté par YAML)."""
    marqueur = f"<< '{nom}'"
    debut = run.index(marqueur)
    debut = run.index("\n", debut) + 1
    fin = run.index(f"\n{nom}\n", debut)
    corps = run[debut:fin]
    assert corps.strip(), f"hérédoc {nom} vide"
    return corps


# --- 1. La régression sonde : le filtre est HORS de la boucle ----------------------


def _executer_filtre(corps: str, issues: list, allowed: str) -> str:
    """Exécute un corps de filtre PYSONDE sur un fichier réponse — le même
    contrat que le run réel (REPONSE_FICHIER + ALLOWED_AUTHORS, verdict sur
    stdout, programme lu par stdin)."""
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fichier:
        json.dump(issues, fichier)
        chemin = fichier.name
    try:
        r = subprocess.run(
            [sys.executable, "-"],
            input=corps,
            capture_output=True,
            text=True,
            timeout=30,
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "REPONSE_FICHIER": chemin,
                "ALLOWED_AUTHORS": allowed,
            },
        )
        assert r.returncode == 0, f"filtre en échec : {r.stderr}"
        return r.stdout.strip()
    finally:
        os.unlink(chemin)


# La copie FIDÈLE de la régression Copilot (filtre DANS la boucle) — sert à
# prouver que les cas de parité attrapent bien le défaut.
REGRESSION_FILTRE_DANS_BOUCLE = """import json, os, sys
try:
    with open(os.environ.get("REPONSE_FICHIER", ""), "r", encoding="utf-8", errors="replace") as fichier:
        issues = json.load(fichier)
except Exception:
    sys.stderr.write("illisible\\n")
    print("false")
    raise SystemExit
if not isinstance(issues, list):
    print("false")
    raise SystemExit
entrees = [e.strip().lower() for e in os.environ.get("ALLOWED_AUTHORS", "").split(",") if e.strip()]
if entrees:
    noms = set()
    ids = set()
    for entree in entrees:
        identifiant = entree[len("id:"):].strip() if entree.startswith("id:") else ""
        if identifiant.isdigit():
            ids.add(int(identifiant))
        else:
            noms.add(entree.lstrip("@"))
        def autorise(issue):
            auteur = issue.get("author") or {}
            ident = auteur.get("id")
            if isinstance(ident, int) and not isinstance(ident, bool) and ident in ids:
                return True
            return str(auteur.get("username") or "").lower() in noms
        issues = [i for i in issues if autorise(i)]
print("true" if issues else "false")
"""

CAS_REGRESSION = [
    # (issues, ALLOWED_AUTHORS, verdict aval/attendu) — l'auteur ne matche
    # qu'une entrée ULTÉRIEURE : le filtrage cumulatif sur ensembles partiels
    # l'écarte pour toujours.
    ([{"author": {"username": "eve", "id": 7}}], "alice, id:7", "true"),
    ([{"author": {"username": "zoe", "id": 9}}], "id:3, adam, Zoe", "true"),
]


def test_sonde_filtre_hors_de_la_boucle():
    """Le heredoc PYSONDE du workflow définit autorise et filtre HORS de la
    boucle for (ensembles COMPLETS avant le filtrage — parité lot 109), il
    répond comme l'autorité aval sur les cas de régression, et la copie
    fidèle de la régression Copilot (filtre DANS la boucle) échoue sur LES
    MÊMES cas : le garde attrape le défaut, pas seulement sa forme texte."""
    run = etape_par_nom(workflow_parse(), "Sonde GitLab")["run"]
    corps = bloc_heredoc_run(run, "PYSONDE")
    lignes = corps.splitlines()
    boucle = next(i for i, li in enumerate(lignes) if li.strip().startswith("for entree in entrees:"))
    definition = next(i for i, li in enumerate(lignes) if li.strip().startswith("def autorise("))

    def indentation(li: str) -> int:
        return len(li) - len(li.lstrip())

    assert definition > boucle and indentation(lignes[definition]) == indentation(lignes[boucle]), (
        "def autorise doit être HORS de la boucle for (même niveau que for, après elle)"
    )
    for issues, allowed, attendu in CAS_REGRESSION:
        assert _executer_filtre(corps, issues, allowed) == attendu, (
            f"le filtre du workflow diverge de l'autorité aval sur {allowed!r}"
        )
    for issues, allowed, attendu in CAS_REGRESSION:
        regresse = _executer_filtre(REGRESSION_FILTRE_DANS_BOUCLE, issues, allowed)
        assert regresse != attendu, (
            "le cas de parité doit échouer sur la régression Copilot "
            "(filtre dans la boucle) — sinon il ne la garde plus"
        )


# --- 2. La porte « Lance le pipeline » : != 'false', jamais autre chose ------------


def test_porte_lance_le_pipeline_en_false():
    """La condition de « Lance le pipeline » est `todo != 'false'` — le
    fichier GitHub portait `!= 'resolve'` (toujours vrai) : le step serait
    parti même quand la sonde saute le run (checkout absent → compose absent
    → job rouge chaque heure, sans rien à faire)."""
    texte = texte_workflow()
    assert "todo != 'resolve'" not in texte, "la porte fantôme 'resolve' doit disparaître"
    assert "todo == 'true'" not in texte, "jamais == 'true' (un dispatch sort vide)"
    etape = etape_par_nom(workflow_parse(), "Lance le pipeline")
    assert etape["if"] == "${{ steps.sonde.outputs.todo != 'false' }}"
    for ligne in texte.splitlines():
        if "steps.sonde.outputs.todo" in ligne and "if:" in ligne:
            assert "!= 'false'" in ligne, f"porte exotique : {ligne.strip()}"


# --- 3. Le remède du maillon 1 est COMPLET (pas d'artefact de troncature) ----------


def test_remede_service_absent_complet():
    """Le message « service 'pipeline' ABSENT … » porte le remède ENTIER — le
    fichier GitHub finissait par « la preuve app[...] » (artefact de
    copier-coller) : un diagnostic destiné à l'opérateur doit se lire."""
    texte = texte_workflow()
    assert "la preuve app[...]" not in texte, "l'artefact de troncature doit disparaître"
    assert "[...]" not in texte, "aucun artefact de troncature dans le workflow"
    assert (
        "la preuve appelle désormais config AVEC --profile run ; "
        "si ce message réapparaît, le service a peut-être été renommé" in texte
    ), "le remède complet (lot 114) est restauré"


# --- 4. SLICE-SANS-TIRET : la surcharge au niveau du job ---------------------------


def test_slice_sans_tiret_surchargee_au_niveau_du_job():
    """CGROUP_PARENT/CGROUP_DELEGUE sans tiret déclarés dans env: du job (la
    surcharge compose), utilisés PARTOUT dans les étapes (mkdir, tee, chown,
    daemon.json, gardien) — systemd lit le tiret comme une hiérarchie
    (constat du run réel : le conteneur vivait dans
    /opencode.slice/opencode-agent.slice/... pendant que le répertoire chowné
    était /sys/fs/cgroup/opencode-agent.slice : un AUTRE cgroup → EACCES)."""
    texte = texte_workflow()
    env = workflow_parse()["jobs"]["pipeline"]["env"]
    assert env["CGROUP_PARENT"] == SLICE
    assert env["CGROUP_DELEGUE"] == f"/sys/fs/cgroup/{SLICE}"
    operations = "\n".join(ligne for ligne in texte.splitlines() if not ligne.strip().startswith("#"))
    assert "opencode-agent.slice" not in operations, (
        "l'ancien nom à tiret ne doit plus apparaître hors commentaire "
        "(systemd en fait une hiérarchie, pas un répertoire)"
    )
    for ancre in (
        f"sudo mkdir -p /sys/fs/cgroup/{SLICE}",
        f"sudo tee /sys/fs/cgroup/{SLICE}/cgroup.subtree_control",
        f"sudo chown -R 1000:1000 /sys/fs/cgroup/{SLICE}",
        f"--slice={SLICE}",
        f"data['cgroup-parent'] = '{SLICE}'",
    ):
        assert ancre in texte, f"ancre manquante : {ancre}"
    assert "sudo systemctl start" not in operations, (
        "le gardien (matérialisation durable, lot 115) remplace « systemctl start »"
    )
    # Le Pourquoi reste lisible dans le workflow.
    assert "HIÉRARCHIE" in texte and "/opencode.slice/opencode-agent.slice/" in texte


# --- 5. AUTH-WORKSPACE : chemins chownés, secret hors argv ------------------------


def test_auth_chemins_workspace_et_secret_hors_argv():
    """Les chemins opencode vivent dans le workspace (chown 1000:1000, chmod
    700 — l'étape « Prépare les chemins OpenCode » corrige EACCES sur
    /home/node/.local/share/opencode), l'auth écrit dans $OPENCODE_AUTH_DIR,
    et le secret OPENCODE_AUTH_JSON ne transite JAMAIS par un argv (le
    `sudo sh -c \"...$SECRET...\"` du fichier GitHub exposait la valeur dans
    /proc/<pid>/cmdline) : écriture par builtin + `sudo install` depuis
    RUNNER_TEMP (hors workspace, jamais uploadé)."""
    env = workflow_parse()["jobs"]["pipeline"]["env"]
    assert env["OPENCODE_AUTH_DIR"] == "${{ github.workspace }}/.opencode-auth"
    assert env["OPENCODE_CONFIG_HOME"] == "${{ github.workspace }}/.opencode-config"
    preparation = etape_par_nom(workflow_parse(), "Prépare les chemins OpenCode")
    for ancre in ("mkdir -p", "chown -R 1000:1000", "chmod -R 700"):
        assert ancre in preparation["run"], f"préparation incomplète : {ancre}"
    assert "OPENCODE_AUTH_DIR" in preparation["run"] and "OPENCODE_CONFIG_HOME" in preparation["run"]
    run = etape_par_nom(workflow_parse(), "Auth opencode")["run"]
    assert "sudo sh -c" not in run, "le secret ne doit pas passer par un argv (sh -c interpolé)"
    assert "umask 077" in run
    assert "$RUNNER_TEMP" in run, "fichier provisoire HORS workspace (jamais uploadé)"
    assert "sudo install -m 600 -o 1000 -g 1000" in run, "écriture uid 1000, mode 600"
    assert 'printf \'%s\' "$OPENCODE_AUTH_JSON"' in run, "le secret passe par un builtin, jamais un argv"
    compose = COMPOSE_EGRESS.read_text(encoding="utf-8")
    assert "${OPENCODE_AUTH_DIR:-${HOME}/.opencode-auth}:/home/node/.local/share/opencode" in compose
    assert "${OPENCODE_CONFIG_HOME:-${HOME}/.opencode-config}:/home/node/.config/opencode" in compose


# --- 6. Les garanties lot 115 vivent SUR la forme fusionnée ------------------------


def test_gardien_et_verification_fail_closed_dans_la_preparation():
    """Le gardien (systemd-run --slice SANS tiret) matérialise DURABLEMENT la
    slice après le restart docker, le chown FINAL suit, puis la VÉRIFICATION
    fail-closed (stat lu en retour, ::error:: + exit 1) — les garanties lot
    115 ré-appliquées sur la forme du correctif opérateur."""
    workflow = workflow_parse()
    prep = etape_par_nom(workflow, "Prépare le sous-arbre cgroup délégué")
    run = prep["run"]
    restart = run.index("sudo systemctl restart docker")
    gardien = run.index(f"--unit=opencode-agent-keeper --slice={SLICE}")
    # Lignes OPÉRATIONNELLES uniquement (le message d'erreur cite aussi un
    # chown dans son remède — hors compte).
    import re as _re

    chowns = [
        m.start()
        for m in _re.finditer(r"^sudo chown -R 1000:1000 /sys/fs/cgroup/" + _re.escape(SLICE) + r"$", run, _re.M)
    ]
    chown_final = chowns[-1]
    lecture = run.index("uid_procs=$(sudo stat -c %u")
    assert restart < gardien < chown_final < lecture, "ordre : restart < gardien < chown final < vérification"
    assert "::error::La préparation n'a pas pu donner le sous-arbre à l'UID du conteneur" in run
    assert run.count("exit 1") == 1, "la préparation refuse (fail-closed) si la possession n'est pas acquise"


def test_maillon_1_bis_et_possession_conteneur_dans_la_preuve():
    """Maillon 1 bis (ré-affirmation du chown hôte + lecture stat, refus
    nommé) AVANT le conteneur de sonde ; la sonde heredoc PYPREUVE appelle
    possession_montage() sur PIPELINE_CGROUP_ROOT, l'exit 4 (POSSESSION) est
    nommé entre le placement (3) et l'attach (1), les annotations portent
    leur MAILLON et le succès est nommé."""
    preuve = etape_par_nom(workflow_parse(), "Preuve de l'attach cgroup réel")
    run = preuve["run"]
    chown = run.index('sudo chown 1000:1000 "/sys/fs/cgroup/$PARENT"')
    lecture = run.index('sudo stat -c %u "/sys/fs/cgroup/$PARENT/cgroup.procs"')
    sonde = run.index("run --rm --no-deps")
    assert chown < lecture < sonde, "maillon 1 bis AVANT le conteneur de sonde"
    assert "POSSESSION HÔTE REFUSÉE" in run
    corps = bloc_heredoc_run(run, "PYPREUVE")
    assert "cgroups.possession_montage(" in corps
    assert "os.environ.get('PIPELINE_CGROUP_ROOT'" in corps
    compile(corps, "<PYPREUVE lot 117>", "exec")
    assert corps.index("raise SystemExit(3)") < corps.index("raise SystemExit(4)"), (
        "le placement (3) est refusé AVANT la possession (4)"
    )
    segment_env = run[sonde: run.index("PYPREUVE", sonde)]
    assert '-e PARENT_ATTENDU="$PARENT"' in segment_env, (
        "la valeur attendue passe par l'environnement du conteneur"
    )
    for ancre in (
        "PLACEMENT REFUSÉ (code 3)",
        "POSSESSION DU MONTAGE REFUSÉE (code 4)",
        "Attach cgroup impossible dans les conditions du conteneur",
        "code $code inattendu",
        "Preuve complète (lot 115)",
    ):
        assert ancre in run, f"annotation manquante : {ancre}"


# --- 7. Hérédocs fermés, newline finale, opt-out interdit --------------------------


def test_heredocs_compilent_et_newline_finale():
    """Les trois hérédocs quotés (PYSONDE/PYCONFIG/PYPREUVE) compilent tels
    qu'exécutés, le fichier se termine par une newline (fichier GitHub sans
    newline finale — diff et outils bruitaient), et l'opt-out n'est jamais
    posé hors commentaires."""
    texte = texte_workflow()
    for nom in ("PYSONDE", "PYCONFIG", "PYPREUVE"):
        compile(bloc_heredoc_run(etape_par_nom(workflow_parse(), {
            "PYSONDE": "Sonde GitLab",
            "PYCONFIG": "Preuve de l'attach cgroup réel",
            "PYPREUVE": "Preuve de l'attach cgroup réel",
        }[nom])["run"], nom), f"<{nom} lot 117>", "exec")
    assert texte.endswith("\n") and not texte.endswith("\n\n")
    code = "\n".join(ligne for ligne in texte.splitlines() if not ligne.strip().startswith("#"))
    assert "PIPELINE_CGROUP_REQUIRED=false" not in code, "aucun opt-out silencieux"
