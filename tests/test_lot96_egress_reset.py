"""Lot 96 : un état Docker Compose obsolète ne bloque plus `make egress-up`.

Constat réel (`make check-agent`) : après le WARN bénin « Found orphan
containers (opencode-pipeline-agent-1) » — l'agent est créé par l'invocation
fusionnée docker-compose.egress.yml + docker-compose.agent.yml, même projet
compose, et l'invocation egress seule ne le définit pas — le `up` a échoué
« Error response from daemon: container 4e551bf… is not connected to the
network opencode-pipeline_pipeline-internal », puis le nettoyage de compose a
échoué à son tour sur la suppression du réseau. Cause : un ENDPOINT RÉSEAU
FANTÔME — le démon garde la trace de connexion de l'ancien conteneur
egress-proxy sur `pipeline-internal` après une mort brutale (kill -9, reboot
dur, OOM du démon) ou une interruption pendant un up/down antérieur ; le
démon refuse alors à la fois la recréation du conteneur et la suppression du
réseau, et `make egress-up` échoue quoi qu'on fasse tant que l'état n'est pas
purgé à la main.

Correctifs du lot (Makefile) : cible `egress-reset` — purge chirurgicale par
labels `com.docker.compose.project=<nom>` des conteneurs du projet (tous
états, ce qui purge leurs endpoints) puis des réseaux, en déconnectant au
besoin (`disconnect -f`) les résidus que `network inspect` liste encore ;
volumes nommés intouchés, autres projets du démon intouchés, cible tolérante
(n'échoue jamais) — et réessai unique dans `egress-up`, même philosophie que
la sonde _probe du lot 91 : premier `up` échoué → `egress-reset` → second
`up` ; s'il échoue encore, make échoue (échec fermé). Pas de
`--remove-orphans` : il supprimerait l'agent à chaque `egress-up`.

Les tests n'appellent JAMAIS docker : le Makefile est analysé statiquement
(extraction des recettes, cohérence du nom de projet avec `name:` de
docker-compose.egress.yml, chaîne run-egress/check-egress/agent-up intacte)
et les recettes sont re-jouées en `sh -n` après substitution make → shell.
Le comportement réel (échec → reset → second up réussi) est proué par la
reproduction `scripts/repro_lot96_egress_stale.py` avec un faux binaire
`docker` (aucun démon requis).
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MAKEFILE = (ROOT / "Makefile").read_text(encoding="utf-8")
COMPOSE_EGRESS = (ROOT / "docker-compose.egress.yml").read_text(encoding="utf-8")


def _recette(nom: str, texte: str = MAKEFILE) -> str:
    """Extrait la recette d'une cible : les lignes tabulées qui suivent
    immédiatement `<nom>:` (les continuations se terminent par \\)."""
    lignes = texte.splitlines()
    debut = next(
        (i for i, ligne in enumerate(lignes) if re.fullmatch(rf"{re.escape(nom)}:(\s.*|#.*)?", ligne)),
        None,
    )
    assert debut is not None, f"cible {nom} introuvable"
    fin = debut + 1
    while fin < len(lignes) and lignes[fin].startswith("\t"):
        fin += 1
    recette = lignes[debut + 1 : fin]
    assert recette, f"cible {nom} sans recette"
    return "\n".join(recette)


def _vers_shell(recette: str) -> str:
    """Substitue les échappements make pour obtenir un script sh équivalent."""
    valeurs = {
        "COMPOSE_EGRESS": "docker compose -f docker-compose.egress.yml",
        "COMPOSE_PROJECT": "opencode-pipeline",
        "MAKE": "make",
        "IMAGE": "opencode-pipeline",
    }
    for cle, val in valeurs.items():
        recette = recette.replace(f"$({cle})", val)
    return recette.replace("$$", "$")


def test_egress_reset_existe_et_est_phony():
    assert re.search(r"^egress-reset:\s*$", MAKEFILE, re.M), "cible egress-reset absente"
    phony = next(ligne for ligne in MAKEFILE.splitlines() if ligne.startswith(".PHONY:"))
    assert "egress-reset" in phony.split(), "egress-reset absent de .PHONY"


def test_nom_projet_coherent_avec_compose():
    mk = re.search(r"^COMPOSE_PROJECT \?= (\S+)$", MAKEFILE, re.M)
    assert mk, "variable COMPOSE_PROJECT absente du Makefile"
    nom = mk.group(1)
    compose = re.search(r"^name: (\S+)$", COMPOSE_EGRESS, re.M)
    assert compose, "`name:` absent de docker-compose.egress.yml"
    assert nom == compose.group(1), (
        f"COMPOSE_PROJECT={nom} ne correspond pas à name:={compose.group(1)} : "
        "egress-reset purgerait le mauvais label"
    )


def test_reset_purge_par_labels_et_dans_le_bon_ordre():
    r = _recette("egress-reset")
    assert 'docker ps -aq --filter "label=com.docker.compose.project=$(COMPOSE_PROJECT)"' in r
    assert "docker rm -f $$containers" in r, "conteneurs non purgés de force (les endpoints survivraient)"
    assert 'docker network ls --filter "label=com.docker.compose.project=$(COMPOSE_PROJECT)"' in r
    assert "docker network inspect" in r, "les résidus d'endpoint ne sont pas listés"
    assert "docker network disconnect -f" in r, "endpoint fantôme jamais déconnecté"
    assert "docker network rm" in r
    ordre = [r.index(x) for x in ("docker ps -aq", "docker rm -f", "network inspect", "disconnect -f", "network rm")]
    assert ordre == sorted(ordre), "ordre de purge inattendu (rm -f doit précéder la purge réseau)"


def test_reset_ne_touche_ni_volumes_ni_autres_projets():
    r = _recette("egress-reset")
    assert "volume rm" not in r, "les volumes nommés (caches mvn/npm) seraient détruits"
    assert "--volumes" not in r
    assert "down" not in r, (
        "la purge ne passe JAMAIS par compose down : c'est justement compose "
        "(par son intermédiaire) qui est bloqué par l'endpoint fantôme"
    )
    # Chaque commande destructive est ancrée sur l'état collecté par filtre
    # projet : jamais un rm/ps/network global du démon.
    for ligne_recette in r.splitlines():
        for cmd in re.findall(r"docker (?:ps|rm|network (?:ls|rm))[^;\\]*", ligne_recette):
            assert "--filter" in cmd or "$$containers" in cmd or "$$n" in cmd, (
                f"commande docker sans ancrage projet : {cmd.strip()}"
            )


def test_reset_est_tolerant_nechoue_jamais():
    r = _vers_shell(_recette("egress-reset"))
    assert r.count("|| true") >= 4, "les sondes/connexions doivent tolérer l'absence d'état"
    assert 'if [ -n "$containers" ]' in r, "docker rm -f serait appelé à vide"
    # Le seul point non toléré est volontaire : un réseau non supprimable doit
    # AVERTIR visiblement (redémarrage du démon) au lieu d'échouer en silence.
    assert "AVERTISSEMENT" in r and "démon" in r


def test_egress_up_reessaie_exactement_une_fois():
    r = _recette("egress-up")
    assert r.count("egress-reset") == 1, "réessai unique attendu (un seul reset)"
    assert r.count("up -d --build egress-proxy") == 2, "deux tentatives d'up attendues"
    assert "|| {" in r and "}" in r, "la récupération doit être enchaînée au premier up"


def test_egress_up_sans_remove_orphans():
    r = _recette("egress-up")
    assert "--remove-orphans" not in r, (
        "--remove-orphans supprimerait l'agent (créé par l'invocation fusionnée, "
        "même projet compose) à CHAQUE egress-up"
    )


def test_chaine_run_egress_check_egress_agent_up_intacte():
    # Les trois voies passent par egress-up : la récupération les bénéficie toutes.
    assert re.search(r"^run-egress: build egress-up$", MAKEFILE, re.M)
    assert re.search(r"^check-egress: build egress-up$", MAKEFILE, re.M)
    assert re.search(r"^agent-up: build egress-up$", MAKEFILE, re.M)
    assert re.search(r"^check-agent: agent-up$", MAKEFILE, re.M)


@pytest.mark.parametrize("cible", ["egress-reset", "egress-up"])
def test_recettes_sont_du_sh_valable(cible: str):
    recette = _vers_shell(_recette(cible)).lstrip("@")
    r = subprocess.run(
        ["sh", "-n", "-c", recette],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, f"recette {cible} invalide pour sh : {r.stderr}"


def test_recettes_tabulees_garde_incident_atelier():
    """Garde de l'incident d'atelier : les recettes du Makefile doivent rester
    TABULÉES (une édition qui convertit \\t en espaces rend le Makefile
    inanalysable — « missing separator » sur TOUTES les cibles)."""
    for cible in ("egress-reset", "egress-up", "smoke", "build", "check-agent"):
        for ligne in _recette(cible).splitlines():
            assert ligne.startswith("\t"), f"ligne de recette non tabulée ({cible}) : {ligne!r}"
