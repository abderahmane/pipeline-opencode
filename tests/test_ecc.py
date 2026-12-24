"""Tests de opencode_pipeline.ecc (intégration ECC) : directives, profil de hooks, et
surtout le garde-fou qui empêche un appel IA « en lecture seule » de laisser du code
non testé derrière lui (fichiers, commit parasite, changement de branche)."""
from __future__ import annotations

import subprocess
from pathlib import Path

from opencode_pipeline import ecc
from opencode_pipeline.ecc import (
    COMMIT_PROMPT,
    REVIEW_PROMPT,
    SECURITY_PROMPT,
    VALID_HOOK_PROFILES,
    EccOutcome,
    _parse_verdict,
    augment_prompt_with_ecc,
    design_task_kwargs,
    opencode_env,
    parse_commit_message,
    run_ecc_checks,
    run_task_kwargs,
)

# --- helpers ----------------------------------------------------------------------------------

def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


def _repo(tmp_path) -> Path:
    """Repo avec un commit, plus du travail de l'IA de dev déjà testé mais pas encore commité."""
    repo = tmp_path / "todo-backend"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "base.txt").write_text("base")
    (repo / "other.txt").write_text("other")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    (repo / "base.txt").write_text("modifié par l'IA de dev")
    (repo / "feature.txt").write_text("nouveau fichier de l'IA de dev")
    return repo


def _state(repo: Path) -> dict[str, str]:
    return {
        p.relative_to(repo).as_posix(): p.read_text()
        for p in sorted(repo.rglob("*"))
        if p.is_file() and ".git" not in p.relative_to(repo).parts
    }


def _enable(config, **flags):
    config.ecc_enabled = True
    for name, value in flags.items():
        setattr(config, f"ecc_{name}", value)
    return config


def _fake_ai(monkeypatch, behaviour, calls=None):
    """Remplace l'IA : `behaviour(repo_dir)` agit sur le dépôt et retourne (exit_code, sortie)."""
    def fake(repo_dir, prompt, model, timeout, log_file, **kwargs):
        if calls is not None:
            calls.append({"prompt": prompt, "model": model, "timeout": timeout, "log": log_file, "kwargs": kwargs})
        return behaviour(repo_dir)
    monkeypatch.setattr(ecc, "run_task", fake)


def _ok(output="rien à signaler"):
    return lambda repo_dir: (0, output)


# --- profil de hooks / directives -------------------------------------------------------------

def test_opencode_env_is_empty_when_ecc_is_disabled(config):
    config.ecc_enabled = False
    assert opencode_env(config) == {}
    assert run_task_kwargs(config) == {}


def test_opencode_env_passes_the_hook_profile_normalized(config):
    _enable(config, hook_profile=" Standard ")
    assert opencode_env(config) == {"ECC_HOOK_PROFILE": "standard"}
    assert run_task_kwargs(config) == {"extra_env": {"ECC_HOOK_PROFILE": "standard"}}


def test_design_task_kwargs_are_readonly_and_preserve_ecc_profile(config):
    _enable(config, hook_profile="standard")
    kwargs = design_task_kwargs(config)
    assert kwargs["extra_env"] == {
        "ECC_HOOK_PROFILE": "standard",
        "PIPELINE_DESIGN_READONLY": "true",
    }
    overlay = kwargs["config_overlay"]
    assert overlay["permission"]["bash"] == "deny"
    assert overlay["permission"]["edit"] == "deny"
    assert overlay["permission"]["task"] == "deny"
    assert set(overlay["agent"]) == {"planner", "build"}
    plan_command = overlay["command"]["plan"]
    assert plan_command["agent"] == "planner"
    assert plan_command["subtask"] is False
    assert "$ARGUMENTS" in plan_command["template"]
    assert "ne demande jamais de confirmation" in plan_command["template"]
    assert "PLAN_DEBUT" in plan_command["template"] and "PLAN_FIN" in plan_command["template"]


def test_design_task_kwargs_mark_readonly_even_when_ecc_is_disabled(config):
    config.ecc_enabled = False
    kwargs = design_task_kwargs(config)
    assert kwargs["extra_env"] == {"PIPELINE_DESIGN_READONLY": "true"}
    assert "config_overlay" in kwargs


def test_opencode_env_ignores_an_invalid_profile_with_a_warning(config, caplog):
    _enable(config, hook_profile="paranoid")
    assert opencode_env(config) == {}
    assert "invalide" in caplog.text


