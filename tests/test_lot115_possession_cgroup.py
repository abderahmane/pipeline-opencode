"""Lot 115 — la possession du sous-arbre cgroup est ré-affirmée, vérifiée et refusée au bon endroit.

Constat (runner GitHub, troisième cycle réel — pipeline #14) : la preuve de
l'attach ferme toujours le run (« Process completed with exit code 1 »,
annotation « Attach cgroup impossible ... (bloquant sécurité n°4) »). Le lot
114 a prouvé sa valeur (le KeyError est mort, la preuve atteint ses
diagnostics) mais l'échec reste INDISCERNABLE depuis les seules annotations :
le message « ::error:: » était STATIQUE — identique pour l'exit 3 (placement)
et l'exit 1 (attach) — et deux maillons n'étaient toujours pas garantis :
  1. PLACEMENT — daemon.json cgroup-parent + restart n'étaient jamais
     re-vérifiés après coup ;
  2. POSSESSION — le chown posé en préparation pouvait être perdu avant la
     sonde (~15 min de build : systemd matérialise la slice au PREMIER scope
     créé dedans et peut recycler une slice redevenue vide ; « systemctl
     start » sur une slice n'est pas une matérialisation durable), et la
     sonde du workflow AFFICHAIT la propriété du montage sans la REFUSER.

Correctifs verrouillés ici (hermétiques : stat injectable, racines factices,
bloc embarqué extrait POUR DE VRAI du YAML puis exécuté avec le module cgroups
simulé — AUCUNE dépendance à root, docker, sudo, cgroup réel ni réseau) :
  1. cgroups.possession() — la possession (uid/gid/mode) d'un chemin cgroup,
     lisible ou nommée « stat impossible », jamais muette ;
  2. cgroups.possession_montage() — le montage du conteneur est REFUSÉ (faux
     + remède) si la racine ou cgroup.procs n'appartient pas à 1000 (stat_fn
     injectable) ; la sonde du workflow l'exécute et sort en exit 4 NOMMÉ ;
  3. le workflow : gardien opencode-agent-keeper (systemd-run --slice) pour
     une matérialisation DURABLE de la slice, chown puis VÉRIFICATION
     fail-closed à la préparation, maillon 1 bis (ré-affirmation du chown +
     vérification côté hôte) juste avant la sonde, et un message
     « ::error:: » PAR MAILLON (PLACEMENT 3 / POSSESSION 4 / ATTACH 1 / code
     inattendu = infrastructure) — plus jamais la même annotation pour deux
     échecs différents ; le succès est aussi nommé ;
  4. les détails d'échec de readiness()/attach() portent la possession
     constatée du montage (un « attach refusé » avec mkdir OK désigne sans
     ambiguïté un ancêtre commun non possédé) ;
  5. make cgroup-setup fait le même geste (gardien + chown + vérification
     fail-closed) côté opérateur.
L'invariant est intact : filet obligatoire, échec fermé,
PIPELINE_CGROUP_REQUIRED=true par défaut, aucun opt-out silencieux — la
possession est un défaut d'INFRASTRUCTURE (remède : chown/gardien), pas une
décision d'opérateur : son refus n'offre pas le désarmement du filet.

Lot 117 (fusion du workflow, fermetures prouvées au lot 116) : le pas de
preuve passe par des HEREDOCS quotés (PYCONFIG/PYPREUVE — le source extrait
EST le source exécuté, aucun déséchappement), la valeur attendue atteint le
conteneur PAR L'ENVIRONNEMENT (PARENT_ATTENDU) et la slice est SANS TIRET
(opencodeagent.slice, surcharge job) — les gardes d'exécution et les ancres
sont réalignés sur cette forme, GARANTIES INCHANGÉES (exit 4 nommé, ordre
placement → possession → readiness, gardien + vérification fail-closed,
maillon 1 bis, annotations par maillon).
"""
from __future__ import annotations

import contextlib
import errno
import io
import os
import re
import sys
import textwrap
import types
from pathlib import Path

