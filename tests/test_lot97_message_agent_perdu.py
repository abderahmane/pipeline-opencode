"""Lot 97 — le message du service agent n'est plus perdu, et le filet cgroup est visible.

Constat réel (run opérateur, issue #12) : en mode agent, une commande refusée par le
service (sous-arbre cgroup v2 délégué absent — échec fermé du lot 84) revenait
HTTP 200 {returncode: 126, stderr: "<raison>"} et run_remote JETAIT le champ stderr
en mode fusion (stderr=STDOUT) : exit 126, log de tâche vide, extrait console vide.
Trois couches de correctif, chacune testée ici :
  1. agent_runner.run_remote écrit la raison du service dans le log de la tâche
     (préfixe « [AGENT] » en mode fusion — le champ ne porte alors qu'une erreur de
     lancement/capture) ;
  2. cgroups.readiness() sonde le filet pour DE VRAI (création puis suppression
     immédiate d'un sous-groupe) avec un détail actionnable ;
  3. le contrat /health passe en v3 ({ready, required, detail}) : le précontrôle
     (startup_check.check_execution) et make check-agent (config_check.
     check_agent_isolation) refusent un run sur un service qui refusera tout, et
     agent_server.main() annonce l'état dans les logs du conteneur agent lui-même ;
  4. child_environment laisse PATH et HOME DU SERVICE atteindre l'enfant (une
     requête qui les porte reste ignorée) : sans PATH, l'exec d'un nom nu ne
     cherche que /bin:/usr/bin et rate /usr/local/bin (opencode, npm) — le 127
     qui attendait derrière le 126 ; un 127 du service nomme le PATH de l'enfant.
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import subprocess
import threading
from pathlib import Path

import pytest

from opencode_pipeline import (
    agent_runner,
    agent_server,
    cgroups,
    config_check,
    startup_check,
)
from opencode_pipeline.opencode_runner import read_tail, run_task

JETON = "k" * 40


@pytest.fixture
def http_agent(tmp_path):
    """Vrai serveur agent (même motif que test_agent_limits), racine isolée."""

    class Handler(agent_server._Handler):
        token = JETON
        root = tmp_path

    httpd = agent_server.LimitedHTTPServer(("127.0.0.1", 0), Handler, (3, 0.15, 0.35, 0.2))
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    yield httpd, tmp_path
    httpd.shutdown()
    httpd.server_close()
    thread.join(2)


def appel(httpd, path="/health", payload=None):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=3)
    body = None if payload is None else json.dumps(payload)
    try:
        conn.request("GET" if payload is None else "POST", path, body,
                     {"Authorization": f"Bearer {JETON}", "Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), json.loads(response.read())
    finally:
        conn.close()

RAISON = ("cgroup v2 délégué indisponible : la commande de l'agent n'est PAS lancée sans "
          "filet (bloquant sécurité n°4) — déléguez un sous-arbre cgroup v2 au conteneur "
          "(PIPELINE_CGROUP_ROOT, cf. docker-compose.agent.yml) ou posez "
          "PIPELINE_CGROUP_REQUIRED=false en le sachant")

# --- 1. run_remote : la raison du service atteint le log de la tâche -----------------


def _reponse_126(stderr: str) -> dict:
    return {"returncode": 126, "stdout": "", "stderr": stderr,
            "timed_out": False, "not_found": False, "stdout_truncated": False,
            "stderr_truncated": False}


def test_run_remote_mode_fusion_ecrit_la_raison_du_service(monkeypatch, tmp_path):
    """Le scénario exact du run opérateur : service → 126 + raison ; avant le lot, le
    champ stderr était jeté (log vide, extrait console vide — repro lot 97)."""
    monkeypatch.setattr(agent_runner, "_request", lambda *a, **k: _reponse_126(RAISON))
    log = tmp_path / "run.log"
    with open(log, "w") as f:
        proc = agent_runner.run_remote(["opencode", "run"], cwd=tmp_path, timeout=5,
                                       stdout=f, stderr=subprocess.STDOUT)
    assert proc.returncode == 126
    contenu = log.read_text()
    assert "[AGENT] " + RAISON in contenu
    # L'extrait console du runner (read_tail[-500:].strip()) n'est plus vide :
    assert extrait(log)


def extrait(log: Path) -> str:
    return read_tail(log, 2048, marker=False)[-500:].strip()


def test_run_remote_mode_fusion_sans_double_retour_ligne(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_runner, "_request",
                        lambda *a, **k: _reponse_126("panne de capture côté service\n"))
    log = tmp_path / "run.log"
    with open(log, "w") as f:
        agent_runner.run_remote(["npm", "test"], cwd=tmp_path, stdout=f, stderr=subprocess.STDOUT)
    assert log.read_text() == "[AGENT] panne de capture côté service\n"


def test_run_remote_hors_fusion_stderr_sans_prefixe(monkeypatch, tmp_path):
    """Hors fusion, le champ stderr est le stderr de l'enfant : écrit tel quel."""
    sent = {}

    def fake_request(path, payload, environ, timeout):
        sent.update(payload)
        return _reponse_126("stderr de l'enfant\n")

    monkeypatch.setattr(agent_runner, "_request", fake_request)
    log = tmp_path / "run.log"
    with open(log, "w") as f:
        agent_runner.run_remote(["npm", "test"], cwd=tmp_path, stdout=f)
    assert sent["merge_stderr"] is False
    assert log.read_text() == "stderr de l'enfant\n"