def test_valid_hook_profiles_are_the_ones_ecc_documents():
    assert VALID_HOOK_PROFILES == ("minimal", "standard", "strict")


def test_augment_prompt_is_a_no_op_when_ecc_is_disabled(config):
    config.ecc_enabled = False
    assert augment_prompt_with_ecc("Fais le truc", config) == "Fais le truc"


def test_augment_prompt_prefixes_both_directives_and_keeps_the_task_verbatim(config):
    _enable(config, use_plan_skill=True, use_tdd_workflow=True)
    result = augment_prompt_with_ecc("Fais le truc", config)
    assert result.startswith("Avant de coder")
    assert "tdd-workflow" in result
    assert result.endswith("\n\nFais le truc")


def test_ecc_tdd_command_is_the_command_used_for_implementation(config):
    from opencode_pipeline.ecc import ECC_TDD_COMMAND
    _enable(config, use_tdd_workflow=True, invoke_commands=True)
    assert ECC_TDD_COMMAND == "tdd"


def test_augment_prompt_respects_each_directive_flag(config):
    _enable(config, use_plan_skill=True, use_tdd_workflow=False)
    only_plan = augment_prompt_with_ecc("X", config)
    assert "plan" in only_plan and "TDD" not in only_plan
    _enable(config, use_plan_skill=False, use_tdd_workflow=True)
    only_tdd = augment_prompt_with_ecc("X", config)
    assert "TDD" in only_tdd and "Avant de coder" not in only_tdd
    _enable(config, use_plan_skill=False, use_tdd_workflow=False)
    assert augment_prompt_with_ecc("X", config) == "X"


# --- rien d'activé -----------------------------------------------------------------------------

def test_run_ecc_checks_does_nothing_when_ecc_is_disabled(config, tmp_path, monkeypatch):
    calls = []
    _fake_ai(monkeypatch, _ok(), calls)
    config.ecc_enabled = False
    config.ecc_code_review_enabled = True
    assert run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "fallback") is None
    assert calls == []


def test_run_ecc_checks_does_nothing_when_no_check_is_enabled(config, tmp_path, monkeypatch):
    calls = []
    _fake_ai(monkeypatch, _ok(), calls)
    _enable(config)
    assert run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "fallback") is None
    assert calls == []


# --- prompts : lecture seule --------------------------------------------------------------------

def test_every_ai_prompt_forbids_modifying_the_repository():
    for prompt in (REVIEW_PROMPT, SECURITY_PROMPT, COMMIT_PROMPT):
        assert "N'ÉDITE" in prompt and "git commit" in prompt
    assert "VERDICT: PASS" in SECURITY_PROMPT and "VERDICT: FAIL" in SECURITY_PROMPT
    assert "Conventional Commits" in COMMIT_PROMPT


def test_review_prompts_target_the_staged_diff(config, tmp_path, monkeypatch):
    """Régression : _take_snapshot() fait `git add -A` avant l'appel IA, donc pendant l'appel
    `git diff` est VIDE et seul `git diff --cached` montre le travail à relire. Les prompts
    doivent demander le diff indexé, sinon la revue peut conclure « rien à relire » → PASS."""
    seen = {}

    def behaviour(repo):
        seen["worktree"] = _git(repo, "diff")
        seen["staged"] = _git(repo, "diff", "--cached", "--stat")
        return 0, "RAS\nVERDICT: PASS"

    _fake_ai(monkeypatch, behaviour)
    _enable(config, security_review_enabled=True)
    run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "x")

    assert seen["worktree"] == ""
    assert "base.txt" in seen["staged"] and "feature.txt" in seen["staged"]
    for prompt in (REVIEW_PROMPT, SECURITY_PROMPT, COMMIT_PROMPT):
        assert "git diff --cached" in prompt


# --- relecture : appel, environnement, résultat --------------------------------------------------

def test_review_passes_prompt_timeout_hook_profile_and_logs_in_log_dir(config, tmp_path, monkeypatch):
    calls = []
    _fake_ai(monkeypatch, _ok("Un oubli : le test du cas limite."), calls)
    _enable(config, code_review_enabled=True, hook_profile="strict", secondary_timeout_sec=77)
    repo = _repo(tmp_path)

    outcome = run_ecc_checks(repo, config, tmp_path / "logs", "fallback")

    [call] = calls
    assert call["prompt"] == REVIEW_PROMPT
    assert call["timeout"] == 77
    assert call["kwargs"] == {"extra_env": {"ECC_HOOK_PROFILE": "strict"}, "command": "code-review"}
    assert call["log"].parent == tmp_path / "logs"
    assert call["log"].name.startswith("run-") and "-ecc_review_todo-backend-" in call["log"].name
    assert call["log"].is_file()
    assert outcome.tree_clean and outcome.blocked is None and outcome.commit_message is None
    [note] = outcome.notes
    assert "Relecture ECC" in note and "Un oubli" in note


