"""Lot 73 — « Sécurité et isolation » : les 6 constats opérateur, fermés et prouvés.

1. Liste blanche des variables d'environnement vers l'agent (NPM_CONFIG__AUTH,
   URL de proxy avec identifiant/mot de passe ne passent plus, et leurs valeurs
   ne reviennent plus en clair dans les réponses) ;
2. Confinement cgroup par exécution (les descendants setsid à toute profondeur
   survivent au killpg + subreaper : 3/7 dans l'audit opérateur) ;
3. Approbation des issues liée à une EMPREINTE du texte réellement exécuté
   (une correction pendant la préparation n'est plus ignorée en silence) ;
4. Périmètre réseau par CLIENT : l'agent n'a plus GitLab ni Telegram (canal de
   fuite fermé) — vérification statique ici, réelle dans Docker via
   scripts/verif_egress_agent.sh ;
5. AgentShield fail-closed (couvert aussi par test_agentshield : vraie clé
   Azure d'un lockfile jamais ignorée, rapport vide jamais « sain ») ;
6. Settings Maven écrits dans le volume partagé en mode agent (le /tmp du
   pipeline n'existe pas dans le conteneur de l'agent).
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from opencode_pipeline import (
    agent_runner,
    agent_server,
    agentshield,
    cgroups,
    gitlab_client,
    pipeline,
    procgroup,
    tests_runner,
)
from opencode_pipeline import egress as egress_mod
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.gitlab_client import (
    GitLabClient,
    IssueTextChangedError,
    issue_text_fingerprint,
)
from opencode_pipeline.hardening import (
    ALLOW_EXTRA_ENV_VAR,
    dropped_env_names,
    untrusted_env,
)
from opencode_pipeline.output_redaction import SecretStream, redact_known

# ---------------------------------------------------------------------------
# 1. Liste blanche d'environnement + redaction
# ---------------------------------------------------------------------------

def test_allowlist_keeps_system_proxy_certificates_and_provider_prefixes():
    env = untrusted_env({
        "PATH": "/bin", "HOME": "/root", "LANG": "fr_FR.UTF-8",
        "HTTPS_PROXY": "http://proxy:3128", "NO_PROXY": "localhost",
        "NODE_EXTRA_CA_CERTS": "/etc/ca.pem", "NPM_CONFIG_REGISTRY": "https://npm.corp",
        "ANTHROPIC_API_KEY": "sk-a", "OPENAI_BASE_URL": "https://api.corp/v1",
        "AZURE_OPENAI_API_KEY": "sk-az",
    })
    assert env["PATH"] == "/bin" and env["HTTPS_PROXY"] == "http://proxy:3128"
    assert env["NPM_CONFIG_REGISTRY"] == "https://npm.corp"
    assert env["ANTHROPIC_API_KEY"] == "sk-a" and env["OPENAI_BASE_URL"] == "https://api.corp/v1"
    assert env["AZURE_OPENAI_API_KEY"] == "sk-az" and env["NODE_EXTRA_CA_CERTS"] == "/etc/ca.pem"


def test_unknown_and_sensitive_names_are_dropped_by_default():
    env = untrusted_env({
        "PATH": "/bin",
        "NPM_CONFIG__AUTH": "jeton-npm-en-clair",
        "NPM_TOKEN": "jeton-npm-2",
        "MY_SERVICE_TOKEN": "secret-atypique",
        "DEPLOY_PASSWORD": "mot-de-passe",
        "CORP_PROXY_URL": "http://user:pass@proxy:8080",
    })
    assert "NPM_CONFIG__AUTH" not in env and "NPM_TOKEN" not in env
    assert "MY_SERVICE_TOKEN" not in env and "DEPLOY_PASSWORD" not in env
    assert "CORP_PROXY_URL" not in env   # hors liste : un URL à credentials ne passe plus


def test_extra_names_are_honored_but_never_the_pipeline_secrets():
    env = untrusted_env({
        "PATH": "/bin",
        ALLOW_EXTRA_ENV_VAR: "MY_SERVICE_TOKEN, AWS_ACCESS_KEY_ID",
        "MY_SERVICE_TOKEN": "choix-opérateur",
        "AWS_ACCESS_KEY_ID": "AKIA...",
        "GITLAB_TOKEN": "glpat-pipeline",
        "PIPELINE_GIT_TOKEN": "glpat-git",
    })
    assert env["MY_SERVICE_TOKEN"] == "choix-opérateur"
    assert env["AWS_ACCESS_KEY_ID"] == "AKIA..."
    # Les secrets du pipeline restent retirés MÊME listés dans l'extension.
    assert "GITLAB_TOKEN" not in env and "PIPELINE_GIT_TOKEN" not in env


def test_dropped_env_names_lists_what_will_be_cut():
    dropped = dropped_env_names({"PATH": "/bin", "HIDDEN_VAR": "x", "GITLAB_TOKEN": "s"})
    assert "HIDDEN_VAR" in dropped and "GITLAB_TOKEN" not in dropped and "PATH" not in dropped


def _config(tmp_path, **env):
    return Config(
        repos=[RepoConfig("todo-backend", "node")],
        data_dir=tmp_path / "data",
        gitlab_token="fake-gitlab-token",
        telegram_bot_token="fake-telegram-token",
        telegram_chat_id="12345",
        secret_scan_enabled=False,
        **env,
    )


def test_config_rejects_malformed_extra_names(tmp_path, monkeypatch):
    monkeypatch.setenv(ALLOW_EXTRA_ENV_VAR, "GOOD_NAME,BAD-NAME")
    with pytest.raises(ValueError, match="PIPELINE_AGENT_ENV_ALLOW_EXTRA"):
        _config(tmp_path)


def test_config_accepts_valid_extra_names(tmp_path, monkeypatch):
    monkeypatch.setenv(ALLOW_EXTRA_ENV_VAR, "GOOD_NAME, SECOND_ONE")
    _config(tmp_path)   # ne lève pas


def test_npm_auth_value_never_returns_in_clear():
    out = redact_known("npm notice auth fournie: NPM_CONFIG__AUTH=jeton-npm-secret",
                       {"NPM_CONFIG__AUTH": "jeton-npm-secret"})
    assert "jeton-npm-secret" not in out and "***" in out


def test_proxy_url_value_never_returns_in_clear():
    out = redact_known("using proxy http://bob:s3cret@proxy.corp:8080 for fetch",
                       {"HTTPS_PROXY": "http://bob:s3cret@proxy.corp:8080"})
    assert "s3cret" not in out and "bob" not in out


def test_unknown_cred_urls_are_masked_generically():
    cleaned = redact_known("npm ERR! network fetch failed: https://build:s3cret@registry.corp/pkg")
    assert "s3cret" not in cleaned
    assert "https://***@registry.corp/pkg" in cleaned


def test_emails_and_non_network_schemes_are_not_masked():
    text = "écris à jean.dupont@exemple.fr ou mailto:jean@exemple.fr pour le rapport"
    assert redact_known(text) == text


def test_oauth_like_names_are_not_masked():
    out = redact_known("domaine oauth: exemple-domaine", {"OAUTH_DOMAIN": "exemple-domaine"})
    assert "exemple-domaine" in out   # AUTH n'est pas un préfixe libre : OAUTH ≠ secret


def test_cred_url_masked_across_stream_chunks():
    stream = SecretStream({"HTTPS_PROXY": "http://bob:s3cret@proxy.corp:8080"})
    out = stream.feed(b"connect via http://bob:s3cr") + stream.feed(b"et@proxy.corp:8080 ok\n")
    out += stream.finish()
    assert b"s3cret" not in out and b"***" in out


# ---------------------------------------------------------------------------
# 1 bis. Canal agent : credentials de proxy retirés, secrets jamais
# ---------------------------------------------------------------------------

def test_env_overrides_strip_proxy_credentials():
    child = {"HTTPS_PROXY": "http://bob:s3cret@proxy.corp:8080",
             "NO_PROXY": "localhost,127.0.0.1", "ECC_HOOK_PROFILE": "strict"}
    base = {"HTTPS_PROXY": "http://interne:3128"}
    kept, dropped = agent_runner.env_overrides(child, base)
    assert kept["HTTPS_PROXY"] == "http://proxy.corp:8080"   # userinfo retiré
    assert kept["NO_PROXY"] == "localhost,127.0.0.1"
    assert kept["ECC_HOOK_PROFILE"] == "strict" and dropped == []


def test_env_overrides_keeps_a_plain_proxy_untouched():
    kept, _ = agent_runner.env_overrides({"HTTPS_PROXY": "http://proxy:3128"}, {"HTTPS_PROXY": "autre"})
    assert kept["HTTPS_PROXY"] == "http://proxy:3128"


def test_child_environment_never_carries_pipeline_secrets():
    base = {"PATH": "/bin", "ANTHROPIC_API_KEY": "sk-agent", "AGENT_RUNNER_TOKEN": "t" * 40,
            "GITLAB_TOKEN": "glpat-fuité"}
    request = {"CI": "1", "GITLAB_TOKEN": "glpat-injecté"}
    child = agent_server.child_environment(base, request)
    assert child["ANTHROPIC_API_KEY"] == "sk-agent"   # clés du service : légitimes
    assert child["CI"] == "1"
    assert "GITLAB_TOKEN" not in child and "AGENT_RUNNER_TOKEN" not in child


# ---------------------------------------------------------------------------
# 2. Cgroup par exécution
# ---------------------------------------------------------------------------

def _fake_root(tmp_path):
    root = tmp_path / "cgroup"
    root.mkdir()
    (root / "cgroup.controllers").write_text("memory pids")
    return root


def test_cgroup_disabled_by_flag(tmp_path):
    root = _fake_root(tmp_path)
    assert cgroups.create_run_cgroup({"PIPELINE_CGROUP_ROOT": str(root), "PIPELINE_CGROUP_KILL": "false"}) is None


def test_cgroup_unavailable_when_root_is_not_v2(tmp_path):
    assert cgroups.create_run_cgroup({"PIPELINE_CGROUP_ROOT": str(tmp_path / "absent")}) is None


def test_runcgroup_lifecycle_with_fake_root(tmp_path):
    root = _fake_root(tmp_path)
    cg = cgroups.create_run_cgroup({"PIPELINE_CGROUP_ROOT": str(root)})
    assert cg is not None and cg.path.parent == root
    assert cg.attach(4242)
    assert (cg.path / "cgroup.procs").read_text().strip() == "4242"
    (cg.path / "cgroup.kill").write_text("")
    (cg.path / "cgroup.procs").write_text("4242\n4243\n")
    assert cg.kill_and_clean() == 2
    assert (cg.path / "cgroup.kill").read_text().strip() == "1"


def test_runcgroup_fallback_kill_without_cgroup_kill_file(tmp_path, monkeypatch):
    root = _fake_root(tmp_path)
    cg = cgroups.create_run_cgroup({"PIPELINE_CGROUP_ROOT": str(root)})
    procs = cg.path / "cgroup.procs"
    procs.write_text("111\n222\n")
    killed: list[int] = []

    def fake_kill(pid, sig):
        killed.append(pid)
        restants = [p for p in procs.read_text().split() if int(p) != pid]
        procs.write_text("".join(f"{p}\n" for p in restants))

    monkeypatch.setattr(cgroups.os, "kill", fake_kill)
    monkeypatch.setattr(cgroups.time, "sleep", lambda *_: None)
    assert cg.kill_and_clean() == 2
    assert sorted(killed) == [111, 222]


class _SpyCgroup:
    def __init__(self):
        self.attached: int | None = None
        self.sweeps = 0
        self.cleaned = 0

    def attach(self, pid):
        self.attached = pid
        return True

    def kill_and_clean(self):
        self.sweeps += 1
        return self.cleaned


def test_run_in_process_group_attaches_and_sweeps(tmp_path, monkeypatch):
    spy = _SpyCgroup()
    monkeypatch.setattr(procgroup.cgroups, "create_run_cgroup", lambda *a, **k: spy)
    result = procgroup.run_in_process_group(["true"], cwd=tmp_path, capture_output=True)
    assert result.returncode == 0
    assert isinstance(spy.attached, int) and spy.attached > 0
    assert spy.sweeps == 1


def test_run_in_process_group_cleans_cgroup_when_command_missing(tmp_path, monkeypatch):
    spy = _SpyCgroup()
    monkeypatch.setattr(procgroup.cgroups, "create_run_cgroup", lambda *a, **k: spy)
    with pytest.raises(FileNotFoundError):
        procgroup.run_in_process_group(["commande-inexistante-lot73"], cwd=tmp_path)
    assert spy.sweeps == 1   # pas de cgroup orphelin derrière un échec de lancement


def test_cgroup_real_availability_is_never_fatal(tmp_path):
    """Filet best-effort : disponible ou non, `true` doit s'exécuter normalement."""
    result = procgroup.run_in_process_group(["true"], cwd=tmp_path, capture_output=True)
    assert result.returncode == 0


