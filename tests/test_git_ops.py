"""Tests de opencode_pipeline.git_ops.

Utilise de vrais dépôts git locaux (tmp_path) plutôt que des mocks — plus
fiable pour valider le comportement réel de git, et git est disponible dans
tout environnement où ce pipeline tourne de toute façon."""
from __future__ import annotations

import os
import subprocess

import pytest

from opencode_pipeline.git_ops import (
    _redact,
    commit_and_push,
    create_or_checkout_branch,
    excluded_untracked_files,
    has_changes,
    is_unwanted_path,
    redact_text,
    run,
)


def _init_repo(path):
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "README.md").write_text("initial")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=path, check=True)


# ---------------------------------------------------------------------------
# _redact : sécurité — le token ne doit JAMAIS apparaître en clair dans un log
# ---------------------------------------------------------------------------

def test_redact_hides_token_in_url():
    cmd = ["git", "pull", "https://oauth2:SUPERSECRET123@gitlab.com/ns/repo.git", "main"]
    result = _redact(cmd)
    assert "SUPERSECRET123" not in result
    assert "***" in result


def test_redact_leaves_normal_commands_unchanged():
    cmd = ["git", "checkout", "-b", "feat_x"]
    assert _redact(cmd) == "git checkout -b feat_x"


# ---------------------------------------------------------------------------
# run()
# ---------------------------------------------------------------------------

def test_run_successful_command(tmp_path):
    _init_repo(tmp_path)
    result = run(["git", "log", "--oneline"], cwd=tmp_path)
    assert result.ok
    assert "initial" in result.stdout


def test_run_failing_command(tmp_path):
    _init_repo(tmp_path)
    result = run(["git", "checkout", "branche-inexistante"], cwd=tmp_path)
    assert not result.ok
    assert result.exit_code != 0


def test_run_may_fail_does_not_raise(tmp_path):
    _init_repo(tmp_path)
    # may_fail=True doit juste changer le niveau de log, pas le comportement
    result = run(["git", "checkout", "branche-inexistante"], cwd=tmp_path, may_fail=True)
    assert not result.ok


def test_run_nonexistent_command_returns_127(tmp_path):
    result = run(["une-commande-qui-nexiste-pas-du-tout"], cwd=tmp_path)
    assert result.exit_code == 127


def test_run_timeout_returns_124(tmp_path):
    _init_repo(tmp_path)
    result = run(["sleep", "2"], cwd=tmp_path, timeout=0.1)
    assert result.exit_code == 124


def test_run_timeout_with_partial_output_does_not_crash(tmp_path):
    """Régression : une commande qui a DÉJÀ affiché quelque chose avant le
    timeout (cas réel de `npm test` / `mvn test`) faisait planter run() avec
    un TypeError (bytes + str). `sleep` seul ne l'exposait pas car il n'affiche rien."""
    result = run(["sh", "-c", "echo avant-timeout; echo erreur-partielle >&2; sleep 5"], cwd=tmp_path, timeout=0.5)
    assert result.exit_code == 124
    assert "avant-timeout" in result.stdout
    assert "erreur-partielle" in result.stderr
    assert "[timeout dépassé]" in result.stderr


# ---------------------------------------------------------------------------
# has_changes()
# ---------------------------------------------------------------------------

def test_has_changes_false_on_clean_repo(tmp_path):
    _init_repo(tmp_path)
    assert has_changes(tmp_path) is False


def test_has_changes_true_after_modification(tmp_path):
    _init_repo(tmp_path)
    (tmp_path / "nouveau.txt").write_text("contenu")
    assert has_changes(tmp_path) is True


# ---------------------------------------------------------------------------
# commit_and_push() — dry_run uniquement (le push réel nécessite un remote)
# ---------------------------------------------------------------------------

def test_commit_and_push_dry_run_commits_locally_but_skips_push(tmp_path):
    _init_repo(tmp_path)
    # Lot 71 : le commit exige HEAD sur la branche nommée (comme le vrai flux :
    # create_or_checkout_branch a préparé la branche avant le commit).
    subprocess.run(["git", "checkout", "-q", "-b", "feat_test"], cwd=tmp_path, check=True)
    (tmp_path / "feature.txt").write_text("nouvelle fonctionnalité")

    result = commit_and_push(
        tmp_path, "feat_test", "ajout feature", "ns", "repo", "fake-token", dry_run=True
    )
    assert result.ok
    assert "DRY RUN" in result.stdout

    # Le commit local doit avoir réellement eu lieu
    log = subprocess.run(["git", "log", "--oneline"], cwd=tmp_path, capture_output=True, text=True)
    assert "Auto: ajout feature" in log.stdout


