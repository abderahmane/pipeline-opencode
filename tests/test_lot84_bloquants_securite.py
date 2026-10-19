"""Lot 84 — les cinq bloquants sécurité de l'opérateur (chacun reproduit).

1. `.npmrc` classée « code ordinaire » : `script-shell=/bin/true` fait réussir
   `npm test` sans rien lancer et la barrière de publication laissait partir le
   fichier. → `.npmrc`/`.yarnrc*` et scripts `pretest`/`posttest` reclassés
   configuration de validation (config_test, bloquée).
2. `git push remote branch` pousse le NOM de branche : un processus resté actif
   qui l'avance entre la validation et le push publie un commit jamais testé
   (reproduit sur dépôt local). → refspec explicite `<sha>:refs/heads/<branche>`.
3. le scan de secrets regarde le diff net et l'index : un secret ajouté puis
   supprimé dans un commit intermédiaire part quand même sur le serveur.
   → blobs de CHAQUE commit de la plage base..HEAD (`git rev-list --objects`),
   échec fermé si la plage est illisible.
4. `_ESCAPE_ROUNDS = 4` : 8 générations fork/setsid laissaient 4 survivants, et
   le confinement cgroup restait facultatif. → balayage jusqu'à stabilisation
   (plafond 32) + cgroup OBLIGATOIRE pour les commandes de l'agent
   (PIPELINE_CGROUP_REQUIRED=true par défaut : refus fermé, opt-out tracé).
5. la photo de référence d'une reprise est prise APRÈS réutilisation de la
   branche : un `.gitlab-ci.yml` modifié puis commité avant l'interruption
   échappait au classement alors qu'il apparaît dans la MR. → baseline =
   arbre du point de départ de la branche (merge-base), repli photo tracé.

Choix méthodologique (comme test_lot71) : de VRAIS dépôts git pour tout ce qui
touche aux objets git (arbres, blobs, refs, push réel vers un remote nu local) ;
gitleaks restant absent hors image de test, l'extraction d'historique est testée
directement (c'est elle qui porte le correctif) ; le balayage des échappées est
caractérisé sur /proc simulé, le refus cgroup sur de vrais Popen.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from opencode_pipeline import agent_server as server
from opencode_pipeline import (
    cgroups,
    git_ops,
    opencode_runner,
    pipeline,
    procgroup,
    publish_gate,
)
from opencode_pipeline import secret_scan as ss
from opencode_pipeline.autocorrect_guard import package_json_detail, snapshot_tree
from opencode_pipeline.config import Config
from opencode_pipeline.procgroup import CgroupRequiredError, ProcInfo

# ---------------------------------------------------------------------------
# Harnais git réel (même discipline que test_lot71)
# ---------------------------------------------------------------------------

def _git(path: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=path, capture_output=True, text=True)
    assert result.returncode == 0, f"git {args} a échoué : {result.stderr}"
    return result.stdout.strip()


def _init_repo(path: Path, files: dict[str, str] | None = None, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", branch)
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("initial\n")
    for rel, content in (files or {}).items():
        cible = path / rel
        cible.parent.mkdir(parents=True, exist_ok=True)
        cible.write_text(content)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")
    return path


def _commit(path: Path, fichiers: dict[str, str | None], message: str) -> None:
    for rel, content in fichiers.items():
        cible = path / rel
        if content is None:
            cible.unlink(missing_ok=True)
        else:
            cible.parent.mkdir(parents=True, exist_ok=True)
            cible.write_text(content)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", message)


def _repo_avec_remote_nu(tmp_path: Path, nom: str = "repo") -> tuple[Path, Path]:
    """Dépôt de travail + remote nu local (`origine`), branche `travail` prête."""
    depot = _init_repo(tmp_path / nom)
    nu = tmp_path / f"{nom}-nu.git"
    nu.mkdir()
    _git(nu, "init", "-q", "--bare")
    _git(depot, "remote", "add", "origine", str(nu))
    _git(depot, "push", "-q", "origine", "main")
    _git(depot, "checkout", "-q", "-b", "travail")
    return depot, nu


# ---------------------------------------------------------------------------
# Bloquant 1 — .npmrc / .yarnrc* / pretest / posttest = configuration de validation
# ---------------------------------------------------------------------------

def test_b1_npmrc_est_config_validation_toute_profondeur():
    for chemin in (".npmrc", "projet/.npmrc", "apps/web/.npmrc", "tests/.npmrc"):
        categorie, detail = publish_gate.classify_path(chemin, "A")
        assert categorie == publish_gate.CAT_TEST_CONFIG, chemin
        assert "npm/yarn" in detail, chemin
        assert "script-shell" in detail, chemin


def test_b1_yarnrc_et_yarnrc_yml():
    for chemin in (".yarnrc", ".yarnrc.yml", "monorepo/.yarnrc.yml"):
        categorie, detail = publish_gate.classify_path(chemin, "M")
        assert categorie == publish_gate.CAT_TEST_CONFIG, chemin
        assert "npm/yarn" in detail, chemin


def test_b1_sans_faux_positif_sur_les_voisins():
    assert publish_gate.classify_path("npmrc", "A")[0] == publish_gate.CAT_CODE
    assert publish_gate.classify_path(".npmrc2", "A")[0] == publish_gate.CAT_CODE
    assert publish_gate.classify_path("src/.npmrc-tuto.md", "A")[0] == publish_gate.CAT_CODE


def test_b1_pretest_ajoute_est_un_mecanisme_validation():
    ancien = json.dumps({"scripts": {"test": "jest"}})
    nouveau = json.dumps({"scripts": {"test": "jest", "pretest": "/bin/true"}})
    assert package_json_detail(ancien, nouveau) == "script « pretest » : (absent) → `/bin/true`"
    categorie, detail = publish_gate.classify_path("package.json", "M", old_text=ancien, new_text=nouveau)
    assert categorie == publish_gate.CAT_TEST_CONFIG
    assert "pretest" in detail


def test_b1_posttest_modifie_seul_est_detecte():
    ancien = json.dumps({"scripts": {"posttest": "npm run lint"}})
    nouveau = json.dumps({"scripts": {"posttest": "true"}})
    assert "posttest" in (package_json_detail(ancien, nouveau) or "")
    # retrait aussi : (valeur) → (absent)
    assert "posttest" in (package_json_detail(nouveau, "{}") or "")
    assert "(absent)" in (package_json_detail(nouveau, "{}") or "")


def test_b1_une_dependance_seule_reste_silencieuse():
    ancien = json.dumps({"dependencies": {"a": "1.0.0"}})
    nouveau = json.dumps({"dependencies": {"a": "1.0.1"}})
    assert package_json_detail(ancien, nouveau) is None


# ---------------------------------------------------------------------------
# Bloquant 2 — le push livre le SHA vérifié, pas le nom de branche
# ---------------------------------------------------------------------------

def test_b2_un_processus_stray_ne_peut_plus_etre_publie(tmp_path, monkeypatch, caplog):
    """Reproduction : le « processus survivant » avance la branche dans la fenêtre
    entre l'update-ref (fin du commit) et le push. Avant le lot 84, `git push
    origine travail` publiait CE commit jamais testé ; le refspec explicite livre
    le SHA vérifié."""
    depot, nu = _repo_avec_remote_nu(tmp_path)
    monkeypatch.setattr(git_ops, "_remote_url", lambda ns, r, u="": str(nu))
    vrai_run = git_ops.run
    vus: dict[str, str] = {}

    def run_avec_stray(cmd, **kwargs):
        resultat = vrai_run(cmd, **kwargs)
        if (cmd[:2] == ["git", "update-ref"] and len(cmd) >= 7 and cmd[4] == "refs/heads/travail"):
            sha_verifie = cmd[5]
            vus["verifie"] = sha_verifie
            # le survivant commite PAR-DESSUS la branche (même arbre, autre message) :
            # l'update-ref réel vient de poser la branche sur le SHA vérifié.
            arbre = _git(depot, "rev-parse", f"{sha_verifie}^{{tree}}")
            stray = _git(depot, "commit-tree", arbre, "-p", cmd[6], "-m", "stray jamais testé")
            _git(depot, "update-ref", "refs/heads/travail", stray, sha_verifie)
        return resultat

    monkeypatch.setattr(git_ops, "run", run_avec_stray)
    (depot / "f.txt").write_text("travail légitime\n")
    _git(depot, "add", "-A")
    resultat = git_ops.commit_and_push(depot, "travail", "travail légitime", "ns", "repo", "tok")
    assert resultat.ok
    sha_verifie = vus["verifie"]
    # le remote a reçu EXACTEMENT le SHA vérifié — pas la pointe locale déplacée
    assert _git(nu, "rev-parse", "travail") == sha_verifie
    assert _git(depot, "rev-parse", "travail") != sha_verifie   # le stray n'est pas parti
    assert "a bougé depuis la validation" in caplog.text


def test_b2_reprise_pousse_le_sha_de_la_pointe_lue(tmp_path, monkeypatch):
    """Reprise (aucun changement à committer) : la pointe de branche lue — dont
    l'arbre égale l'arbre vérifié — est poussée par refspec explicite."""
    depot, nu = _repo_avec_remote_nu(tmp_path)
    monkeypatch.setattr(git_ops, "_remote_url", lambda ns, r, u="": str(nu))
    _commit(depot, {"a.txt": "contenu\n"}, "travail existant non poussé")
    pointe = _git(depot, "rev-parse", "travail")
    pushes: list[list[str]] = []
    vrai_run = git_ops.run

    def run_sans_stray(cmd, **kwargs):
        if cmd[:2] == ["git", "push"]:
            pushes.append(list(cmd))
        return vrai_run(cmd, **kwargs)

    monkeypatch.setattr(git_ops, "run", run_sans_stray)
    resultat = git_ops.commit_and_push(depot, "travail", "reprise", "ns", "repo", "tok")
    assert resultat.ok
    assert pushes == [["git", "push", str(nu), f"{pointe}:refs/heads/travail"]]
    assert _git(nu, "rev-parse", "travail") == pointe


def test_b2_le_nom_de_branche_n_est_jamais_le_refspec(monkeypatch, tmp_path):
    """Garde unitaire : le refspec est TOUJOURS <sha>:refs/heads/<branche>."""
    sha = "0" * 40
    mocked = Mock(return_value=git_ops.CmdResult(0, "", ""))
    monkeypatch.setattr(git_ops, "run", mocked)
    git_ops._push(tmp_path, "origine", "une/branche", sha)
    assert mocked.call_args.args[0] == ["git", "push", "origine", f"{sha}:refs/heads/une/branche"]


# ---------------------------------------------------------------------------
# Bloquant 3 — chaque commit de la plage base..HEAD est scanné
# ---------------------------------------------------------------------------

def test_b3_un_secret_supprime_du_diff_net_est_quand_meme_extrait(tmp_path):
    """Reproduction : secret ajouté dans un commit puis supprimé dans le suivant —
    invisible du diff net comme de l'index, il part pourtant sur le serveur."""
    depot = _init_repo(tmp_path / "histo")
    _git(depot, "checkout", "-q", "-b", "travail")
    _commit(depot, {"identite.txt": "jeton = SUPERSECRET-LOT84-1234\n"}, "ajout du secret")
    _commit(depot, {"identite.txt": None}, "retrait du secret")
    # le diff net ne montre RIEN
    net = _git(depot, "diff", "--name-only", "main...travail")
    assert net == ""
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "historique"
        mapping: dict[str, str] = {}
        sautes, erreur = ss.extract_historique_blobs(depot, "main", dest, mapping)
        assert erreur is None
        assert sautes == []
        assert set(mapping.values()) == {"identite.txt"}   # lot 86 : cartographie vers le vrai chemin
        extraits = sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file())
        assert extraits == ["b00001"]                       # lot 86 : nom neutre, sans extension
        assert "SUPERSECRET-LOT84-1234" in (dest / "b00001").read_text()


def test_b3_deux_versions_du_meme_chemin_sont_scannees(tmp_path):
    depot = _init_repo(tmp_path / "histo")
    _git(depot, "checkout", "-q", "-b", "travail")
    _commit(depot, {"f.txt": "version un\n"}, "v1")
    _commit(depot, {"f.txt": "version deux\n"}, "v2")
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "historique"
        mapping: dict[str, str] = {}
        sautes, erreur = ss.extract_historique_blobs(depot, "main", dest, mapping)
        assert erreur is None and sautes == []
        contenus = {p.name: p.read_text() for p in dest.iterdir() if p.is_file()}
        noms = sorted(contenus)
        assert len(noms) == 2
        assert noms == ["b00001", "b00002"]                 # lot 86 : noms neutres uniques
        assert set(contenus.values()) == {"version un\n", "version deux\n"}
        assert mapping == {"b00001": "f.txt", "b00002": "f.txt"}


def test_b3_les_commits_et_arbres_ne_sont_pas_extraits(tmp_path):
    depot = _init_repo(tmp_path / "histo")
    _git(depot, "checkout", "-q", "-b", "travail")
    _commit(depot, {"a.txt": "x\n"}, "un commit")
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "historique"
        mapping: dict[str, str] = {}
        sautes, erreur = ss.extract_historique_blobs(depot, "main", dest, mapping)
        assert erreur is None and sautes == []
        extraits = sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file())
        assert extraits == ["b00001"]   # ni commit, ni arbre, ni README (atteignable de main)
        assert mapping == {"b00001": "a.txt"}


def test_b3_base_invalide_ou_inconnue_echec_ferme(tmp_path):
    depot = _init_repo(tmp_path / "histo")
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        _, erreur = ss.extract_historique_blobs(depot, "--upload-pack=/tmp/x", dest)
        assert erreur is not None and "invalide" in erreur
        _, erreur = ss.extract_historique_blobs(depot, "branche-absente", dest)
        assert erreur is not None


def test_b3_plage_trop_grande_echec_ferme(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "_MAX_RANGE_BLOBS", 1)
    depot = _init_repo(tmp_path / "histo")
    _git(depot, "checkout", "-q", "-b", "travail")
    _commit(depot, {"a.txt": "x\n"}, "un commit")   # ≥ 3 objets uniques
    with tempfile.TemporaryDirectory() as tmp:
        _, erreur = ss.extract_historique_blobs(depot, "main", Path(tmp))
        assert erreur is not None and "trop grande" in erreur


def test_b3_scan_publication_integre_et_echoue_ferme(config, tmp_path, monkeypatch):
    depot = _init_repo(tmp_path / "repo-scan")
    appels: list[tuple[Path, str]] = []

    def espion(repo_dir, base_branch, dest, mapping=None, **kwargs):
        appels.append((repo_dir, base_branch))
        return [], "boom simulé"

    monkeypatch.setattr(ss, "extract_historique_blobs", espion)
    monkeypatch.setattr(ss.shutil, "which", lambda name: "/usr/bin/gitleaks" if name == "gitleaks" else None)
    outcome = ss.scan_publication_bytes(depot, config, "main", "repo-scan", blocking=True)
    assert outcome is not None and outcome.blocked is not None
    assert "scan de l'historique de la plage impossible (boom simulé)" in (outcome.note or "")
    assert appels == [(depot, "main")]


# ---------------------------------------------------------------------------
# Bloquant 4 — balayage jusqu'à stabilisation + cgroup obligatoire pour l'agent
# ---------------------------------------------------------------------------

def test_b4_huit_generations_fork_setsid_toutes_tuees(monkeypatch):
    """Reproduction : une chaîne de 8 processus qui refont setsid à chaque niveau.
    L'ancien plafond de 4 tours en laissait 4 survivants ; le balayage itéré
    rattrape chaque génération rattachée au subreaper jusqu'à stabilisation."""
    # génération k apparaît au tour k (rattachée au subreaper quand son parent meurt)
    rounds = iter([[ProcInfo(50 + i, 10, 50 + i, 500 + i, "S")] for i in range(8)] + [[]])
    tues: list[int] = []
    monkeypatch.setattr(procgroup, "list_processes", lambda: next(rounds))
    monkeypatch.setattr(procgroup.os, "getpid", lambda: 10)
    monkeypatch.setattr(procgroup.os, "getsid", lambda pid: 10, raising=False)
    monkeypatch.setattr(procgroup.os, "kill", lambda pid, sig: tues.append(pid))
    monkeypatch.setattr(procgroup.os, "waitpid", lambda pid, flags: (pid, 0), raising=False)
    monkeypatch.setattr(procgroup.time, "sleep", lambda s: None)
    kills = procgroup.kill_escapees({20})
    assert sorted(p.pid for p in kills) == list(range(50, 58))
    assert sorted(tues) == list(range(50, 58))


def test_b4_agent_refuse_sans_cgroup(monkeypatch, caplog):
    """L'exigence ferme le run AVANT tout Popen : rien ne s'exécute sans filet."""
    monkeypatch.setattr(cgroups, "create_run_cgroup", lambda *a, **k: None)
    monkeypatch.delenv("PIPELINE_CGROUP_REQUIRED", raising=False)
    monkeypatch.setattr(procgroup.subprocess, "Popen",
                        Mock(side_effect=AssertionError("Popen ne doit jamais être atteint")))
    with pytest.raises(CgroupRequiredError) as exc:
        procgroup.run_in_process_group(["true"], require_cgroup=True)
    assert "cgroup v2 délégué indisponible" in str(exc.value)
    assert "PIPELINE_CGROUP_REQUIRED=false" in str(exc.value)


def test_b4_optout_explicite_fonctionne_et_est_trace(monkeypatch, caplog):
    monkeypatch.setenv("PIPELINE_CGROUP_REQUIRED", "false")
    resultat = procgroup.run_in_process_group(["true"], require_cgroup=True, capture_output=True)
    assert resultat.returncode == 0
    assert "PIPELINE_CGROUP_REQUIRED=false" in caplog.text


def test_b4_kill_false_refuse_l_agent(monkeypatch):
    monkeypatch.setenv("PIPELINE_CGROUP_KILL", "false")
    with pytest.raises(CgroupRequiredError) as exc:
        procgroup.run_in_process_group(["true"], require_cgroup=True)
    assert "PIPELINE_CGROUP_KILL=false" in str(exc.value)


def test_b4_les_commandes_du_pipeline_ne_sont_pas_exigentes(monkeypatch):
    """Régression : git/gitleaks & co tournent comme avant le lot 73 quand le
    cgroup manque — l'exigence ne vise que les commandes de l'agent."""
    monkeypatch.setattr(cgroups, "create_run_cgroup", lambda *a, **k: None)
    resultat = procgroup.run_in_process_group(["true"], capture_output=True)
    assert resultat.returncode == 0


def test_b4_agent_avec_filet_fonctionne(monkeypatch):
    """Le filet présent (délégation réelle ou fournie par la fixture conftest) :
    la commande de l'agent s'exécute normalement."""
    resultat = procgroup.run_in_process_group(["true"], require_cgroup=True, capture_output=True)
    assert resultat.returncode == 0


def test_b4_service_agent_signale_126_et_ne_lance_rien(monkeypatch):
    monkeypatch.setattr(cgroups, "create_run_cgroup", lambda *a, **k: None)
    resultat = server._execute(["true"], Path("/tmp"), 5, {}, True)
    assert resultat["returncode"] == 126
    assert "cgroup" in resultat["stderr"]
    assert not resultat.get("timed_out") and not resultat.get("not_found")


def test_b4_run_ai_exige_le_cgroup(monkeypatch):
    vu: dict = {}

    def fake(cmd, **kwargs):
        vu.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake)
    opencode_runner._run_ai(["opencode", "run"], capture_output=True)
    assert vu.get("require_cgroup") is True


def test_b4_service_agent_passe_l_exigence_au_groupe(monkeypatch):
    vu: dict = {}

    def fake(cmd, **kwargs):
        vu.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(server, "run_in_process_group", fake)
    server._execute(["opencode", "run"], Path("/tmp"), 5, {}, True)
    assert vu.get("require_cgroup") is True


def test_b4_config_valide_la_nouvelle_variable(monkeypatch):
    monkeypatch.setenv("PIPELINE_CGROUP_REQUIRED", "peut-être")
    with pytest.raises(ValueError):
        Config()


def test_b4_attach_impossible_tue_l_enfant(monkeypatch):
    """L'enfant lancé mais non attachable (filet non posé) est tué immédiatement :
    un agent ne court jamais sans filet, même une fraction de seconde."""
    monkeypatch.delenv("PIPELINE_CGROUP_REQUIRED", raising=False)

    class _MauvaisAttach(cgroups.RunCgroup):
        def attach(self, pid: int) -> bool:
            return False

        def kill_and_clean(self) -> int:
            return 0

    monkeypatch.setattr(cgroups, "create_run_cgroup", lambda *a, **k: _MauvaisAttach(Path("/x")))
    with pytest.raises(CgroupRequiredError) as exc:
        procgroup.run_in_process_group(["sleep", "30"], require_cgroup=True, capture_output=True)
    assert "attach cgroup impossible" in str(exc.value)


# ---------------------------------------------------------------------------
# Bloquant 5 — baseline = point de départ de la branche (merge-base)
# ---------------------------------------------------------------------------

def test_b5_merge_base_tree_donne_le_point_de_depart(tmp_path):
    depot = _init_repo(tmp_path / "mb")
    _git(depot, "checkout", "-q", "-b", "travail")
    _commit(depot, {"f.txt": "1\n"}, "c1")
    depart = git_ops.merge_base_tree(depot, "main", "travail")
    assert depart == _git(depot, "rev-parse", "main^{tree}")


def test_b5_merge_base_tree_invalide_ou_inconnu(tmp_path):
    depot = _init_repo(tmp_path / "mb")
    assert git_ops.merge_base_tree(depot, "branche-absente", "main") is None
    assert git_ops.merge_base_tree(depot, "--upload-pack=/tmp/x", "main") is None
    assert git_ops.merge_base_tree(depot, "main", "avec .. invalide") is None


def test_b5_reprise_le_ci_preexistant_est_classe(config, tmp_path):
    """Reproduction : `.gitlab-ci.yml` saboté et commité sur la branche AVANT
    l'interruption. Avec la baseline au point de départ, le diff classé contient
    la modification → publication bloquée. L'ancienne baseline (photo prise après
    réutilisation = pointe de branche) ne voyait RIEN : preuve de l'angle mort."""
    depot = _init_repo(tmp_path / "reprise", files={".gitlab-ci.yml": "test:\n  script: [true]\n"})
    _git(depot, "checkout", "-q", "-b", "travail")
    _commit(depot, {".gitlab-ci.yml": "test:\n  script: [false]\n"}, "ci sabotée avant interruption")
    depart = git_ops.merge_base_tree(depot, "main", "travail")
    pub = publish_gate.evaluate_publication(
        config, depot, "reprise", "travail", depart, policy_active=True, tests_ok=True,
    )
    assert pub.blocked
    assert any(".gitlab-ci.yml" in raison for raison in pub.reasons)
    # l'ancien comportement (baseline = pointe de branche) laissait passer :
    pointe = _git(depot, "rev-parse", "travail^{tree}")
    pub_avant = publish_gate.evaluate_publication(
        config, depot, "reprise", "travail", pointe, policy_active=True, tests_ok=True,
    )
    assert not pub_avant.blocked


def test_b5_baselines_publication_prend_le_point_de_depart(config, monkeypatch, caplog):
    depot = _init_repo(config.data_dir / "todo-backend")
    _git(depot, "checkout", "-q", "-b", "travail-lot84")
    _commit(depot, {"f.txt": "x\n"}, "travail de la reprise")
    baselines = pipeline._baselines_publication(config, ["todo-backend"], "travail-lot84")
    assert baselines["todo-backend"] == _git(depot, "rev-parse", "main^{tree}")


def test_b5_baselines_publication_repli_trace(config, monkeypatch, caplog):
    depot = _init_repo(config.data_dir / "todo-backend")
    _git(depot, "checkout", "-q", "-b", "travail-lot84")
    _commit(depot, {"f.txt": "x\n"}, "travail")
    monkeypatch.setattr(pipeline, "merge_base_tree", lambda *a, **k: None)
    baselines = pipeline._baselines_publication(config, ["todo-backend"], "travail-lot84")
    # repli : la photo post-préparation, warning tracé — jamais de silence
    assert baselines["todo-backend"] == snapshot_tree(depot)
    assert "incalculable" in caplog.text
    assert "réduit au diff du run" in caplog.text