# ---------------------------------------------------------------------------
# 3. Empreinte du texte réellement exécuté
# ---------------------------------------------------------------------------

def test_issue_to_task_carries_the_text_fingerprint(sample_issue):
    task = gitlab_client.issue_to_task(sample_issue)
    assert task is not None
    assert task["TextFingerprint"] == issue_text_fingerprint(sample_issue)
    modifiée = dict(sample_issue, description="## Prompt\nTEXTE CORRIGÉ")
    assert issue_text_fingerprint(modifiée) != task["TextFingerprint"]


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_set_status_confirmed_detects_a_corrected_text(monkeypatch):
    client = GitLabClient("tok", base_url="https://gitlab.example")
    issue_relu = {"iid": 9, "state": "opened", "labels": ["status::in_progress"],
                  "title": "Endpoint ping", "description": "## Prompt\nTEXTE CORRIGÉ"}
    monkeypatch.setattr(client, "_put", lambda *a, **k: _FakeResponse({}))
    monkeypatch.setattr(client, "_get", lambda *a, **k: _FakeResponse(issue_relu))
    approve = issue_text_fingerprint({"title": "Endpoint ping", "description": "## Prompt\nTEXTE ORIGINAL"})
    with pytest.raises(IssueTextChangedError, match="modifié depuis le chargement"):
        client.set_status_confirmed("proj", 9, "status::in_progress", ["status::todo"],
                                    expected_text_fingerprint=approve)