def test_commit_and_push_conventional_message_is_used_verbatim_with_trailer(tmp_path):
    """Un message Conventional Commits (ECC) ne doit pas recevoir le préfixe "Auto: " :
    `Auto: feat(api): ...` n'est plus parsable par commitlint/semantic-release."""
    _init_repo(tmp_path)
    subprocess.run(["git", "checkout", "-q", "-b", "feat_x"], cwd=tmp_path, check=True)
    (tmp_path / "feature.txt").write_text("contenu")

    result = commit_and_push(
        tmp_path, "feat_x", "feat(api): ajoute /ping", "ns", "repo", "token", dry_run=True, conventional=True,
    )
    assert result.ok

    def last(fmt):
        return subprocess.run(["git", "log", "-1", f"--format={fmt}"], cwd=tmp_path,
                              capture_output=True, text=True, check=True).stdout
    assert last("%s").strip() == "feat(api): ajoute /ping"
    assert "Generated-by: opencode-pipeline" in last("%B")


def _commit_count(path) -> int:
    out = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=path, capture_output=True, text=True, check=True)
    return int(out.stdout.strip())


def _current_branch(path) -> str:
    out = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=path, capture_output=True, text=True, check=True)
    return out.stdout.strip()


def test_commit_and_push_failed_push_does_not_duplicate_commits(tmp_path, monkeypatch):
    """Régression : @retry englobait tout commit_and_push, donc chaque tentative
    de push échouée refaisait un commit (--allow-empty) : 3 tentatives = 3 commits."""
    from opencode_pipeline import git_ops

    _init_repo(tmp_path)
    (tmp_path / "feature.txt").write_text("contenu")
    monkeypatch.setattr("time.sleep", lambda s: None)  # pas d'attente entre les retries
    monkeypatch.setattr(git_ops, "_remote_url", lambda *a, **k: str(tmp_path / "remote-inexistant.git"))

    result = commit_and_push(tmp_path, _current_branch(tmp_path), "msg", "ns", "repo", "token")

    assert not result.ok
    assert _commit_count(tmp_path) == 2  # "initial" + UN seul commit auto, malgré les retries


def test_commit_and_push_real_push_to_bare_remote(tmp_path, monkeypatch):
    from opencode_pipeline import git_ops

    work = tmp_path / "work"
    work.mkdir()
    _init_repo(work)
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    (work / "feature.txt").write_text("contenu")
    monkeypatch.setattr(git_ops, "_remote_url", lambda *a, **k: str(bare))
    branch = _current_branch(work)

    result = commit_and_push(work, branch, "msg", "ns", "repo", "token")

    assert result.ok
    remote_log = subprocess.run(["git", "log", "--oneline", branch], cwd=bare, capture_output=True, text=True)
    assert "Auto: msg" in remote_log.stdout
    assert _commit_count(work) == 2


def test_commit_and_push_without_changes_makes_no_empty_commit(tmp_path):
    """Lot 71 : sans changement (cas de la reprise d'un run interrompu après le
    commit), AUCUN commit vide n'est créé — commit-tree est sauté et le flux
    poursuit vers le push des commits déjà présents sur la branche."""
    _init_repo(tmp_path)
    subprocess.run(["git", "checkout", "-q", "-b", "feat_x"], cwd=tmp_path, check=True)
    result = commit_and_push(tmp_path, "feat_x", "msg", "ns", "repo", "token", dry_run=True)
    assert result.ok
    assert _commit_count(tmp_path) == 1   # aucun commit vide
    assert "DRY RUN" in result.stdout


def test_commit_and_push_fails_cleanly_when_commit_fails(tmp_path):
    """Un dossier qui n'est pas un dépôt git doit faire échouer proprement le commit."""
    not_a_repo = tmp_path / "pas-un-repo"
    not_a_repo.mkdir()
    result = commit_and_push(not_a_repo, "feat_x", "msg", "ns", "repo", "token", dry_run=True)
    assert not result.ok


# ---------------------------------------------------------------------------
# create_or_checkout_branch() — vrais dépôts : un remote "bare" local fait
# office de GitLab ; _remote_url est redirigé vers lui.
# ---------------------------------------------------------------------------

def _git(path, *args):
    return subprocess.run(["git", *args], cwd=path, capture_output=True, text=True, check=True).stdout.strip()