import pytest

from opencode_pipeline import cgroups

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "pipeline.yml"
MAKEFILE = ROOT / "Makefile"

MESSAGE_STATIQUE_MORT = (
    "Détail au-dessus (« cgroup du conteneur : 0::... », propriété du montage, "
    "« attach refusé sous ... »)"
)


def texte_workflow() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def pas(workflow: str, prefixe_nom: str) -> str:
    """Le corps d'une étape (du nom jusqu'au pas suivant)."""
    debut = workflow.index(prefixe_nom)
    fin = workflow.find("\n      - name:", debut)
    return workflow[debut: fin if fin > 0 else len(workflow)]


def bloc_sonde() -> str:
    """Le bloc python EMBARQUÉ de la sonde de preuve (maillon conteneur),
    extrait POUR DE VRAI du hérédoc quoté PYPREUVE (lot 117 : délimiteur
    quoté — bash ne déséchappe RIEN, le corps du YAML EST le source exécuté ;
    l'indentation commune du scalaire `run: |` est retirée comme le ferait
    YAML)."""
    pas_preuve = pas(texte_workflow(), "Preuve de l'attach cgroup réel")
    marqueur = "<< 'PYPREUVE'"
    debut = pas_preuve.index(marqueur)
    debut = pas_preuve.index("\n", debut) + 1
    fin = pas_preuve.index("\n          PYPREUVE\n", debut)
    corps = pas_preuve[debut:fin]
    assert corps.strip(), "hérédoc PYPREUVE vide"
    return textwrap.dedent(corps)


def stat_factice(uid: int, gid: int = 1000, mode: int = 0o755):
    """stat_fn injectable : renvoie un os.stat_result d'uid/gid/mode fixés."""

    def lire(_chemin: object) -> os.stat_result:
        return os.stat_result((mode, 0, 0, 0, uid, gid, 0, 0, 0, 0))

    return lire


# --- 1. possession() : la possession lisible, jamais muette --------------------------


def test_possession_lit_uid_gid_mode(tmp_path):
    """possession() affiche uid/gid/mode ; chemin absent : « stat impossible »
    — nommé, jamais muet."""
    cible = tmp_path / "sous-arbre"
    cible.mkdir()
    lu = cgroups.possession(cible)
    assert "uid=" in lu and "gid=" in lu and "mode=" in lu
    absent = cgroups.possession(cible / "cgroup.procs")
    assert "stat impossible" in absent and "cgroup.procs" in absent


# --- 2. possession_montage() : le montage est REFUSÉ, plus affiché -------------------


def test_possession_montage_accepte_le_possede():
    ok, message = cgroups.possession_montage("/sys/fs/cgroup", stat_fn=stat_factice(1000))
    assert ok
    assert "propriété du montage" in message
    assert "uid=1000" in message and "(attendu : 1000)" in message


def test_possession_montage_refuse_le_non_possede():
    for uid_racine, uid_procs in ((0, 0), (1000, 0), (0, 1000)):
        lecteur = {"/sys/fs/cgroup": stat_factice(uid_racine), "/sys/fs/cgroup/cgroup.procs": stat_factice(uid_procs)}

        def lire(chemin: object, _lecteur: dict = lecteur) -> os.stat_result:
            return _lecteur[str(chemin)](chemin)  # type: ignore[operator]

        ok, message = cgroups.possession_montage("/sys/fs/cgroup", stat_fn=lire)
        assert not ok, f"racine={uid_racine}, procs={uid_procs} doit être refusé"
        assert "REFUSÉE" in message
        assert "make cgroup-setup" in message
        assert "EACCES" in message
        # Un défaut de POSSESSION est un défaut d'INFRASTRUCTURE : le remède
        # n'offre JAMAIS le désarmement du filet (opt-out interdit).
        assert "PIPELINE_CGROUP_REQUIRED" not in message