def test_set_status_confirmed_accepts_unchanged_text(monkeypatch):
    client = GitLabClient("tok", base_url="https://gitlab.example")
    issue_relu = {"iid": 9, "state": "opened", "labels": ["status::in_progress"],
                  "title": "Endpoint ping", "description": "## Prompt\nTEXTE ORIGINAL"}
    monkeypatch.setattr(client, "_put", lambda *a, **k: _FakeResponse({}))
    monkeypatch.setattr(client, "_get", lambda *a, **k: _FakeResponse(issue_relu))
    client.set_status_confirmed("proj", 9, "status::in_progress", ["status::todo"],
                                expected_text_fingerprint=issue_text_fingerprint(issue_relu))


class FakeGitLab:
    def __init__(self, confirm_behavior=None):
        self.statuses: list[tuple] = []
        self.notes: list[tuple] = []
        self._confirm_behavior = confirm_behavior

    def set_status(self, project, iid, add_label, remove_labels):
        self.statuses.append((iid, add_label, list(remove_labels)))

    def set_status_confirmed(self, project, iid, add_label, remove_labels, expected_text_fingerprint=None):
        if self._confirm_behavior is not None:
            self._confirm_behavior(self)
        self.set_status(project, iid, add_label, remove_labels)

    def post_note(self, project, iid, body):
        self.notes.append((iid, body))