def test_a_clean_review_leaves_the_repo_untouched(config, tmp_path, monkeypatch):
    _fake_ai(monkeypatch, _ok())
    _enable(config, code_review_enabled=True)
    repo = _repo(tmp_path)
    before, head = _state(repo), _git(repo, "rev-parse", "HEAD")

    outcome = run_ecc_checks(repo, config, tmp_path / "logs", "fallback")

    assert _state(repo) == before and _git(repo, "rev-parse", "HEAD") == head
    assert "annulées" not in outcome.notes[0]


# --- le garde-fou ----------------------------------------------------------------------------------

def _guard_scenario(config, tmp_path, monkeypatch, behaviour, **flags):
    _fake_ai(monkeypatch, behaviour)
    _enable(config, code_review_enabled=True, **flags)
    repo = _repo(tmp_path)
    snapshot = (_state(repo), _git(repo, "rev-parse", "HEAD"), _git(repo, "branch", "--show-current"))
    outcome = run_ecc_checks(repo, config, tmp_path / "logs", "fallback")
    after = (_state(repo), _git(repo, "rev-parse", "HEAD"), _git(repo, "branch", "--show-current"))
    return outcome, snapshot, after


def test_guard_reverts_an_edit_to_a_tracked_file(config, tmp_path, monkeypatch):
    def edit(repo):
        (repo / "base.txt").write_text("l'IA de relecture a réécrit ce fichier")
        return 0, "relu"
    outcome, before, after = _guard_scenario(config, tmp_path, monkeypatch, edit)
    assert after == before                      # le travail de l'IA de dev est INTACT
    assert outcome.tree_clean is True
    assert "annulées" in outcome.notes[0]


def test_guard_removes_a_file_created_by_the_review(config, tmp_path, monkeypatch):
    def create(repo):
        (repo / "parasite.txt").write_text("créé pendant la relecture")
        return 0, "relu"
    outcome, before, after = _guard_scenario(config, tmp_path, monkeypatch, create)
    assert after == before and "parasite.txt" not in after[0]
    assert outcome.tree_clean is True


def test_guard_restores_a_file_deleted_by_the_review(config, tmp_path, monkeypatch):
    def delete(repo):
        (repo / "other.txt").unlink()
        return 0, "relu"
    outcome, before, after = _guard_scenario(config, tmp_path, monkeypatch, delete)
    assert after == before and "other.txt" in after[0]


def test_guard_undoes_a_parasitic_commit(config, tmp_path, monkeypatch):
    """Cas réaliste : `/prp-commit` d'ECC réalise le commit lui-même. Le contenu des fichiers
    n'a pas changé, mais HEAD a avancé : sans ce contrôle, le commit du pipeline échouerait
    (« rien à commiter ») ou pousserait un commit non voulu."""
    def commit(repo):
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "commit parasite de l'IA")
        return 0, "feat: x"
    outcome, before, after = _guard_scenario(config, tmp_path, monkeypatch, commit)
    assert after == before                      # même HEAD, mêmes fichiers
    assert outcome.tree_clean is True and "annulées" in outcome.notes[0]


def test_guard_brings_back_the_branch_after_a_checkout(config, tmp_path, monkeypatch):
    def switch(repo):
        _git(repo, "checkout", "-q", "-b", "autre-branche")
        return 0, "relu"
    outcome, before, after = _guard_scenario(config, tmp_path, monkeypatch, switch)
    assert after == before and after[2] == "main"
    assert outcome.tree_clean is True


def test_guard_still_reverts_when_the_call_modified_the_repo_then_failed(config, tmp_path, monkeypatch):
    def edit_then_fail(repo):
        (repo / "base.txt").write_text("modifié puis crash")
        return 1, "UnknownError"
    outcome, before, after = _guard_scenario(config, tmp_path, monkeypatch, edit_then_fail)
    assert after == before
    assert "n'a pas abouti" in outcome.notes[0] and "annulées" in outcome.notes[0]
    assert outcome.tree_clean is True