def test_possession_montage_nomme_le_montage_illisible():
    def lire(_chemin: object) -> os.stat_result:
        raise OSError(2, "No such file or directory")

    ok, message = cgroups.possession_montage("/sys/fs/cgroup", stat_fn=lire)
    assert not ok
    assert "illisible" in message
    assert "CGROUP_DELEGUE" in message


# --- 3. Le workflow : gardien, maillon 1 bis, refus par maillon ----------------------


def test_la_sonde_embarquee_refuse_le_montage_non_possede(monkeypatch, tmp_path):
    """EXÉCUTION RÉELLE du bloc embarqué (extrait du YAML, déséchappé, dédenté)
    avec le module cgroups SIMULÉ : possession refusée → SystemExit(4), la
    sonde readiness() n'est PAS appelée, le message nommé sort sur stdout."""
    racine = tmp_path / "delegue"
    racine.mkdir()
    proc = tmp_path / "proc-self-cgroup"
    proc.write_text("0::/opencodeagent.slice/docker-x.scope\n", encoding="ascii")
    corps = bloc_sonde()
    assert "lire('/proc/self/cgroup')" in corps, "le bloc lit /proc/self/cgroup via lire()"
    corps = corps.replace("lire('/proc/self/cgroup')", f"lire({str(proc)!r})")
    # Lot 117 : la valeur attendue passe par l'ENVIRONNEMENT (PARENT_ATTENDU).
    monkeypatch.setenv("PARENT_ATTENDU", "opencodeagent.slice")
    monkeypatch.setenv("PIPELINE_CGROUP_ROOT", str(racine))
    message = "propriété du montage : … — REFUSÉE : …"
    code, sortie, appels = _executer_bloc(corps, possession_ok=False, message_possession=message, pret=True)
    assert code == 4, f"la possession refusée doit sortir en exit 4 (obtenu {code})"
    assert appels == [("possession_montage", str(racine))], "readiness() ne doit pas être appelée"
    assert "REFUSÉE" in sortie and "cgroup du conteneur : 0::/opencodeagent.slice/docker-x.scope" in sortie


def test_la_sonde_embarquee_complete_sur_un_montage_possede(monkeypatch, tmp_path):
    """EXÉCUTION RÉELLE : possession acceptée → readiness() est appelée et le
    bloc sort 0 si la sonde est prête — l'ordre possession PUIS sonde est
    verrouillé."""
    proc = tmp_path / "proc-self-cgroup"
    proc.write_text("0::/opencodeagent.slice/docker-x.scope\n", encoding="ascii")
    corps = bloc_sonde().replace("lire('/proc/self/cgroup')", f"lire({str(proc)!r})")
    monkeypatch.setenv("PARENT_ATTENDU", "opencodeagent.slice")
    monkeypatch.setenv("PIPELINE_CGROUP_ROOT", "/sys/fs/cgroup")
    code, sortie, appels = _executer_bloc(
        corps, possession_ok=True, message_possession="propriété du montage : … uid=1000", pret=True
    )
    assert code == 0
    assert [nom for nom, _ in appels] == ["possession_montage", "readiness"], "la possession précise la sonde"
    assert "attach vérifié" in sortie


def test_le_placement_devant_la_possession(monkeypatch, tmp_path):
    """EXÉCUTION RÉELLE : résidence hors du sous-arbre + possession refusée →
    exit 3 (le PLACEMENT est refusé avant l'exit 4 de possession)."""
    proc = tmp_path / "proc-self-cgroup"
    proc.write_text("0::/system.slice/docker-x.scope\n", encoding="ascii")
    corps = bloc_sonde().replace("lire('/proc/self/cgroup')", f"lire({str(proc)!r})")
    monkeypatch.setenv("PARENT_ATTENDU", "opencodeagent.slice")
    monkeypatch.setenv("PIPELINE_CGROUP_ROOT", "/sys/fs/cgroup")
    code, _sortie, _appels = _executer_bloc(
        corps, possession_ok=False, message_possession="… REFUSÉE …", pret=True
    )
    assert code == 3