class FakeTelegram:
    def __init__(self):
        self.messages: list[str] = []

    def send_message(self, chat_id, text):
        self.messages.append(text)
        return True


def _task(iid, repo="todo-backend"):
    return {"row_number": iid, "Repo": repo, "Groupe": "", "Description": f"T{iid}",
            "Prompt": f"P{iid}", "Author": "alice", "TextFingerprint": "a" * 64}


def test_pipeline_returns_task_to_todo_when_text_changed(config):
    """Correction d'un utilisateur autorisé PENDANT la préparation : le texte chargé
    n'est plus approuvé — IA non lancée, statut rendu à todo pour exécuter la version
    corrigée au prochain run (avant le lot 73 : l'ancien texte partait en silence)."""
    gl = FakeGitLab(confirm_behavior=lambda fake: (_ for _ in ()).throw(
        IssueTextChangedError("Texte de l'issue #1 modifié depuis le chargement approuvé")))

    def scan(path, *args, **kwargs):
        return agentshield.ShieldOutcome(scanned=True)

    def ai(path, *args, **kwargs):
        raise AssertionError("l'IA ne doit PAS être lancée sur un texte non approuvé")

    with patch.object(pipeline, "scan_repo", side_effect=scan), \
         patch.object(pipeline, "_run_task_guarded", side_effect=ai):
        repos, results = pipeline._run_tasks(config, gl, FakeTelegram(), [_task(1)],
                                             ["todo-backend"], "feat_test")
    assert repos == [] and not results[0]["success"]
    assert (1, "status::todo", ["status::in_progress"]) in gl.statuses
    assert any("Remettez la tâche en `status::todo`" in body for _, body in gl.notes)


def test_pipeline_with_stable_text_runs_normally(config):
    gl = FakeGitLab()

    def scan(path, *args, **kwargs):
        return agentshield.ShieldOutcome(scanned=True)

    with patch.object(pipeline, "scan_repo", side_effect=scan), \
         patch.object(pipeline, "_run_task_guarded", return_value=(0, "OK")):
        repos, results = pipeline._run_tasks(config, gl, FakeTelegram(), [_task(1)],
                                             ["todo-backend"], "feat_test")
    assert results[0]["success"] and repos == ["todo-backend"]
    assert any(status == "status::in_progress" for _, status, _ in gl.statuses)