def test_run_task_extrait_console_nom_plus_vide(monkeypatch, tmp_path):
    """Bout en bout (le chemin réel du pipeline) : run_task → 126, et le log de la
    tâche porte la raison — le message « Tâche en échec … extrait : » s'affiche."""
    monkeypatch.setenv("AGENT_RUNNER_URL", "http://fixture-agent:8765")
    monkeypatch.setattr(agent_runner, "_request", lambda *a, **k: _reponse_126(RAISON))
    (tmp_path / "repo").mkdir()
    log = tmp_path / "run-59260.log"
    code, sortie = run_task(tmp_path / "repo", "tâche", "opencode/m", timeout=60,
                            log_file=log, max_tries=1)
    assert code == 126
    assert "[AGENT] " + RAISON in sortie
    assert extrait(log)


def test_run_task_sans_raison_service_reste_126_muet_comme_avant(monkeypatch, tmp_path):
    """Un service qui ne dit rien (stderr vide) : 126, log vide — la compatibilité
    amont n'ajoute aucun texte inventé."""
    monkeypatch.setenv("AGENT_RUNNER_URL", "http://fixture-agent:8765")
    monkeypatch.setattr(agent_runner, "_request", lambda *a, **k: _reponse_126(""))
    (tmp_path / "repo").mkdir()
    log = tmp_path / "run.log"
    code, sortie = run_task(tmp_path / "repo", "tâche", "opencode/m", timeout=60,
                            log_file=log, max_tries=1)
    assert code == 126 and sortie == "" and log.read_text() == ""


# --- 2. cgroups.readiness : sonde réelle + détail actionnable ------------------------


def test_readiness_pret_et_sans_residu(tmp_path):
    racine = tmp_path / "delegue"
    racine.mkdir()
    (racine / "cgroup.controllers").write_text("cpuset cpu io\n")
    pret, detail = cgroups.readiness({"PIPELINE_CGROUP_ROOT": str(racine)})
    assert pret and "opérationnel" in detail and str(racine) in detail
    # La sonde ne laisse rien derrière elle : le sous-groupe est supprimé.
    assert [p.name for p in racine.iterdir()] == ["cgroup.controllers"]


def test_readiness_racine_absente_nomme_le_geste(tmp_path):
    racine = tmp_path / "vide"
    racine.mkdir()
    pret, detail = cgroups.readiness({"PIPELINE_CGROUP_ROOT": str(racine)})
    assert not pret
    assert "PIPELINE_CGROUP_ROOT" in detail and "CGROUP_DELEGUE" in detail
    assert "PIPELINE_CGROUP_REQUIRED=false" in detail