def test_guard_reports_an_unclean_tree_when_the_restore_fails_and_stops_there(config, tmp_path, monkeypatch):
    """Si l'annulation échoue, le dépôt contient du code non testé : tree_clean=False
    (le pipeline refusera de commiter) et les appels IA suivants ne sont pas lancés."""
    calls = []
    def edit(repo):
        (repo / "base.txt").write_text("modification non annulée")
        return 0, "relu"
    _fake_ai(monkeypatch, edit, calls)
    monkeypatch.setattr(ecc, "_restore", lambda repo_dir, snap: None)
    _enable(config, security_review_enabled=True, code_review_enabled=True, commit_message_enabled=True)

    outcome = run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "fallback")

    assert outcome.tree_clean is False
    assert len(calls) == 1   # revue de sécurité seulement : relecture et message de commit non lancés


def test_the_ai_is_never_launched_when_the_repo_state_cannot_be_frozen(config, tmp_path, monkeypatch):
    calls = []
    _fake_ai(monkeypatch, _ok(), calls)
    _enable(config, code_review_enabled=True)
    plain_dir = tmp_path / "pas-un-repo"
    plain_dir.mkdir()

    outcome = run_ecc_checks(plain_dir, config, tmp_path / "logs", "fallback")

    assert calls == []   # sans photo de l'état, impossible d'annuler une modification
    assert outcome.notes == [] and outcome.tree_clean is True


# --- revue de sécurité -----------------------------------------------------------------------------

def test_parse_verdict_takes_the_last_explicit_verdict_on_its_own_line():
    assert _parse_verdict("VERDICT: PASS") == "PASS"
    assert _parse_verdict("analyse\nverdict : fail\n") == "FAIL"
    assert _parse_verdict("Si ça échoue : VERDICT: FAIL (exemple)\nRAS\nVERDICT: PASS") == "PASS"
    assert _parse_verdict("VERDICT: FAIL\n...\nVERDICT: PASS\nVERDICT: FAIL") == "FAIL"
    assert _parse_verdict("pas de VERDICT: FAIL au milieu d'une phrase") is None
    assert _parse_verdict("aucun verdict") is None


def _security(config, tmp_path, monkeypatch, output, *, blocking, exit_code=0, with_review=False):
    calls = []
    _fake_ai(monkeypatch, lambda repo: (exit_code, output), calls)
    _enable(config, security_review_enabled=True, security_review_blocking=blocking, code_review_enabled=with_review)
    return run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "fallback"), calls


def test_security_review_with_fail_verdict_blocks_when_blocking_is_on_and_skips_the_rest(config, tmp_path, monkeypatch):
    outcome, calls = _security(config, tmp_path, monkeypatch, "Injection SQL ligne 12.\nVERDICT: FAIL", blocking=True, with_review=True)
    assert outcome.blocked and "VERDICT: FAIL" in outcome.blocked
    assert "Injection SQL" in outcome.notes[0]       # les conclusions restent visibles
    assert len(calls) == 1                            # inutile de relire un code qui ne sera pas poussé


def test_security_review_fail_verdict_is_informative_when_blocking_is_off(config, tmp_path, monkeypatch):
    outcome, calls = _security(config, tmp_path, monkeypatch, "Problème.\nVERDICT: FAIL", blocking=False, with_review=True)
    assert outcome.blocked is None
    assert len(calls) == 2 and calls[0]["prompt"] == SECURITY_PROMPT and calls[1]["prompt"] == REVIEW_PROMPT


def test_security_review_pass_verdict_never_blocks(config, tmp_path, monkeypatch):
    outcome, _ = _security(config, tmp_path, monkeypatch, "RAS\nVERDICT: PASS", blocking=True)
    assert outcome.blocked is None


def test_security_review_without_verdict_is_inconclusive_and_does_not_block(config, tmp_path, monkeypatch):
    outcome, _ = _security(config, tmp_path, monkeypatch, "Analyse sans conclusion.", blocking=True)
    assert outcome.blocked is None
    assert "Aucun verdict explicite" in outcome.notes[0]


def test_security_review_that_crashed_never_blocks(config, tmp_path, monkeypatch):
    outcome, _ = _security(config, tmp_path, monkeypatch, "VERDICT: FAIL", blocking=True, exit_code=1)
    assert outcome.blocked is None
    assert "n'a pas abouti" in outcome.notes[0]