# ---------------------------------------------------------------------------
# 4. Périmètre réseau par client (statique — vérification réelle : script Docker)
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent


def test_squid_conf_grants_the_agent_only_its_own_allowlist():
    conf = (ROOT / "docker" / "egress-proxy" / "squid.conf").read_text()
    rules = [line for line in conf.splitlines() if line.startswith("http_access")]
    assert "acl from_pipeline src 10.213.0.20" in conf
    assert "acl from_agent src 10.213.0.30" in conf
    assert 'acl allowed_agent dstdomain "/etc/squid/allowlist-agent.txt"' in conf
    assert rules.index("http_access allow from_pipeline allowed") < rules.index("http_access deny all")
    assert rules.index("http_access allow from_agent allowed_agent") < rules.index("http_access deny all")


def test_agent_allowlist_excludes_gitlab_and_telegram():
    lignes = [
        line.strip().lower() for line in
        (ROOT / "docker" / "egress-proxy" / "allowlist-agent.txt").read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert "registry.npmjs.org" in lignes and "api.anthropic.com" in lignes
    assert not any("gitlab" in d for d in lignes), "l'agent n'a AUCUNE raison de parler à GitLab"
    assert not any("telegram" in d for d in lignes), "l'agent n'a AUCUNE raison de parler à Telegram"
    # Le pipeline, lui, garde GitLab et Telegram dans SON allowlist.
    pipeline_lignes = [
        line.strip().lower() for line in
        (ROOT / "docker" / "egress-proxy" / "allowlist.txt").read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert ".gitlab.com" in pipeline_lignes and "api.telegram.org" in pipeline_lignes


def test_compose_pins_fixed_ips_for_squid_pipeline_and_agent():
    egress = (ROOT / "docker-compose.egress.yml").read_text()
    agent = (ROOT / "docker-compose.agent.yml").read_text()
    assert "subnet: 10.213.0.0/24" in egress
    assert "ipv4_address: 10.213.0.10" in egress    # egress-proxy
    assert "ipv4_address: 10.213.0.20" in egress    # pipeline
    assert "ipv4_address: 10.213.0.30" in agent     # agent
    assert "allowlist-agent.txt:/etc/squid/allowlist-agent.txt:ro" in egress


def test_verif_egress_agent_script_is_present_and_executable():
    script = ROOT / "scripts" / "verif_egress_agent.sh"
    assert script.is_file() and os.access(script, os.X_OK)
    content = script.read_text()
    assert "gitlab.com" in content and "api.telegram.org" in content
    assert "proxy_allows" in content


# ---------------------------------------------------------------------------
# 6. Settings Maven visibles du conteneur agent
# ---------------------------------------------------------------------------

def test_spring_tests_in_agent_mode_use_the_shared_repos_directory(tmp_path, monkeypatch):
    repo = tmp_path / "data" / "mon-repo-spring"
    repo.mkdir(parents=True)
    monkeypatch.setattr(tests_runner.agent_runner, "agent_url", lambda *a, **k: "http://agent:8765")
    sent: dict = {}

    def fake_run_remote(cmd, **kwargs):
        sent["cmd"] = list(cmd)
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(tests_runner.agent_runner, "run_remote", fake_run_remote)
    monkeypatch.setenv("HTTPS_PROXY", "http://egress-proxy:3128")

    result = tests_runner.run_tests(repo, "spring", 60)

    assert result.ok
    gs = sent["cmd"][sent["cmd"].index("-gs") + 1]
    # Le fichier vit dans le dossier des repos PARTAGÉ (/data des deux côtés) —
    # pas dans le /tmp du pipeline, invisible du conteneur agent.
    assert Path(gs) == tmp_path / "data" / "opencode-pipeline-maven-proxy.xml"
    assert "egress-proxy" in Path(gs).read_text() and "3128" in Path(gs).read_text()


def test_spring_tests_local_mode_keeps_the_tmp_default(tmp_path, monkeypatch):
    from opencode_pipeline.git_ops import CmdResult

    repo = tmp_path / "data" / "mon-repo-spring"
    repo.mkdir(parents=True)
    monkeypatch.setattr(tests_runner, "run",
                        lambda cmd, cwd, timeout, env=None: CmdResult(0, "ok", ""))
    monkeypatch.setattr(egress_mod.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setenv("HTTPS_PROXY", "http://egress-proxy:3128")

    tests_runner.run_tests(repo, "spring", 60)

    written = tmp_path / "opencode-pipeline-maven-proxy.xml"
    assert written.is_file() and "egress-proxy" in written.read_text()