def _executer_bloc(
    corps: str, possession_ok: bool, message_possession: str, pret: bool
) -> tuple[int, str, list[tuple[str, str]]]:
    """Exécute le bloc embarqué en processus avec opencode_pipeline.cgroups
    SIMULÉ (les vrais possession_montage/readiness sont testés par ailleurs) —
    l'injection remplace sys.modules le temps de l'exec, puis restaure."""
    pkg = types.ModuleType("opencode_pipeline")
    stub = types.ModuleType("opencode_pipeline.cgroups")
    appels: list[tuple[str, str]] = []

    def possession_montage(racine: object, attendu: int = 1000, stat_fn: object = None) -> tuple[bool, str]:
        appels.append(("possession_montage", str(racine)))
        return (possession_ok, message_possession)

    def readiness(environ: dict[str, str] | None = None) -> tuple[bool, str]:
        appels.append(("readiness", ""))
        return (pret, f"attach vérifié ... (simulé, pret={pret})")

    stub.possession_montage = possession_montage  # type: ignore[attr-defined]
    stub.readiness = readiness  # type: ignore[attr-defined]
    pkg.cgroups = stub  # type: ignore[attr-defined]
    sauves = {nom: sys.modules.get(nom) for nom in ("opencode_pipeline", "opencode_pipeline.cgroups")}
    sys.modules["opencode_pipeline"] = pkg
    sys.modules.pop("opencode_pipeline.cgroups", None)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            try:
                exec(compile(corps, "<bloc maillon 2 lot 115>", "exec"), {"__name__": "__main__"})
                code = 0
            except SystemExit as exc:
                code = int(exc.code or 0)
    finally:
        for nom, module in sauves.items():
            if module is None:
                sys.modules.pop(nom, None)
            else:
                sys.modules[nom] = module
    return code, buf.getvalue(), appels


def test_la_preuve_reaffirme_la_possession_hote_avant_la_sonde():
    """Maillon 1 bis : le chown est ré-affirmé (répertoire + cgroup.procs) puis
    VÉRIFIÉ par lecture (stat) AVANT le conteneur de sonde — refus nommé si la
    possession n'est toujours pas acquise."""
    pas_preuve = pas(texte_workflow(), "Preuve de l'attach cgroup réel")
    chown = pas_preuve.index('sudo chown 1000:1000 "/sys/fs/cgroup/$PARENT"')
    lecture = pas_preuve.index('sudo stat -c %u "/sys/fs/cgroup/$PARENT/cgroup.procs"')
    sonde = pas_preuve.index("run --rm --no-deps")
    assert chown < lecture < sonde, "ré-affirmation + lecture AVANT la sonde"
    assert "POSSESSION HÔTE REFUSÉE" in pas_preuve
    assert "make cgroup-setup" in pas_preuve.split("POSSESSION HÔTE REFUSÉE")[1].split("exit 1")[0]


def test_la_preparation_materiaise_la_slice_avec_un_gardien_et_verifie():
    """La préparation matérialise la slice DURABLEMENT (gardien systemd-run
    --slice APRÈS le restart docker) puis chown puis VÉRIFICATION fail-closed
    (stat lu en retour, ::error:: nommé)."""
    prep = pas(texte_workflow(), "Prépare le sous-arbre cgroup délégué")
    restart = prep.index("sudo systemctl restart docker")
    gardien = prep.index("systemd-run --unit=opencode-agent-keeper --slice=opencodeagent.slice")
    assert "sudo systemctl start" not in prep, "le gardien remplace la matérialisation fragile (lot 117)"
    # Le chown FINAL (post-matérialisation) précède la vérification — le chown
    # initial (contrôleurs posés) est plus tôt encore.
    chowns = [m.start() for m in re.finditer(r"^          sudo chown -R 1000:1000 /sys/fs/cgroup/opencodeagent\.slice$", prep, re.M)]
    chown = chowns[-1]
    lecture = prep.index("sudo stat -c %u /sys/fs/cgroup/opencodeagent.slice/cgroup.procs")
    assert restart < gardien < chown < lecture, "ordre : restart < gardien < chown final < vérification"
    assert "uid_procs=$(sudo stat -c %u" in prep
    assert "::error::La préparation n'a pas pu donner le sous-arbre à l'UID du conteneur" in prep
    assert len(re.findall(r"^\s+exit 1$", prep, re.M)) == 1, (
        "la préparation refuse (fail-closed) si la possession n'est pas acquise"
    )