def _setup_remote_and_clone(tmp_path, monkeypatch):
    """Crée un remote bare avec un commit sur main, et un clone de travail.
    HOME est isolé : create_or_checkout_branch écrit dans ~/.gitconfig
    (safe.directory), ce qui ne doit jamais polluer la config de l'utilisateur."""
    from opencode_pipeline import git_ops

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    subprocess.run(["git", "config", "--global", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "config", "--global", "user.name", "Test"], check=True)

    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=seed, check=True)
    (seed / "base.txt").write_text("base")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "base")
    _git(seed, "push", "-q", str(bare), "main")

    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)
    monkeypatch.setattr(git_ops, "_remote_url", lambda *a, **k: str(bare))
    monkeypatch.setattr("time.sleep", lambda s: None)
    return bare, seed, work


def test_create_branch_creates_it_from_up_to_date_main(tmp_path, monkeypatch):
    bare, seed, work = _setup_remote_and_clone(tmp_path, monkeypatch)
    # Un nouveau commit arrive sur le remote APRÈS le clone : la branche doit le contenir.
    (seed / "nouveau.txt").write_text("arrivé après le clone")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "nouveau")
    _git(seed, "push", "-q", str(bare), "main")

    result = create_or_checkout_branch(work, "feat_x", "ns", "repo", "token")

    assert result.ok
    assert _git(work, "rev-parse", "--abbrev-ref", "HEAD") == "feat_x"
    assert (work / "nouveau.txt").exists()


def test_create_branch_refuses_and_preserves_uncommitted_and_untracked_files(tmp_path, monkeypatch):
    """Avant-tests : refuser le dépôt sale sans supprimer le travail local."""
    _, _, work = _setup_remote_and_clone(tmp_path, monkeypatch)
    (work / "base.txt").write_text("modifié à la main")
    (work / "brouillon.txt").write_text("fichier non suivi")

    result = create_or_checkout_branch(work, "feat_x", "ns", "repo", "token")

    assert not result.ok
    assert "Dépôt sale" in result.stderr
    assert (work / "base.txt").read_text() == "modifié à la main"
    assert (work / "brouillon.txt").read_text() == "fichier non suivi"


def test_create_branch_reuses_existing_branch_and_merges_main(tmp_path, monkeypatch):
    bare, seed, work = _setup_remote_and_clone(tmp_path, monkeypatch)
    assert create_or_checkout_branch(work, "feat_x", "ns", "repo", "token").ok
    (work / "ma-feature.txt").write_text("travail de la branche")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "feature")
    # main avance entre-temps sur le remote
    (seed / "hotfix.txt").write_text("hotfix")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "hotfix")
    _git(seed, "push", "-q", str(bare), "main")

    result = create_or_checkout_branch(work, "feat_x", "ns", "repo", "token")

    assert result.ok
    assert _git(work, "rev-parse", "--abbrev-ref", "HEAD") == "feat_x"
    assert (work / "ma-feature.txt").exists()   # le travail de la branche est conservé
    assert (work / "hotfix.txt").exists()       # main a bien été mergé dedans


def test_create_branch_fails_when_directory_is_missing(tmp_path, monkeypatch):
    _setup_remote_and_clone(tmp_path, monkeypatch)
    result = create_or_checkout_branch(tmp_path / "n-existe-pas", "feat_x", "ns", "repo", "token")
    assert not result.ok
    assert "n'existe pas" in result.stderr


def test_create_branch_fails_when_main_cannot_be_pulled(tmp_path, monkeypatch):
    from opencode_pipeline import git_ops

    _, _, work = _setup_remote_and_clone(tmp_path, monkeypatch)
    monkeypatch.setattr(git_ops, "_remote_url", lambda *a, **k: str(tmp_path / "remote-inexistant.git"))
    result = create_or_checkout_branch(work, "feat_x", "ns", "repo", "token")
    assert not result.ok


def test_redact_text_hides_token_in_free_text():
    leaky = "fatal: unable to access 'https://oauth2:glpat-SECRET@gitlab.com/ns/repo.git/': 403"
    cleaned = redact_text(leaky)
    assert "glpat-SECRET" not in cleaned
    # Lot 73 : le motif générique des URL à identifiants masque le userinfo ENTIÈRE
    # (utilisateur + mot de passe) — plus fort que l'ancien « oauth2:***@ ».
    assert "https://***@gitlab.com" in cleaned
    assert redact_text("rien à masquer") == "rien à masquer"


def test_run_passes_the_given_environment_to_the_command(tmp_path):
    result = run(["sh", "-c", "echo $FOO"], cwd=tmp_path, env={"FOO": "bar", "PATH": os.environ["PATH"]})
    assert result.stdout.strip() == "bar"


