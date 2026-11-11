"""Tests de opencode_pipeline.opencode_runner."""
from __future__ import annotations

import json
import subprocess

import pytest

from opencode_pipeline import opencode_runner
from opencode_pipeline.agent_permissions import AGENT_RULES_FILE, OPENCODE_INLINE_CONFIG
from opencode_pipeline.opencode_runner import (
    generate_branch_name,
    run_task,
    sanitize_prompt,
    slugify,
)

# ---------------------------------------------------------------------------
# slugify
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text, expected",
    [
        ("Écran liste + ajout de tâches", "ecran_liste_ajout_de_taches"),
        ("Hello World!!!", "hello_world"),
        ("  espaces   multiples  ", "espaces_multiples"),
        ("", ""),
        ("café à la crème", "cafe_a_la_creme"),
    ],
)
def test_slugify(text, expected):
    assert slugify(text) == expected


def test_slugify_truncates_to_max_len():
    long_text = "mot_" * 30
    assert len(slugify(long_text, max_len=20)) <= 20


# ---------------------------------------------------------------------------
# sanitize_prompt
# ---------------------------------------------------------------------------

def test_sanitize_prompt_removes_html_comments():
    text = "Avant <!-- commentaire à ignorer --> Après"
    result = sanitize_prompt(text)
    assert "<!--" not in result
    assert "-->" not in result
    assert "Avant" in result and "Après" in result


def test_sanitize_prompt_removes_multiline_html_comments():
    text = "Début\n<!--\nplusieurs\nlignes\n-->\nFin"
    result = sanitize_prompt(text)
    assert "<!--" not in result


def test_sanitize_prompt_replaces_smart_quotes():
    text = "Crée l\u2019écran \u201cliste\u201d"
    result = sanitize_prompt(text)
    assert "\u2019" not in result
    assert "\u201c" not in result
    assert "'" in result and '"' in result


def test_sanitize_prompt_replaces_dashes_and_ellipsis():
    text = "avant \u2014 après\u2026"
    result = sanitize_prompt(text)
    assert "\u2014" not in result
    assert "\u2026" not in result
    assert "-" in result and "..." in result


def test_sanitize_prompt_replaces_nbsp():
    text = "mot\u00a0suivant"
    result = sanitize_prompt(text)
    assert "\u00a0" not in result


def test_sanitize_prompt_removes_control_chars():
    text = "avant" + chr(7) + "après"
    result = sanitize_prompt(text)
    assert chr(7) not in result


def test_sanitize_prompt_preserves_emoji_and_accents():
    text = "Café 🚀 été"
    result = sanitize_prompt(text)
    assert "🚀" in result
    assert "é" in result


def test_sanitize_prompt_empty_string():
    assert sanitize_prompt("") == ""
    assert sanitize_prompt(None) is None