def test_security_review_is_fail_closed_when_strict_and_verdict_is_missing(config, tmp_path, monkeypatch):
    _fake_ai(monkeypatch, _ok("Analyse sans conclusion."))
    _enable(config, security_review_enabled=True, reviews_fail_closed=True)
    outcome = run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "fallback")
    assert outcome.blocked and "aucun verdict" in outcome.blocked


def test_code_review_requires_explicit_pass_in_strict_mode(config, tmp_path, monkeypatch):
    _fake_ai(monkeypatch, _ok("Revue terminée sans verdict"))
    _enable(config, code_review_enabled=True, reviews_fail_closed=True)
    outcome = run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "fallback")
    assert outcome.blocked and "aucun verdict" in outcome.blocked


def test_code_review_fail_verdict_blocks_in_strict_mode(config, tmp_path, monkeypatch):
    _fake_ai(monkeypatch, _ok("Bug important\nVERDICT: FAIL"))
    _enable(config, code_review_enabled=True, reviews_fail_closed=True)
    outcome = run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "fallback")
    assert outcome.blocked and "VERDICT: FAIL" in outcome.blocked


# --- message de commit -----------------------------------------------------------------------------

def test_parse_commit_message_accepts_conventional_commits():
    assert parse_commit_message("feat(api): ajoute l'endpoint /ping") == "feat(api): ajoute l'endpoint /ping"
    assert parse_commit_message("fix: corrige le calcul du total") == "fix: corrige le calcul du total"
    assert parse_commit_message("refactor(core)!: change l'API") == "refactor(core)!: change l'API"


def test_parse_commit_message_ignores_noise_ansi_and_quotes():
    noisy = "\x1b[32m> bash git diff\x1b[0m\nAnalyse en cours...\n`feat(ui): ajoute le bouton`\n"
    assert parse_commit_message(noisy) == "feat(ui): ajoute le bouton"
    assert parse_commit_message('"fix: corrige"') == "fix: corrige"


def test_parse_commit_message_takes_the_last_conforming_line():
    assert parse_commit_message("feat: premier essai\nfix: version finale") == "fix: version finale"


def test_parse_commit_message_rejects_unusable_output():
    assert parse_commit_message("") is None
    assert parse_commit_message("UnknownError: Unexpected server error") is None
    assert parse_commit_message("Voici le message : ajoute un endpoint") is None
    assert parse_commit_message("feat: " + "x" * 200) is None       # trop long
    assert parse_commit_message("feat:sans espace") is None


def test_commit_message_is_generated_in_read_only_mode(config, tmp_path, monkeypatch):
    calls = []
    _fake_ai(monkeypatch, _ok("feat(api): ajoute /ping"), calls)
    _enable(config, commit_message_enabled=True)

    outcome = run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "Ajouter ping")

    assert outcome.commit_message == "feat(api): ajoute /ping"
    assert calls[0]["prompt"] == COMMIT_PROMPT
    assert outcome.notes == []   # le message de commit n'est pas une note d'issue


def test_commit_message_falls_back_when_the_answer_is_unusable_or_the_call_failed(config, tmp_path, monkeypatch):
    _enable(config, commit_message_enabled=True)
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    _fake_ai(monkeypatch, _ok("Voici une description libre, pas un message conventionnel."))
    assert run_ecc_checks(_repo(tmp_path / "a"), config, tmp_path / "logs", "x").commit_message is None
    _fake_ai(monkeypatch, lambda repo: (1, "feat: valide mais l'appel a échoué"))
    assert run_ecc_checks(_repo(tmp_path / "b"), config, tmp_path / "logs", "x").commit_message is None


def test_a_commit_made_by_the_message_generator_is_undone_but_the_message_is_kept(config, tmp_path, monkeypatch):
    """/prp-commit commite lui-même : le message est récupéré, mais le commit parasite est annulé
    (c'est le pipeline qui commite, après ses propres contrôles)."""
    def commits(repo):
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "feat: parasite")
        return 0, "feat(core): ajoute la fonctionnalité"
    _fake_ai(monkeypatch, commits)
    _enable(config, commit_message_enabled=True)
    repo = _repo(tmp_path)
    head, state = _git(repo, "rev-parse", "HEAD"), _state(repo)

    outcome = run_ecc_checks(repo, config, tmp_path / "logs", "x")

    assert outcome.commit_message == "feat(core): ajoute la fonctionnalité"
    assert _git(repo, "rev-parse", "HEAD") == head and _state(repo) == state