def test_run_with_untrusted_env_hides_the_pipeline_secrets(monkeypatch, tmp_path):
    from opencode_pipeline.hardening import untrusted_env

    monkeypatch.setenv("GITLAB_TOKEN", "glpat-secret")
    visible = run(["sh", "-c", "echo ${GITLAB_TOKEN:-absent}"], cwd=tmp_path)
    hidden = run(["sh", "-c", "echo ${GITLAB_TOKEN:-absent}"], cwd=tmp_path, env=untrusted_env())
    assert visible.stdout.strip() == "glpat-secret"  # sans env : héritage (cas des commandes git)
    assert hidden.stdout.strip() == "absent"


# ---------------------------------------------------------------------------
# Token GitLab : jamais dans la ligne de commande
# ---------------------------------------------------------------------------

def test_remote_url_carries_no_credentials():
    from opencode_pipeline import git_ops
    assert git_ops._remote_url("ns", "repo") == "https://gitlab.com/ns/repo.git"


def test_git_auth_env_feeds_the_token_to_git_through_a_credential_helper(tmp_path, monkeypatch):
    from opencode_pipeline.git_ops import _git_auth_env

    monkeypatch.setenv("HOME", str(tmp_path))            # aucun helper global de l'utilisateur
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    proc = subprocess.run(
        ["git", "credential", "fill"], input="protocol=https\nhost=gitlab.com\n\n",
        capture_output=True, text=True, env=_git_auth_env("glpat-SECRET-42"), cwd=tmp_path, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "username=oauth2" in proc.stdout
    assert "password=glpat-SECRET-42" in proc.stdout


def test_the_gitlab_token_never_appears_in_a_git_command_line(tmp_path, monkeypatch):
    """Régression : le token était dans l'URL passée en argument (`git pull https://oauth2:TOKEN@...`),
    lisible par tout utilisateur de la machine via /proc/<pid>/cmdline ou `ps aux`."""
    from opencode_pipeline import git_ops

    _, _, work = _setup_remote_and_clone(tmp_path, monkeypatch)
    seen = []
    real_run = git_ops.run

    def spy(cmd, *a, **k):
        seen.append((list(cmd), k.get("env")))
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(git_ops, "run", spy)
    secret = "glpat-NE-DOIT-PAS-FUIR"
    assert create_or_checkout_branch(work, "feat_x", "ns", "repo", secret).ok
    (work / "f.txt").write_text("x")
    assert commit_and_push(work, "feat_x", "msg", "ns", "repo", secret).ok

    assert seen
    assert not any(secret in part for cmd, _ in seen for part in cmd)
    for cmd, env in seen:
        if cmd[:2] in (["git", "fetch"], ["git", "push"]):
            assert env is not None and env["PIPELINE_GIT_TOKEN"] == secret, cmd
        else:   # reset, clean, checkout, commit... n'ont pas besoin du token
            assert env is None or "PIPELINE_GIT_TOKEN" not in env, cmd


# ---------------------------------------------------------------------------
# Lot 7 : garde-fou de commit (.gitignore incomplet)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    ".env", "api/.env", ".env.local", ".env.production", "node_modules/", "web/node_modules/a.js",
    "dist/main.js", "dist/", "target/classes/A.class", "coverage/lcov.info", ".angular/cache/x",
    "certs/server.key", "id_rsa", "server.pem", "debug.log", "__pycache__/x.pyc", ".DS_Store",
])
def test_is_unwanted_path_flags_build_outputs_and_secrets(path):
    assert is_unwanted_path(path) is True


@pytest.mark.parametrize("path", [
    ".env.example", ".env.sample", ".envrc", "src/app/build/util.ts", "src/dist.ts", "docs/target.md",
    "src/environments/environment.ts", "src/keys.ts", "README.md", "CHANGELOG", "src/app/",
])
def test_is_unwanted_path_keeps_real_source_files(path):
    assert is_unwanted_path(path) is False


def test_has_changes_ignores_build_dirs_and_secrets_missing_from_gitignore(tmp_path):
    _init_repo(tmp_path)
    (tmp_path / ".env").write_text("SECRET=1")
    (tmp_path / "node_modules" / "x").mkdir(parents=True)
    (tmp_path / "node_modules" / "x" / "index.js").write_text("x")
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "main.js").write_text("x")
    assert has_changes(tmp_path) is False
    assert excluded_untracked_files(tmp_path) == [".env", "dist/", "node_modules/"]