def test_config_overlay_preserves_pipeline_permissions_and_rules(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_PERMISSIONS_ENABLED", "true")
    monkeypatch.setenv("PIPELINE_AGENT_RULES", "true")
    captured = {}

    def fake_run(cmd, cwd, stdout, stderr, timeout, stdin, env=None, **kwargs):
        captured["env"] = dict(env or {})
        return type("P", (), {"returncode": 0})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    planner_overlay = {
        "agent": {
            "planner": {
                "tools": {"read": True, "list": True, "glob": True, "grep": True,
                          "bash": False, "write": False, "edit": False},
                "permission": {"*": "deny", "read": {"*": "allow", "*.env": "deny",
                               "*.env.*": "deny", "*.env.example": "allow"}, "list": "allow",
                               "glob": "allow", "grep": "allow", "external_directory": "deny"},
            }
        }
    }

    run_task(tmp_path, "plan", "fake-model", 60, tmp_path / "overlay.log",
             command="plan", config_overlay=planner_overlay)

    inline = json.loads(captured["env"][OPENCODE_INLINE_CONFIG])
    planner = inline["agent"]["planner"]
    assert planner["tools"]["bash"] is False
    assert planner["permission"]["*"] == "deny"
    assert planner["permission"]["read"] == {
        "*": "allow", "*.env": "deny", "*.env.*": "deny", "*.env.example": "allow"
    }
    # La surcharge spécifique au planner ne doit pas supprimer les refus globaux.
    bash = inline["permission"]["bash"]
    assert bash["*"] == "allow"
    assert any(pattern.endswith("git push*") and action == "deny" for pattern, action in bash.items())
    assert any(pattern.endswith("git commit*") and action == "deny" for pattern, action in bash.items())
    # Les instructions hors dépôt ajoutées par le pipeline doivent survivre à l'overlay.
    assert str(AGENT_RULES_FILE) in inline["instructions"]


def test_config_overlay_does_not_change_other_agent_permissions(monkeypatch, tmp_path):
    captured = {}

    def fake_run(cmd, cwd, stdout, stderr, timeout, stdin, env=None, **kwargs):
        captured["env"] = dict(env or {})
        return type("P", (), {"returncode": 0})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    overlay = {"agent": {"planner": {"permission": {"*": "deny", "read": "allow"}}}}
    run_task(tmp_path, "plan", "fake-model", 60, tmp_path / "overlay2.log", config_overlay=overlay)
    inline = json.loads(captured["env"][OPENCODE_INLINE_CONFIG])
    assert inline["agent"]["planner"]["permission"] == overlay["agent"]["planner"]["permission"]
    # Aucune permission de l'agent de développement n'est remplacée.
    assert "dev" not in inline.get("agent", {})


def test_design_readonly_overlay_keeps_pipeline_instructions_and_blocks_build(monkeypatch, tmp_path):
    from opencode_pipeline import ecc

    monkeypatch.setenv("AGENT_PERMISSIONS_ENABLED", "true")
    monkeypatch.setenv("PIPELINE_AGENT_RULES", "true")
    captured = {}

    def fake_run(cmd, cwd, stdout, stderr, timeout, stdin, env=None, **kwargs):
        captured["env"] = dict(env or {})
        return type("P", (), {"returncode": 0})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    kwargs = ecc.design_task_kwargs(type("C", (), {
        "ecc_enabled": False, "ecc_hook_profile": "standard"
    })())
    run_task(tmp_path, "review", "fake-model", 60, tmp_path / "design-overlay.log", **kwargs)
    inline = json.loads(captured["env"][OPENCODE_INLINE_CONFIG])
    assert inline["permission"]["bash"] == "deny"
    assert inline["permission"]["edit"] == "deny"
    assert inline["permission"]["task"] == "deny"
    assert inline["agent"]["planner"]["tools"]["bash"] is False
    assert inline["agent"]["build"]["tools"]["bash"] is False
    assert inline["command"]["plan"]["agent"] == "planner"
    assert inline["command"]["plan"]["subtask"] is False
    assert "ne demande jamais de confirmation" in inline["command"]["plan"]["template"]
    assert str(AGENT_RULES_FILE) in inline["instructions"]
    # Marqueur utilisé par le service agent, mais pas nécessaire dans OPENCODE_CONFIG_CONTENT.
    assert captured["env"].get("PIPELINE_DESIGN_READONLY") == "true"


def test_config_overlay_rejects_invalid_inline_json(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_PERMISSIONS_ENABLED", "false")
    monkeypatch.setenv("PIPELINE_AGENT_RULES", "false")
    monkeypatch.setenv(OPENCODE_INLINE_CONFIG, "not-json")
    with pytest.raises(ValueError, match="doit contenir un objet JSON"):
        run_task(tmp_path, "plan", "fake-model", 60, tmp_path / "invalid-overlay.log",
                 config_overlay={"agent": {"planner": {"permission": {"*": "deny"}}}})


# ---------------------------------------------------------------------------
# generate_branch_name (subprocess mocké)
# ---------------------------------------------------------------------------

def test_generate_branch_name_success(monkeypatch, tmp_path):
    class FakeProc:
        returncode = 0
        stdout = "slug_genere_par_ia\n"
        stderr = ""

    monkeypatch.setattr(opencode_runner, "run_in_process_group", lambda *a, **k: FakeProc())
    branch = generate_branch_name(tmp_path, "résumé de la tâche", "fake-model")
    assert branch.startswith("feat_slug_genere_par_ia_")


def test_generate_branch_name_falls_back_on_empty_output(monkeypatch, tmp_path):
    class FakeProc:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(opencode_runner, "run_in_process_group", lambda *a, **k: FakeProc())
    branch = generate_branch_name(tmp_path, "Écran de connexion", "fake-model")
    assert "ecran_de_connexion" in branch


def test_generate_branch_name_falls_back_on_nonzero_exit(monkeypatch, tmp_path):
    class FakeProc:
        returncode = 1
        stdout = ""
        stderr = "erreur serveur"

    monkeypatch.setattr(opencode_runner, "run_in_process_group", lambda *a, **k: FakeProc())
    branch = generate_branch_name(tmp_path, "mise a jour", "fake-model")
    assert branch.startswith("feat_")


def test_generate_branch_name_falls_back_on_timeout(monkeypatch, tmp_path):
    def raise_timeout(*a, **k):
        raise subprocess.TimeoutExpired(cmd="opencode", timeout=120)

    monkeypatch.setattr(opencode_runner, "run_in_process_group", raise_timeout)
    branch = generate_branch_name(tmp_path, "resume texte", "fake-model")
    assert branch.startswith("feat_")


def test_generate_branch_name_falls_back_when_opencode_not_found(monkeypatch, tmp_path):
    monkeypatch.setattr(opencode_runner, "run_in_process_group", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
    branch = generate_branch_name(tmp_path, "resume texte", "fake-model")
    assert branch.startswith("feat_")


def test_generate_branch_name_sanitizes_resume(monkeypatch, tmp_path):
    """Le résumé passé en repli doit lui aussi être nettoyé (guillemets, etc.)."""
    monkeypatch.setattr(opencode_runner, "run_in_process_group", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
    branch = generate_branch_name(tmp_path, "l\u2019écran \u201ctest\u201d", "fake-model")
    # slugify retire de toute façon la ponctuation, donc surtout : pas de crash
    assert branch.startswith("feat_")


# ---------------------------------------------------------------------------
# run_task (subprocess mocké)
# ---------------------------------------------------------------------------

def test_run_task_success(monkeypatch, tmp_path):
    def fake_run(cmd, cwd, stdout, stderr, timeout, stdin, env=None, **kwargs):
        stdout.write("sortie de la tâche")
        return type("P", (), {"returncode": 0})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    log_file = tmp_path / "9.log"
    exit_code, output = run_task(tmp_path, "fais un truc", "fake-model", 60, log_file)
    assert exit_code == 0
    assert "sortie de la tâche" in output
    assert log_file.exists()


def test_run_task_failure(monkeypatch, tmp_path):
    def fake_run(cmd, cwd, stdout, stderr, timeout, stdin, env=None, **kwargs):
        stdout.write("erreur ici")
        return type("P", (), {"returncode": 1})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    log_file = tmp_path / "9.log"
    exit_code, output = run_task(tmp_path, "fais un truc", "fake-model", 60, log_file)
    assert exit_code == 1
    assert "erreur ici" in output


def test_run_task_timeout(monkeypatch, tmp_path):
    def raise_timeout(cmd, cwd, stdout, stderr, timeout, stdin, env=None, **kwargs):
        raise subprocess.TimeoutExpired(cmd="opencode", timeout=timeout)

    monkeypatch.setattr(opencode_runner, "run_in_process_group", raise_timeout)
    log_file = tmp_path / "9.log"
    exit_code, output = run_task(tmp_path, "fais un truc", "fake-model", 1, log_file)
    assert exit_code == 124
    assert "TIMEOUT" in output


def test_run_task_sanitizes_prompt_before_sending(monkeypatch, tmp_path):
    captured_prompt = {}

    def fake_run(cmd, cwd, stdout, stderr, timeout, stdin, env=None, **kwargs):
        captured_prompt["prompt"] = cmd[-1]  # [..., "--", <prompt>] (lot 82)
        return type("P", (), {"returncode": 0})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    log_file = tmp_path / "9.log"
    run_task(tmp_path, "<!-- comment -->prompt réel", "fake-model", 60, log_file)
    assert "<!--" not in captured_prompt["prompt"]


# ---------------------------------------------------------------------------
# Retry léger (erreurs transitoires) — max_tries > 1
# ---------------------------------------------------------------------------

def test_run_task_retries_and_succeeds(monkeypatch, tmp_path):
    calls = {"n": 0}

    def fake_run(cmd, cwd, stdout, stderr, timeout, stdin, env=None, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            stdout.write("UnknownError: erreur transitoire")
            return type("P", (), {"returncode": 1})()
        stdout.write("succès")
        return type("P", (), {"returncode": 0})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    monkeypatch.setattr("time.sleep", lambda s: None)
    log_file = tmp_path / "9.log"
    exit_code, output = run_task(tmp_path, "x", "model", 60, log_file, max_tries=2, retry_wait=0.01)

    assert exit_code == 0
    assert calls["n"] == 2
    assert "RETRY" in output
    assert "succès" in output


def test_run_task_default_max_tries_is_one(monkeypatch, tmp_path):
    """Comportement par défaut inchangé : un seul essai si max_tries n'est pas précisé."""
    calls = {"n": 0}

    def fake_run(cmd, cwd, stdout, stderr, timeout, stdin, env=None, **kwargs):
        calls["n"] += 1
        stdout.write("échec")
        return type("P", (), {"returncode": 1})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    log_file = tmp_path / "9.log"
    run_task(tmp_path, "x", "model", 60, log_file)
    assert calls["n"] == 1


def test_run_task_gives_up_after_max_tries(monkeypatch, tmp_path):
    calls = {"n": 0}

    def fake_run(cmd, cwd, stdout, stderr, timeout, stdin, env=None, **kwargs):
        calls["n"] += 1
        stdout.write("toujours en échec")
        return type("P", (), {"returncode": 1})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    monkeypatch.setattr("time.sleep", lambda s: None)
    log_file = tmp_path / "9.log"
    exit_code, output = run_task(tmp_path, "x", "model", 60, log_file, max_tries=3, retry_wait=0.01)

    assert exit_code == 1
    assert calls["n"] == 3


def test_run_task_does_not_retry_when_opencode_missing(monkeypatch, tmp_path):
    """FileNotFoundError n'est pas une erreur transitoire : inutile de réessayer."""
    calls = {"n": 0}

    def fake_run(*a, **k):
        calls["n"] += 1
        raise FileNotFoundError("opencode introuvable")

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)

    def fail_if_sleep(*a, **k):
        raise AssertionError("ne devrait jamais dormir ici")

    monkeypatch.setattr("time.sleep", fail_if_sleep)
    log_file = tmp_path / "9.log"
    exit_code, output = run_task(tmp_path, "x", "model", 60, log_file, max_tries=3, retry_wait=0.01)

    assert exit_code == 127
    assert calls["n"] == 1  # une seule tentative, pas de retry inutile


def test_generate_branch_name_retries_and_succeeds(monkeypatch, tmp_path):
    calls = {"n": 0}

    def fake_run(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            return type("P", (), {"returncode": 1, "stdout": "", "stderr": "erreur serveur"})()
        return type("P", (), {"returncode": 0, "stdout": "slug_retry\n", "stderr": ""})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    monkeypatch.setattr("time.sleep", lambda s: None)
    branch = generate_branch_name(tmp_path, "resume", "model", max_tries=2, retry_wait=0.01)

    assert calls["n"] == 2
    assert "slug_retry" in branch


def test_run_task_os_error_returns_126_without_retry(monkeypatch, tmp_path):
    """Régression : une OSError autre que FileNotFoundError (ex. E2BIG, prompt trop
    long pour la ligne de commande) n'était pas rattrapée et faisait remonter
    l'exception jusqu'au pipeline, tâche laissée en in_progress."""
    calls = {"n": 0}

    def fake_run(*a, **k):
        calls["n"] += 1
        raise OSError(7, "Argument list too long")

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    monkeypatch.setattr("time.sleep", lambda s: (_ for _ in ()).throw(AssertionError("ne doit pas dormir")))
    exit_code, output = run_task(tmp_path, "prompt", "fake-model", 60, tmp_path / "9.log", max_tries=3)

    assert exit_code == 126
    assert calls["n"] == 1  # inutile de rejouer un lancement impossible
    assert "Argument list too long" in output


def test_generate_branch_name_falls_back_on_os_error_without_retry(monkeypatch, tmp_path):
    calls = {"n": 0}

    def fake_run(*a, **k):
        calls["n"] += 1
        raise OSError(7, "Argument list too long")

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    branch = generate_branch_name(tmp_path, "resume texte", "fake-model", max_tries=3)

    assert branch.startswith("feat_resume_texte_")
    assert calls["n"] == 1


# --- l'IA ne reçoit pas les secrets du pipeline ------------------------------------

def test_run_task_does_not_pass_pipeline_secrets_to_opencode(monkeypatch, tmp_path):
    # Lot 73 : contrat liste blanche — une clé de fournisseur (préfixe connu) passe,
    # une variable inconnue est coupée, les secrets jamais.
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-secret")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "gardée")
    captured = {}

    def fake_run(cmd, cwd, stdout, stderr, timeout, stdin, env=None, **kwargs):
        captured["env"] = env
        stdout.write("ok")
        return type("P", (), {"returncode": 0})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    run_task(tmp_path, "prompt", "fake-model", 60, tmp_path / "9.log")

    env = captured["env"]
    assert env is not None  # None = héritage de tout l'environnement, secrets compris
    assert "GITLAB_TOKEN" not in env and "TELEGRAM_BOT_TOKEN" not in env
    assert env["ANTHROPIC_API_KEY"] == "gardée"


def test_generate_branch_name_does_not_pass_pipeline_secrets_to_opencode(monkeypatch, tmp_path):
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-secret")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret")
    captured = {}

    def fake_run(*a, **k):
        captured["env"] = k.get("env")
        return type("P", (), {"returncode": 0, "stdout": "mon_slug\n", "stderr": ""})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    generate_branch_name(tmp_path, "resume", "fake-model")

    env = captured["env"]
    assert env is not None
    assert "GITLAB_TOKEN" not in env and "TELEGRAM_BOT_TOKEN" not in env


def test_run_task_passes_extra_env_to_opencode(monkeypatch, tmp_path):
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-secret")
    captured = {}

    def fake_run(cmd, cwd, stdout, stderr, timeout, stdin, env=None, **kwargs):
        captured["env"] = env
        stdout.write("ok")
        return type("P", (), {"returncode": 0})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    run_task(tmp_path, "prompt", "fake-model", 60, tmp_path / "9.log", extra_env={"ECC_HOOK_PROFILE": "strict"})
    assert captured["env"]["ECC_HOOK_PROFILE"] == "strict"
    assert "GITLAB_TOKEN" not in captured["env"]


def test_extra_env_can_never_reintroduce_a_pipeline_secret(monkeypatch, tmp_path):
    captured = {}

    def fake_run(cmd, cwd, stdout, stderr, timeout, stdin, env=None, **kwargs):
        captured["env"] = env
        stdout.write("ok")
        return type("P", (), {"returncode": 0})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    run_task(
        tmp_path, "prompt", "fake-model", 60, tmp_path / "9.log",
        extra_env={"GITLAB_TOKEN": "glpat-injecté", "TELEGRAM_BOT_TOKEN": "123:injecté"},
    )
    assert "GITLAB_TOKEN" not in captured["env"] and "TELEGRAM_BOT_TOKEN" not in captured["env"]



# --- invocation réelle d'une commande opencode (ECC) ------------------------------------

def test_run_task_invokes_an_opencode_command_when_asked(monkeypatch, tmp_path):
    captured = {}

    def fake_run(cmd, cwd, stdout, stderr, timeout, stdin, env=None, **kwargs):
        captured["cmd"] = cmd
        return type("P", (), {"returncode": 0})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    run_task(tmp_path, "relis le diff", "fake-model", 60, tmp_path / "9.log", command="security")

    cmd = captured["cmd"]
    assert cmd[:3] == ["opencode", "run", "--model"]  # lot 82 : options d'abord…
    assert cmd[-2:] == ["--", "relis le diff"]        # …prompt EN DERNIER après « -- »
    assert cmd[cmd.index("--command") + 1] == "security"


def test_run_task_without_command_keeps_the_plain_invocation(monkeypatch, tmp_path):
    """Lot 36 : l'invocation « simple » inclut désormais l'effort de raisonnement
    (--variant high par défaut) ; OPENCODE_REASONING_EFFORT vide la retire."""
    captured = {}

    def fake_run(cmd, cwd, stdout, stderr, timeout, stdin, env=None, **kwargs):
        captured["cmd"] = cmd
        return type("P", (), {"returncode": 0})()

    monkeypatch.setattr(opencode_runner, "run_in_process_group", fake_run)
    run_task(tmp_path, "prompt", "fake-model", 60, tmp_path / "9.log")
    assert captured["cmd"] == ["opencode", "run", "--model", "fake-model", "--print-logs", "--log-level", "DEBUG", "--variant", "high", "--", "prompt"]

    monkeypatch.setenv("OPENCODE_REASONING_EFFORT", "")
    run_task(tmp_path, "prompt", "fake-model", 60, tmp_path / "9.log")
    assert captured["cmd"] == ["opencode", "run", "--model", "fake-model", "--print-logs", "--log-level", "DEBUG", "--", "prompt"]