# --- ordre d'exécution -----------------------------------------------------------------------------

def test_checks_run_in_order_security_then_review_then_commit_message(config, tmp_path, monkeypatch):
    calls = []
    _fake_ai(monkeypatch, _ok("feat: ordre"), calls)
    _enable(config, security_review_enabled=True, code_review_enabled=True, commit_message_enabled=True)

    outcome = run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "x")

    assert [c["prompt"] for c in calls] == [SECURITY_PROMPT, REVIEW_PROMPT, COMMIT_PROMPT]
    assert isinstance(outcome, EccOutcome) and len(outcome.notes) == 2 and outcome.commit_message == "feat: ordre"



# --- vraies commandes ECC ----------------------------------------------------------------------

def test_reviews_invoke_the_real_ecc_commands(config, tmp_path, monkeypatch):
    """Régression : « si /code-review est disponible, applique-la » dans un prompt ne lance
    AUCUNE commande. La relecture et la revue passent maintenant `--command` à opencode."""
    calls = []
    _fake_ai(monkeypatch, _ok("RAS\nVERDICT: PASS"), calls)
    _enable(config, security_review_enabled=True, code_review_enabled=True, commit_message_enabled=True)

    run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "x")

    assert [c["kwargs"].get("command") for c in calls] == ["security", "code-review", None]


def test_reviews_fall_back_to_plain_prompts_when_commands_are_disabled(config, tmp_path, monkeypatch):
    calls = []
    _fake_ai(monkeypatch, _ok("RAS\nVERDICT: PASS"), calls)
    _enable(config, security_review_enabled=True, code_review_enabled=True, invoke_commands=False)

    run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "x")

    assert len(calls) == 2 and all("command" not in c["kwargs"] for c in calls)


# --- lot 9 : /build-fix -----------------------------------------------------------------------

def test_build_fix_command_only_for_typescript_repos_and_when_enabled(config):
    from opencode_pipeline.ecc import ECC_BUILD_FIX_COMMAND, build_fix_command

    assert build_fix_command(config, "node") is None   # ECC désactivé
    _enable(config, build_fix_enabled=True)
    assert build_fix_command(config, "node") == ECC_BUILD_FIX_COMMAND == "build-fix"
    assert build_fix_command(config, "angular") == "build-fix"
    assert build_fix_command(config, "spring") is None
    assert build_fix_command(config, None) is None
    config.ecc_invoke_commands = False
    assert build_fix_command(config, "node") is None


# --- correction après un VERDICT: FAIL explicite (review_fix.py) -------------------------------------------------

def test_tdd_directive_adds_new_tests_and_never_edits_existing_ones(config):
    _enable(config, use_tdd_workflow=True)
    text = augment_prompt_with_ecc("Fais le truc", config)
    assert "NOUVEAU test" in text and "ne modifie jamais un test existant" in text
    assert "adapte" not in text


def test_explicit_security_fail_is_fixable_and_keeps_the_review_text(config, tmp_path, monkeypatch):
    _fake_ai(monkeypatch, _ok("Injection SQL ligne 12\nVERDICT: FAIL"))
    _enable(config, security_review_enabled=True, reviews_fail_closed=True)
    outcome = run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "fallback")
    assert outcome.blocked and outcome.fixable and "Injection SQL" in outcome.security_fail_text


def test_explicit_code_review_fail_is_fixable_in_strict_mode(config, tmp_path, monkeypatch):
    _fake_ai(monkeypatch, _ok("Régression sur /ping\nVERDICT: FAIL"))
    _enable(config, code_review_enabled=True, reviews_fail_closed=True)
    outcome = run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "fallback")
    assert outcome.blocked and outcome.fixable and "Régression" in outcome.review_fail_text


def test_missing_verdict_or_crash_is_never_fixable(config, tmp_path, monkeypatch):
    _fake_ai(monkeypatch, _ok("Analyse sans conclusion."))
    _enable(config, security_review_enabled=True, reviews_fail_closed=True)
    outcome = run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "fallback")
    assert outcome.blocked and not outcome.fixable


def test_non_blocking_fail_is_not_fixable(config, tmp_path, monkeypatch):
    _fake_ai(monkeypatch, _ok("Problème\nVERDICT: FAIL"))
    _enable(config, code_review_enabled=True)   # mode historique : informatif
    outcome = run_ecc_checks(_repo(tmp_path), config, tmp_path / "logs", "fallback")
    assert not outcome.blocked and not outcome.fixable