@pytest.mark.skipif(os.geteuid() == 0, reason="root contourne chmod 555 : test sans objet (lancer en utilisateur normal)")
def test_readiness_ecriture_refusee_nomme_le_chown(tmp_path):
    racine = tmp_path / "delegue"
    racine.mkdir()
    (racine / "cgroup.controllers").write_text("cpuset\n")
    racine.chmod(0o555)
    try:
        pret, detail = cgroups.readiness({"PIPELINE_CGROUP_ROOT": str(racine)})
    finally:
        racine.chmod(0o755)
    assert not pret
    assert "chown 1000:1000" in detail and "PIPELINE_CGROUP_REQUIRED=false" in detail


def test_readiness_kill_false_explique_le_refus():
    pret, detail = cgroups.readiness({"PIPELINE_CGROUP_KILL": "false"})
    assert not pret
    assert "PIPELINE_CGROUP_KILL=false" in detail and "PIPELINE_CGROUP_REQUIRED" in detail


# --- 3. Contrat /health v3 + précontrôles -------------------------------------------


def test_health_contrat_v3_expose_le_cgroup(http_agent, monkeypatch):
    httpd, root = http_agent
    # Sonde déterministe (la propagation handler→contrat est testée ici ; le
    # geste réel de readiness() l'est avec un `environ` explicite, ci-dessus).
    monkeypatch.setattr(cgroups, "readiness",
                        lambda environ=None: (False, "racine cgroup v2 introuvable sous "
                                                    "/fixture (PIPELINE_CGROUP_ROOT) : CGROUP_DELEGUE absent"))
    monkeypatch.setattr(agent_server, "present_secrets", lambda: [])
    status, _headers, body = appel(httpd)
    assert status == 200 and body["protocol"] == 3
    champ = body["cgroup"]
    assert type(champ["ready"]) is bool and type(champ["required"]) is bool and champ["detail"]
    assert champ["ready"] is False and champ["required"] is True
    assert "CGROUP_DELEGUE" in champ["detail"]


def test_main_annonce_le_filet_manquant_dans_ses_logs(monkeypatch, caplog):
    token = "t" * 40
    env = {"AGENT_RUNNER_TOKEN": token, "AGENT_LISTEN": "127.0.0.1:0",
           "PIPELINE_CGROUP_ROOT": "/fixture/introuvable-cgroup"}
    monkeypatch.setattr(agent_server, "server_limits", lambda e: (4, 1.0, 2.0, 1.0))
    monkeypatch.setattr("opencode_pipeline.logging_setup.configure_logging", lambda: None)

    class FakeServer:
        def __init__(self, address, handler, limits) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def serve_forever(self):
            raise KeyboardInterrupt

    monkeypatch.setattr(agent_server, "LimitedHTTPServer", FakeServer)
    monkeypatch.setattr(agent_server, "deny_proc_inspection", lambda: True)
    with caplog.at_level(logging.WARNING, logger="opencode_pipeline.agent_server"):
        with pytest.raises(KeyboardInterrupt):
            agent_server.main(env)
    assert "TOUTE commande sera refusée" in caplog.text
    assert "CGROUP_DELEGUE" in caplog.text


def _sante(config, **cgroup):
    return {"protocol": 3, "ok": True, "single_execution": True, "secrets": [],
            "workspace_root": str(config.data_dir.resolve()), "max_connections": 8,
            "read_timeout_sec": 5, "request_deadline_sec": 15, "write_timeout_sec": 10,
            "tools": {"opencode": True, "npm": True, "chromium": True, "node": True,
                      "npx": True, "mvn": True, "java": True},
            "cgroup": {"ready": True, "required": True,
                       "detail": "sous-groupe créé puis supprimé : filet opérationnel",
                       **cgroup}}