def test_commit_keeps_secrets_out_but_commits_the_real_change(tmp_path):
    _init_repo(tmp_path)
    subprocess.run(["git", "checkout", "-q", "-b", "feat_x"], cwd=tmp_path, check=True)
    (tmp_path / "app.js").write_text("console.log(1)")
    (tmp_path / ".env.example").write_text("SECRET=")
    (tmp_path / ".env.local").write_text("SECRET=1")
    (tmp_path / "server.key").write_text("k")
    assert has_changes(tmp_path) is True
    assert commit_and_push(tmp_path, "feat_x", "msg", "ns", "repo", "token", dry_run=True).ok
    committed = subprocess.run(
        ["git", "show", "--name-only", "--format=", "HEAD"], cwd=tmp_path, capture_output=True, text=True, check=True,
    ).stdout.split()
    assert "app.js" in committed and ".env.example" in committed
    assert ".env.local" not in committed and "server.key" not in committed
    assert (tmp_path / ".env.local").exists()  # resté sur le disque
    assert excluded_untracked_files(tmp_path) == [".env.local", "server.key"]


# ---------------------------------------------------------------------------
# create_or_checkout_branch(start_from_remote=True) — repartir d'une branche
# déjà poussée (MR refusée puis fermée) au lieu de la branche principale.
# ---------------------------------------------------------------------------

def _push_branch_with_work(seed, bare, name="feat_ancien"):
    _git(seed, "checkout", "-q", "-b", name)
    (seed / "travail.txt").write_text("travail du run précédent")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "travail")
    _git(seed, "push", "-q", str(bare), name)
    _git(seed, "checkout", "-q", "main")


def test_start_from_remote_reprend_les_commits_de_la_branche(tmp_path, monkeypatch):
    bare, seed, work = _setup_remote_and_clone(tmp_path, monkeypatch)
    _push_branch_with_work(seed, bare)

    result = create_or_checkout_branch(work, "feat_ancien", "ns", "repo", "token", start_from_remote=True)

    assert result.ok, result.stderr
    assert _git(work, "rev-parse", "--abbrev-ref", "HEAD") == "feat_ancien"
    assert (work / "travail.txt").read_text() == "travail du run précédent"   # PAS repartie de zéro


def test_start_from_remote_integre_aussi_les_nouveautes_de_main(tmp_path, monkeypatch):
    bare, seed, work = _setup_remote_and_clone(tmp_path, monkeypatch)
    _push_branch_with_work(seed, bare)
    (seed / "nouveau.txt").write_text("arrivé sur main entre-temps")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "nouveau")
    _git(seed, "push", "-q", str(bare), "main")

    assert create_or_checkout_branch(work, "feat_ancien", "ns", "repo", "token", start_from_remote=True).ok
    assert (work / "travail.txt").exists() and (work / "nouveau.txt").exists()


def test_start_from_remote_branche_absente_echoue_sans_repli_sur_main(tmp_path, monkeypatch):
    bare, seed, work = _setup_remote_and_clone(tmp_path, monkeypatch)

    result = create_or_checkout_branch(work, "feat_inconnue", "ns", "repo", "token", start_from_remote=True)

    assert not result.ok
    assert "introuvable sur le remote" in result.stderr
    assert _git(work, "branch", "--list", "feat_inconnue") == ""   # aucune branche créée depuis main


def test_start_from_remote_avance_une_copie_locale_en_retard(tmp_path, monkeypatch):
    bare, seed, work = _setup_remote_and_clone(tmp_path, monkeypatch)
    _push_branch_with_work(seed, bare)
    assert create_or_checkout_branch(work, "feat_ancien", "ns", "repo", "token", start_from_remote=True).ok
    _git(work, "checkout", "-q", "main")
    # le remote avance (nouveau commit sur la branche)
    _git(seed, "checkout", "-q", "feat_ancien")
    (seed / "suite.txt").write_text("suite")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "suite")
    _git(seed, "push", "-q", str(bare), "feat_ancien")

    assert create_or_checkout_branch(work, "feat_ancien", "ns", "repo", "token", start_from_remote=True).ok
    assert (work / "suite.txt").exists()


def test_start_from_remote_copie_locale_divergente_refusee(tmp_path, monkeypatch):
    bare, seed, work = _setup_remote_and_clone(tmp_path, monkeypatch)
    _push_branch_with_work(seed, bare)
    assert create_or_checkout_branch(work, "feat_ancien", "ns", "repo", "token", start_from_remote=True).ok
    (work / "local.txt").write_text("commit local jamais poussé")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "local")
    _git(work, "checkout", "-q", "main")
    _git(seed, "checkout", "-q", "feat_ancien")
    (seed / "distant.txt").write_text("d")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "distant")
    _git(seed, "push", "-q", str(bare), "feat_ancien")

    result = create_or_checkout_branch(work, "feat_ancien", "ns", "repo", "token", start_from_remote=True)

    assert not result.ok and "divergé" in result.stderr