def test_les_echecs_sont_nommes_par_maillon():
    """Plus jamais la même annotation pour deux échecs différents : les
    branches shell distinguent PLACEMENT (3) / POSSESSION (4) / ATTACH (1) /
    code inattendu (infrastructure), et le message statique du constat est
    GONE ; le succès est aussi nommé."""
    pas_preuve = pas(texte_workflow(), "Preuve de l'attach cgroup réel")
    assert MESSAGE_STATIQUE_MORT not in pas_preuve, "le message statique (exits 3 et 1 identiques) doit disparaître"
    assert 'case "$code" in' in pas_preuve
    assert "PLACEMENT REFUSÉ (code 3)" in pas_preuve
    assert "POSSESSION DU MONTAGE REFUSÉE (code 4)" in pas_preuve
    assert "Attach cgroup impossible dans les conditions du conteneur" in pas_preuve
    assert "code $code inattendu" in pas_preuve
    assert "Preuve complète (lot 115)" in pas_preuve
    # Les diagnostics exigés restent dans les messages nommés.
    for branche in pas_preuve.split(";;"):
        if "Attach cgroup impossible" in branche:
            assert "CGROUP_DELEGUE désignent le MÊME sous-arbre" in branche
            assert "cat /proc/1/cgroup" in branche
            assert "docker info --format '{{.CgroupDriver}} {{.CgroupVersion}}'" in branche


def test_la_sonde_embarquee_appelle_possession_montage_et_exit_4():
    """Garde statique du bloc embarqué : possession_montage() est appelée sur
    PIPELINE_CGROUP_ROOT (la même racine que le code du pipeline), l'exit 4
    est nommé, et l'ECHEC PLACEMENT (exit 3) reste AVANT."""
    corps = bloc_sonde()
    assert "cgroups.possession_montage(" in corps
    assert "os.environ.get('PIPELINE_CGROUP_ROOT'" in corps
    assert "raise SystemExit(4)" in corps
    assert corps.index("raise SystemExit(3)") < corps.index("raise SystemExit(4)")
    compile(corps, "<bloc maillon 2 lot 115>", "exec")


# --- 4. Les détails d'échec de cgroups portent la possession constatée ---------------


def test_readiness_ko_detail_porte_la_possession_constatee(tmp_path):
    """Le détail d'échec de readiness() affiche la possession constatée du
    montage (uid/gid/mode de la racine et de cgroup.procs) — un « attach
    refusé » avec mkdir OK désigne un ancêtre commun non possédé."""
    racine = tmp_path / "delegue"
    racine.mkdir()
    (racine / "cgroup.controllers").write_text("cpu memory pids\n")

    def attach_refuse(self: cgroups.RunCgroup, pid: int) -> bool:
        self.attach_error = "PermissionError: [Errno 13] Permission denied"
        return False

    monkey = pytest.MonkeyPatch()
    monkey.setattr(cgroups.RunCgroup, "attach", attach_refuse)
    monkey.setattr(cgroups, "cgroup_soi", lambda texte=None: "/opencode-agent.slice/docker-x.scope")
    try:
        pret, detail = cgroups.readiness({"PIPELINE_CGROUP_ROOT": str(racine)})
    finally:
        monkey.undo()
    assert not pret
    assert "attach refusé sous" in detail and "ancêtre commun" in detail  # contrats 112/113 intacts
    assert "possession constatée du montage" in detail
    assert f"uid={os.getuid()}" in detail  # la racine factice appartient au testeur
    assert "(uid autre que 1000 = chown perdu" in detail