def test_check_execution_refuse_un_filet_manquant(config, monkeypatch):
    monkeypatch.setenv("AGENT_RUNNER_URL", "http://fixture-agent:8765")
    monkeypatch.setenv("AGENT_RUNNER_TOKEN", "a" * 40)
    monkeypatch.setattr(startup_check.agent_runner, "health",
                        lambda: _sante(config, ready=False,
                                       detail="racine cgroup v2 introuvable : CGROUP_DELEGUE"))
    resultats = startup_check.check_execution(config)
    cgroup = [r for r in resultats if "cgroup" in r.label.lower()]
    assert cgroup and not cgroup[0].ok and cgroup[0].critical
    assert "CGROUP_DELEGUE" in cgroup[0].detail
    # Le critère du précontrôle : un check critique en échec refuse le run.
    assert startup_check._failed(resultats)


def test_check_execution_filet_operationnel(config, monkeypatch):
    monkeypatch.setenv("AGENT_RUNNER_URL", "http://fixture-agent:8765")
    monkeypatch.setenv("AGENT_RUNNER_TOKEN", "a" * 40)
    monkeypatch.setattr(startup_check.agent_runner, "health", lambda: _sante(config))
    resultats = startup_check.check_execution(config)
    cgroup = [r for r in resultats if "cgroup" in r.label.lower()]
    assert cgroup and cgroup[0].ok and not cgroup[0].critical
    assert not startup_check._failed(resultats)


def test_check_execution_sans_filet_assume_avertit_sans_bloquer(config, monkeypatch):
    monkeypatch.setenv("AGENT_RUNNER_URL", "http://fixture-agent:8765")
    monkeypatch.setenv("AGENT_RUNNER_TOKEN", "a" * 40)
    monkeypatch.setattr(startup_check.agent_runner, "health",
                        lambda: _sante(config, required=False))
    resultats = startup_check.check_execution(config)
    cgroup = [r for r in resultats if "cgroup" in r.label.lower()]
    assert cgroup and cgroup[0].critical is False
    assert not startup_check._failed(resultats)


def test_check_execution_refuse_le_contrat_v2(config, monkeypatch):
    """Un service agent d'avant le lot (contrat v2, sans champ cgroup) : refus clair —
    l'image du pipeline et celle de l'agent avancent ensemble."""
    monkeypatch.setenv("AGENT_RUNNER_URL", "http://fixture-agent:8765")
    monkeypatch.setenv("AGENT_RUNNER_TOKEN", "a" * 40)
    info = _sante(config)
    info["protocol"] = 2
    info.pop("cgroup")
    monkeypatch.setattr(startup_check.agent_runner, "health", lambda: info)
    resultats = startup_check.check_execution(config)
    assert not resultats[0].ok and "contrat v3" in resultats[0].detail


def test_check_agent_isolation_detecte_le_filet_manquant(config):
    env = {"AGENT_RUNNER_URL": "http://agent:8765", "AGENT_RUNNER_TOKEN": "t"}
    # Filet manquant : refus critique avec le geste à faire (make check-agent).
    mauvais = config_check.check_agent_isolation(
        config, env, health=lambda: {"secrets": [], "protocol": 3,
                                     "cgroup": {"ready": False, "required": True,
                                                "detail": "racine cgroup v2 introuvable : CGROUP_DELEGUE"}})[0]
    assert not mauvais.ok and mauvais.critical and "CGROUP_DELEGUE" in mauvais.detail
    # Contrat antérieur (pas de champ cgroup) : refus clair, image à mettre à jour.
    vieux = config_check.check_agent_isolation(config, env, health=lambda: {"secrets": []})[0]
    assert not vieux.ok and "contrat v3" in vieux.detail
    # Filet assumé absent (décision explicite) : OK non critique.
    assume = config_check.check_agent_isolation(
        config, env, health=lambda: {"secrets": [], "protocol": 3,
                                     "cgroup": {"ready": False, "required": False,
                                                "detail": "désactivé"}})[0]
    assert assume.ok and not assume.critical
    # Filet opérationnel : OK avec le détail de la sonde.
    bon = config_check.check_agent_isolation(
        config, env, health=lambda: {"secrets": [], "protocol": 3,
                                     "cgroup": {"ready": True, "required": True,
                                                "detail": "filet opérationnel"}})[0]
    assert bon.ok and "filet opérationnel" in bon.detail


