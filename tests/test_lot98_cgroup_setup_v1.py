"""Lot 98 — un hôte sans cgroup v2 est nommé, la sortie de secours est écrite.

Constat (run opérateur sur un hôte cgroup v1 — conteneur k8s, /sys/fs/cgroup
tmpfs en lecture seule) : `make check-agent` refuse (voulu, lot 84) en
renvoyant à `make cgroup-setup`, et `make cgroup-setup` répond « cgroup v2
indisponible sur l'hôte — cf. GUIDE_EXPLOITATION.md § 7 » : ni le cas détecté
(v1), ni la racine fautive (PIPELINE_CGROUP_ROOT ignoré — chemin en dur),
ni la sortie de secours (PIPELINE_CGROUP_REQUIRED=false dans .env.agent) —
un renvoi à la doc, alors que sur un tel hôte le geste hôte est une impasse
structurelle.

Correctifs gardés ici (le Makefile est analysé statiquement — moule lot 96 —
et la recette est EXÉCUTÉE pour de vrai sur des racines factices) :
  - la recette honore PIPELINE_CGROUP_ROOT (environnement puis .env, défaut
    /sys/fs/cgroup — la même variable que cgroups.configured_root) ;
  - le cas cgroup v1 (hiérarchies memory/pids/systemd) est nommé avec
    l'issue (hôte cgroup v2, ou opt-out tracé) ;
  - l'opt-out est nommé dans les DEUX branches, l'échec reste fermé (exit 1
    AVANT tout sudo : aucune exécution de test ne peut créer quoi que ce
    soit — la racine passée est toujours un tmp_path sans cgroup.controllers) ;
  - .env.agent.example documente l'opt-out ; GUIDE § 7 gagne l'entrée dédiée.

Les tests n'appellent JAMAIS docker, make ni sudo : l'exécution réelle passe
par sh (recette convertie, moule lot 96) avec PIPELINE_CGROUP_ROOT pointé sur
un tmp_path — le garde refuse fermement et sort AVANT les commandes hôte.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAKEFILE = (ROOT / "Makefile").read_text(encoding="utf-8")
AGENT_EXAMPLE = (ROOT / ".env.agent.example").read_text(encoding="utf-8")
GUIDE = (ROOT / "GUIDE_EXPLOITATION.md").read_text(encoding="utf-8")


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
    """Convertit la recette make en script sh équivalent (continuations
    rejoignies, échappements make dé-échappés, @ silencieux retiré)."""
    script = recette.replace("\\\n", " ")
    if script.startswith("@"):
        script = script[1:]
    return script.replace("$$", "$")


def _exec_recette(script: str, env_racine: str | None, cwd: Path, dotenv: str | None = None) -> subprocess.CompletedProcess[str]:
    """Exécute la recette convertie via sh — racine factice obligatoire :
    (env_racine via PIPELINE_CGROUP_ROOT, sinon .env écrit dans cwd). Le garde
    sort en exit 1 AVANT tout sudo : rien ne peut être créé hors du tmp_path."""
    cwd.mkdir(parents=True, exist_ok=True)
    if dotenv is not None:
        (cwd / ".env").write_text(dotenv, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "PIPELINE_CGROUP_ROOT"}
    if env_racine is not None:
        env["PIPELINE_CGROUP_ROOT"] = env_racine
    return subprocess.run(
        ["sh", "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        cwd=cwd,
    )


def test_recette_existe_et_est_phony():
    assert re.search(r"^cgroup-setup:\s*$", MAKEFILE, re.M), "cible cgroup-setup absente"
    phony = next(ligne for ligne in MAKEFILE.splitlines() if ligne.startswith(".PHONY:"))
    assert "cgroup-setup" in phony.split(), "cgroup-setup absent de .PHONY"


def test_recette_tabulee_garde_incident_atelier():
    """Garde de l'incident d'atelier (lots 96/97/98 vécus) : la recette doit
    rester TABULÉE — une édition qui convertit \\t en espaces rend le Makefile
    inanalysable (« missing separator »)."""
    for ligne in _recette("cgroup-setup").splitlines():
        assert ligne.startswith("\t"), f"ligne de recette non tabulée : {ligne!r}"


def test_recette_honore_pipeline_cgroup_root():
    r = _recette("cgroup-setup")
    assert "${PIPELINE_CGROUP_ROOT:-" in r.replace("$$", "$"), (
        "PIPELINE_CGROUP_ROOT de l'environnement non lu — la racine fautive "
        "citée par le message ne serait pas celle du code (configured_root)"
    )
    assert "s/^PIPELINE_CGROUP_ROOT=//p" in r, "le .env n'est pas consulté pour la racine"
    assert "${root:-/sys/fs/cgroup}" in r, "défaut de racine absent (doit rester /sys/fs/cgroup)"


def test_recette_detecte_cgroup_v1_et_nomme_issue():
    r = _recette("cgroup-setup")
    assert "$root/memory" in r and "$root/pids" in r and "$root/systemd" in r, (
        "les hiérarchies cgroup v1 (memory/pids/systemd) ne sont pas détectées"
    )
    assert "hôte cgroup v1 détecté" in r, "le cas cgroup v1 n'est pas nommé"
    assert "IMPOSSIBLE" in r, "l'impossibilité structurelle n'est pas dite"
    assert "PIPELINE_CGROUP_REQUIRED=false" in r and ".env.agent" in r, (
        "la sortie de secours (opt-out tracé) n'est pas nommée dans le cas v1"
    )
    assert "cgroup v2" in r, "l'issue hôte cgroup v2 n'est pas proposée"


def test_recette_message_generique_nomme_optout():
    r = _recette("cgroup-setup")
    assert "cgroup.controllers absent" in r, "la cause (marqueur v2 absent) n'est pas citée"
    assert r.count("PIPELINE_CGROUP_REQUIRED=false") >= 2, (
        "l'opt-out doit être nommé dans les DEUX branches (v1 et générique)"
    )
    assert "CGROUP_DELEGUE" in r, "la variable du montage n'est pas rappelée"


def test_recette_echec_ferme_avant_toute_creation():
    r = _recette("cgroup-setup")
    exit_idx = r.index("exit 1")
    branches = r.index("fi; \\") if "fi; \\" in r else exit_idx
    assert r.index("sudo mkdir") > exit_idx, "sudo serait atteint sur un hôte sans cgroup v2"
    assert r.index("sudo chown") > exit_idx, "sudo serait atteint sur un hôte sans cgroup v2"
    # Un seul exit 1 AVANT tout sudo (les deux branches ferment) ; le lot 115
    # ajoute un DEUXIÈME refus fermé APRÈS le chown (possession du sous-arbre,
    # stat lu en retour) — le garde lot 98 reste le premier.
    assert r.count("exit 1") == 2, (
        "deux refus fermés : garde hôte sans cgroup v2 (lot 98) + possession (lot 115)"
    )
    assert r.rindex("exit 1") > r.index("sudo chown"), "le refus de possession suit le chown"
    assert branches <= exit_idx


def test_recette_est_du_sh_valable():
    script = _vers_shell(_recette("cgroup-setup"))
    r = subprocess.run(["sh", "-n", "-c", script], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, f"recette cgroup-setup invalide pour sh : {r.stderr}"


def test_executee_racine_v1_nomme_le_cas(tmp_path: Path):
    fake = tmp_path / "v1"
    for hierarchie in ("memory", "pids", "systemd"):
        (fake / hierarchie).mkdir(parents=True)
    r = _exec_recette(_vers_shell(_recette("cgroup-setup")), str(fake), tmp_path / "exec1")
    assert r.returncode == 1, f"l'échec doit rester fermé (exit 1), obtenu {r.returncode}"
    assert "hôte cgroup v1 détecté" in r.stderr
    assert "PIPELINE_CGROUP_REQUIRED=false" in r.stderr and ".env.agent" in r.stderr
    assert str(fake) in r.stderr, "la racine fautive réelle doit être citée"
    # Le sous-arbre délégué n'a PAS été créé : sortie avant tout sudo.
    assert not (tmp_path / "exec1" / "sys").exists()


def test_executee_racine_vide_nomme_optout(tmp_path: Path):
    fake = tmp_path / "vide"
    fake.mkdir()
    r = _exec_recette(_vers_shell(_recette("cgroup-setup")), str(fake), tmp_path / "exec2")
    assert r.returncode == 1, f"l'échec doit rester fermé (exit 1), obtenu {r.returncode}"
    assert "cgroup.controllers absent" in r.stderr
    assert "PIPELINE_CGROUP_REQUIRED=false" in r.stderr, "l'opt-out doit être nommé dans la branche générique"


def test_executee_dotenv_lu_et_env_prioritaire(tmp_path: Path):
    script = _vers_shell(_recette("cgroup-setup"))
    fake_env = tmp_path / "racine-env"
    fake_env.mkdir()
    fake_dotenv = tmp_path / "racine-dotenv"
    fake_dotenv.mkdir()
    # .env seul : la racine y est lue quand l'environnement est muet.
    r = _exec_recette(script, None, tmp_path / "exec3", dotenv=f"PIPELINE_CGROUP_ROOT={fake_dotenv}\n")
    assert r.returncode == 1 and str(fake_dotenv) in r.stderr, "la racine du .env n'est pas honorée"
    # L'environnement GAGNE sur le .env (même dialecte que le code).
    r = _exec_recette(script, str(fake_env), tmp_path / "exec4", dotenv=f"PIPELINE_CGROUP_ROOT={fake_dotenv}\n")
    assert r.returncode == 1 and str(fake_env) in r.stderr, "l'environnement doit primer sur le .env"


def test_env_agent_example_documente_optout():
    assert "PIPELINE_CGROUP_REQUIRED=false" in AGENT_EXAMPLE, (
        "l'opt-out doit être documenté dans .env.agent.example — le fichier "
        "que l'opérateur recopie"
    )
    assert "make cgroup-setup" in AGENT_EXAMPLE, "le geste hôte normal doit rester rappelé"
    # Les avertissements secrets du lot 16 restent intacts.
    for secret in ("GITLAB_TOKEN", "TELEGRAM_BOT_TOKEN", "LOG_VIEWER_PASSWORD"):
        assert secret in AGENT_EXAMPLE, f"avertissement secret {secret} perdu"


def test_guide_section7_entree_dediee():
    debut = GUIDE.index("## 7. Dépannage rapide")
    fin = GUIDE.index("## 8.")
    section7 = GUIDE[debut:fin]
    assert "hôte cgroup v1 détecté" in section7, "entrée de dépannage cgroup v1 absente du § 7"
    assert "PIPELINE_CGROUP_REQUIRED=false" in section7 and ".env.agent" in section7, (
        "la sortie de secours doit être nommée dans le § 7"
    )