def test_warning_attach_porte_la_possession(tmp_path, caplog, monkeypatch):
    """Le WARNING d'attach (lots 112/113) gagne la possession constatée (lot
    115) — visible dans les logs du RUN RÉEL (chemin CgroupRequiredError)."""
    import logging

    groupe = tmp_path / "opencode-pipeline.4242.115"
    groupe.mkdir()
    ecrire = Path.write_text

    def refuser(self, *args, **kwargs):
        # EACCES injecté : « chmod 555 » ne bloque pas root (job CI en conteneur).
        if self == groupe / "cgroup.procs":
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return ecrire(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", refuser)
    with caplog.at_level(logging.WARNING, logger="opencode_pipeline.cgroups"):
        ok = cgroups.RunCgroup(groupe).attach(4242)
    assert ok is False
    assert any(
        r.levelno == logging.WARNING
        and "errno=13" in r.message
        and "possession constatée du montage" in r.message
        for r in caplog.records
    ), caplog.text


# --- 5. make cgroup-setup : le même geste côté opérateur -----------------------------


def test_makefile_gardien_chown_verification_fail_closed():
    """La cible hôte fait le geste complet lot 115 : gardien (systemd-run
    --slice) AVANT le chown, puis VÉRIFICATION fail-closed (stat lu en retour,
    refus nommé) — l'ancienne matérialisation fragile (systemctl start) est
    GONE."""
    texte = MAKEFILE.read_text(encoding="utf-8")
    lignes = texte.splitlines()
    debut = next(i for i, ligne in enumerate(lignes) if ligne.startswith("cgroup-setup:"))
    fin = debut + 1
    while fin < len(lignes) and lignes[fin].startswith("\t"):
        fin += 1
    recette = "\n".join(lignes[debut + 1: fin])
    assert "systemd-run --unit=opencode-agent-keeper" in recette
    assert "sudo systemctl start" not in recette, "la matérialisation fragile (systemctl start) est remplacée"
    i_gardien = recette.index("systemd-run --unit=opencode-agent-keeper")
    chowns = [m.start() for m in re.finditer(r"sudo chown -R 1000:1000", recette)]
    assert len(chowns) >= 1 and i_gardien < chowns[-1], "le chown suit la matérialisation (gardien)"
    assert "uid_dir=$$(sudo stat -c %u" in recette and "uid_procs=$$(sudo stat -c %u" in recette
    assert "ECHEC : le sous-arbre" in recette, "refus fail-closed nommé"
    assert recette.count("exit 1") == 2, "garde cgroup v1 (lot 98) + possession (lot 115)"
    for ligne in recette.splitlines():
        assert not ligne.startswith("    "), "tabs obligatoires (make)"


# --- 6. Invariants : opt-out interdit, contrats intacts ------------------------------


def test_optout_interdit_et_contrats_intacts():
    """PIPELINE_CGROUP_REQUIRED=false n'est jamais posé (workflow non
    commenté) ; les diagnostics du constat restent dans le workflow ; les
    compose gardent le contrat lot 112."""
    texte = texte_workflow()
    code = "\n".join(ligne for ligne in texte.splitlines() if not ligne.strip().startswith("#"))
    assert "PIPELINE_CGROUP_REQUIRED=false" not in code
    assert "Preuve de l'attach cgroup réel" in texte
    assert "raise SystemExit(3)" in texte
    assert "ECHEC PLACEMENT" in texte
    for nom in ("docker-compose.egress.yml", "docker-compose.agent.yml"):
        compose = (ROOT / nom).read_text(encoding="utf-8")
        assert "cgroup: host" in compose
        assert "${CGROUP_DELEGUE:-/sys/fs/cgroup/opencode-agent.slice}:/sys/fs/cgroup:rw" in compose
        assert 'PIPELINE_CGROUP_REQUIRED: "false"' not in compose