# --- 4. child_environment : PATH/HOME du service atteignent l'enfant (lot 97) --------


def test_child_environment_garde_path_home_du_service_pas_de_la_requete():
    """Le 127 derrière le 126 (constat RESOLUTION du repro lot 97) : sans PATH,
    l'exec d'un nom nu ne cherche que /bin:/usr/bin (os.defpath) et rate
    /usr/local/bin (opencode, npm de l'image). Le PATH/HOME du SERVICE — posés
    par le compose, même confiance que les clés IA déjà transmises — atteignent
    l'enfant ; une requête qui les porte reste ignorée (jamais injectables) ;
    les secrets restent exclus des DEUX côtés et le filtre intégral (LD_*,
    BASH_ENV, GIT_*) ne change pas."""
    base = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home/node",
            "ANTHROPIC_API_KEY": "sk-agent", "AGENT_RUNNER_TOKEN": "t" * 40,
            "GITLAB_TOKEN": "glpat-fuité", "LD_PRELOAD": "/maliciel.so"}
    requete = {"PATH": "/maliciel", "HOME": "/autre", "GITLAB_TOKEN": "glpat-injecté",
               "CI": "1", "BASH_ENV": "/script"}
    enfant = agent_server.child_environment(base, requete)
    assert enfant["PATH"] == "/usr/local/bin:/usr/bin:/bin"
    assert enfant["HOME"] == "/home/node"
    assert enfant["CI"] == "1"   # les overrides légitimes passent toujours
    assert "GITLAB_TOKEN" not in enfant and "AGENT_RUNNER_TOKEN" not in enfant
    assert "LD_PRELOAD" not in enfant and "BASH_ENV" not in enfant


def test_child_environment_sans_path_du_service_enfant_sans_path():
    """Pas de PATH dans la base du service : l'enfant n'en a pas non plus — le
    127 du service nomme ce PATH vide (test suivant)."""
    enfant = agent_server.child_environment({"ANTHROPIC_API_KEY": "sk"}, {})
    assert "PATH" not in enfant and "HOME" not in enfant


def test_service_127_nomme_le_path_de_lenfant(http_agent, monkeypatch):
    """Bout en bout : `opencode` n'existe pas sur le PATH DE L'ENFANT — le service
    répond 127 en nommant le PATH de l'enfant (avant le lot : « No such file or
    directory » brut, sans piste).

    Lot 100 : la rédaction initiale présumait « opencode absent du PATH de
    l'environnement de test » — faux sur l'image de test, qui installe opencode
    dans /usr/local/bin (le lot 97 lui-même rend ce PATH atteignable par
    l'enfant). Constat réel (make test sur l'image) : le service trouvait le
    VRAI binaire et le lançait (timeout 5 s côté service) pendant que le client
    mourait à 3 s — TimeoutError, suite rouge sur la machine même que le lot 97
    réparait. Le test contrôle désormais le PATH du service : un répertoire
    VIDE garantit l'absence du nom sur TOUTE machine (le 127 reste instantané,
    qu'opencode existe ou non ailleurs sur l'hôte), et l'assertion renforcée
    nomme EXACTEMENT ce PATH — le contrat « le 127 nomme le PATH de l'enfant »
    est vérifié à la lettre, pas seulement par son marqueur."""
    httpd, root = http_agent
    (root / "repo").mkdir()
    bin_vide = root / "bin-vide"   # PATH du service contrôlé : aucun binaire dedans
    bin_vide.mkdir()
    monkeypatch.setenv("PATH", str(bin_vide))
    status, _h, body = appel(httpd, "/run", {"cmd": ["opencode", "run"],
                                             "cwd": str(root / "repo"), "timeout": 5,
                                             "env": {}, "merge_stderr": True})
    assert status == 200 and body["returncode"] == 127 and body["not_found"] is True
    assert "PATH de l'enfant" in body["stderr"]
    # Lot 100 : le 127 nomme le PATH contrôlé — la preuve que le message porte le
    # PATH de l'ENFANT (hérité du service), ni os.defpath ni un autre PATH.
    assert str(bin_vide) in body["stderr"]
