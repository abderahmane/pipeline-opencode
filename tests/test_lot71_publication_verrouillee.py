"""Lot 71 — verrou de publication : les octets publiés sont les octets testés.

Ferme les 6 défauts « Priorité 1 » :
1. l'empreinte expected_tree ne verrouillait pas le contenu (calculée après les
   tests, commit relisant un index mutable, conversions autocrlf/ident) ;
2. angles morts du scan de secrets (octet nul, attribut `binary`, commits créés
   pendant les tests) ;
3. snapshot_tree() lançait `git add -A` sans la garde UnsafeGitConfig ;
4. status::to_test posé avant les tests : issue bloquée sans MR en cas
   d'interruption ;
5. --resume : faux succès no_changes quand le commit a réussi mais pas le
   push/MR ;
6. contournement des permissions Git de l'agent (chemin absolu, wrapper shell,
   préfixe, options).

Choix méthodologique (même principe que test_git_ops.py) : de VRAIS dépôts git
pour tout ce qui touche aux objets git (arbres, blobs, refs) — les conversions
et la plomberie ne se simulent pas de façon fiable. Doubles explicites pour
GitLab/Telegram/gitleaks/opencode.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from opencode_pipeline import git_ops, pipeline, publish_gate
from opencode_pipeline import secret_scan as ss
from opencode_pipeline.autocorrect_guard import snapshot_tree
from opencode_pipeline.git_ops import (
    CmdResult,
    PublicationMismatch,
    UnsafeGitConfig,
    commit_and_push,
    commits_beyond,
    stage_changes,
)
from opencode_pipeline.pipeline import (
    AutocorrectOutcome,
    _confirm_to_test_after_publish,
    _to_test_candidates,
)
from opencode_pipeline.publish_gate import (
    DiffEntry,
    _worktree_byte_mismatches,
    evaluate_publication,
)

OK = CmdResult(0, "", "")
SHA1 = "a" * 40


# ---------------------------------------------------------------------------
# Harnais git réel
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
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")
    return path


def _tree_sha(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD^{tree}")


def _stage_all(repo: Path) -> None:
    _git(repo, "add", "-A")


# ---------------------------------------------------------------------------
# 1. Le commit est construit sur l'arbre VÉRIFIÉ (plus de relecture d'index)
# ---------------------------------------------------------------------------

def test_commit_built_on_verified_tree_even_if_worktree_mutates_midway(tmp_path, monkeypatch):
    """La fenêtre TOCTOU est fermée : un fichier modifié (et re-stagé) APRÈS la
    vérification d'empreinte mais PENDANT le commit n'entre PAS dans le commit.
    Avec `git commit` (l'ancien code), la re-lecture de l'index l'aurait publié
    sans qu'il ait été testé ; `commit-tree` consomme l'objet arbre vérifié."""
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "version testée\n"})
    _git(repo, "checkout", "-q", "-b", "feat_x")
    (repo / "src" / "app.py").write_text("version deux\n")
    _stage_all(repo)
    expected = _git(repo, "write-tree")

    real_run = git_ops.run

    def run_saboteur(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "commit-tree"]:
            # mutation concurrente DANS la fenêtre vérification → écriture :
            # re-stagée, donc l'index ne correspond plus à l'arbre vérifié.
            (repo / "src" / "sabotage.txt").write_text("jamais testé\n")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(git_ops, "run", run_saboteur)
    result = commit_and_push(repo, "feat_x", "msg", "ns", "repo", "tok", dry_run=True,
                             expected_tree=expected)
    assert result.ok
    assert _tree_sha(repo) == expected   # le commit porte l'arbre VÉRIFIÉ
    committed = _git(repo, "show", "--name-only", "--format=", "HEAD").split()
    assert "src/sabotage.txt" not in committed   # la mutation n'a pas été publiée


def test_commit_refused_when_branch_moved_concurrently(tmp_path, monkeypatch):
    """update-ref atomique (CAS) : si la branche a bougé entre la lecture du SHA
    et l'avance de ref, la publication est invalidée — rien n'est commité sur la
    branche ni poussé."""
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "un\n"})
    _git(repo, "checkout", "-q", "-b", "feat_x")
    (repo / "src" / "app.py").write_text("deux\n")
    _stage_all(repo)
    expected = _git(repo, "write-tree")

    real_run = git_ops.run

    def run_concurrent(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "update-ref"]:
            # un autre acteur avance la branche pendant la publication
            head = _git(repo, "rev-parse", "refs/heads/feat_x")
            concurrent = real_run(["git", "commit-tree", _tree_sha(repo), "-p", head,
                                   "-m", "commit concurrent"], cwd=repo)
            subprocess.run(["git", "update-ref", "refs/heads/feat_x", concurrent.stdout.strip(), head],
                           cwd=repo, check=True, capture_output=True)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(git_ops, "run", run_concurrent)
    with pytest.raises(PublicationMismatch, match="update-ref atomique refusé"):
        commit_and_push(repo, "feat_x", "msg", "ns", "repo", "tok", dry_run=True,
                        expected_tree=expected)
    assert "commit concurrent" in _git(repo, "log", "--format=%s", "-1", "feat_x")


def test_commit_refused_when_head_not_on_named_branch(tmp_path):
    """Le commit exige HEAD sur la branche nommée : l'ancien `git commit` écrivait
    sur la branche COURANTE (master) puis le push poussait `feat_x` — le commit
    n'était jamais poussé. Échec fermé désormais."""
    repo = _init_repo(tmp_path / "repo")
    (repo / "nouveau.txt").write_text("x\n")
    result = commit_and_push(repo, "feat_x", "msg", "ns", "repo", "tok", dry_run=True)
    assert not result.ok
    assert "HEAD n'est pas sur la branche" in result.stderr
    assert _git(repo, "rev-list", "--count", "HEAD") == "1"   # rien n'a été committé


def test_resume_publishes_existing_commits_to_bare_remote(tmp_path, monkeypatch):
    """Reprise : rien d'indexé mais la branche porte un commit non poussé —
    aucun commit vide n'est créé, le flux pousse les commits existants."""
    from opencode_pipeline import git_ops as g

    work = tmp_path / "work"
    _init_repo(work)
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", "-b", "feat_x")
    (work / "feature.txt").write_text("travail déjà commité\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "Auto: travail de la tentative précédente")
    monkeypatch.setattr(g, "_remote_url", lambda *a, **k: str(bare))

    result = commit_and_push(work, "feat_x", "n'importe quoi", "ns", "repo", "tok")
    assert result.ok
    assert _git(work, "rev-list", "--count", "HEAD") == "2"   # AUCUN commit vide
    assert "travail déjà commité" in _git(bare, "show", "feat_x:feature.txt")


def test_commits_beyond_counts_unpublished_work(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    assert commits_beyond(repo, "main", "main") == 0
    _git(repo, "checkout", "-q", "-b", "feat_x")
    (repo / "f.txt").write_text("x\n")
    _stage_all(repo)
    _git(repo, "commit", "-q", "-m", "un")
    assert commits_beyond(repo, "main", "feat_x") == 1
    assert commits_beyond(repo, "branche-inexistante", "feat_x") is None   # échec fermé


# ---------------------------------------------------------------------------
# 2. Les octets publiés sont les octets testés (conversions détectées)
# ---------------------------------------------------------------------------

def test_autocrlf_is_neutralized_for_pipeline_git_calls(tmp_path):
    """core.autocrlf=true dans .git/config ne doit PLUS réécrire les fins de ligne
    au staging du PIPELINE (stage_changes, porté par safe_git_settings) : le blob
    stocke les octets BRUTS du disque (ceux que les tests ont exercés)."""
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "config", "core.autocrlf", "true")
    (repo / "crlf.txt").write_bytes(b"ligne un\r\nligne deux\r\n")
    stage_changes(repo)   # staging PAR LE PIPELINE (autocrlf forcé à false)
    sha = _git(repo, "ls-files", "-s", "crlf.txt").split()[1]
    brut = subprocess.run(["git", "hash-object", "--no-filters", "crlf.txt"], cwd=repo,
                          capture_output=True, text=True, check=True).stdout.strip()
    assert sha == brut   # blob == octets bruts : autocrlf n'a pas converti
    blob = subprocess.run(["git", "cat-file", "blob", sha], cwd=repo,
                          capture_output=True, check=True).stdout
    assert blob.endswith(b"\r\n")


def test_conversion_attribute_divergence_is_blocked(tmp_path):
    """Un attribut .gitattributes (ident) qui réécrit les octets au staging rend
    les octets publiés différents des octets testés → publication refusée."""
    from opencode_pipeline.publish_gate import staged_tree
    repo = _init_repo(tmp_path / "repo", {".gitattributes": "*.md ident\n"})
    baseline = snapshot_tree(repo)
    (repo / "doc.md").write_text("x $Id: aabbccdd $ y\n")
    _stage_all(repo)
    pub = evaluate_publication(
        _publish_config(tmp_path), repo, "repo", "feat_x", baseline,
        policy_active=True, tests_ok=True, validated_tree=None,
    )
    assert pub.blocked
    assert any("conversion git active" in r for r in pub.reasons)
    assert staged_tree(repo)[0] is not None


def _publish_config(tmp_path):
    """Config minimale : les DEUX repos déclarés (le flux complet en a besoin) et
    leurs dossiers créés — les tests unitaires n'utilisent que repo/."""
    from opencode_pipeline.config import Config, RepoConfig
    for name in ("todo-backend", "todo-frontend"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    return Config(
        repos=[RepoConfig("todo-backend", "node"), RepoConfig("todo-frontend", "angular")],
        data_dir=tmp_path,
        gitlab_token="fake", telegram_bot_token="fake", telegram_chat_id="1",
        namespace="ns", tasks_project="ns/taches",
        secret_scan_enabled=False,
    )


def test_validated_tree_changed_since_tests_blocks_publication(tmp_path):
    """L'arbre actuel doit encore égaler la photo d'AVANT les tests : un fichier
    modifié pendant leur exécution invalide la validation (avant, l'empreinte
    calculée après coup ratait la photo et publiait le contenu modifié)."""
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "version un\n"})
    validated = snapshot_tree(repo)   # photo prise avant les tests
    (repo / "src" / "app.py").write_text("modifié PENDANT les tests\n")
    _stage_all(repo)
    pub = evaluate_publication(
        _publish_config(tmp_path), repo, "repo", "feat_x", snapshot_tree(repo),
        policy_active=True, tests_ok=True, validated_tree=validated,
    )
    assert pub.blocked
    assert any("contenu modifié depuis le lancement des tests" in r for r in pub.reasons)


def test_validated_tree_matching_content_publishes(tmp_path):
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "version un\n"})
    baseline = snapshot_tree(repo)
    validated = snapshot_tree(repo)   # rien n'a bougé : photo == arbre actuel
    pub = evaluate_publication(
        _publish_config(tmp_path), repo, "repo", "feat_x", baseline,
        policy_active=True, tests_ok=True, validated_tree=validated,
    )
    assert not pub.blocked
    assert pub.staged_tree == validated


def test_byte_mismatch_helper_classifies_drift(tmp_path):
    """Classification du vérificateur par octets : divergence de contenu (fichier
    modifié après le staging) citée explicitement, fichier absent signalé."""
    repo = _init_repo(tmp_path / "repo")
    (repo / "f.txt").write_text("ancien contenu\n")
    _stage_all(repo)
    ancien_sha = _git(repo, "ls-files", "-s", "f.txt").split()[1]
    entries = [DiffEntry("A", "f.txt", dst_sha=ancien_sha)]
    assert _worktree_byte_mismatches(repo, entries) == []   # octets == blob : OK
    (repo / "f.txt").write_text("contenu différent\n")
    problemes = _worktree_byte_mismatches(repo, entries)
    assert len(problemes) == 1 and "f.txt" in problemes[0] and "ne correspond pas" in problemes[0]
    (repo / "f.txt").unlink()
    problemes = _worktree_byte_mismatches(repo, entries)
    assert "absent de l'arbre de travail" in problemes[0]


def test_byte_mismatch_helper_ignores_symlinks_and_gitlinks(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    entries = [
        DiffEntry("A", "lien", dst_mode="120000", dst_sha=SHA1),
        DiffEntry("A", "module", dst_mode="160000", dst_sha=SHA1),
        DiffEntry("D", "supprime", dst_sha=""),
    ]
    assert _worktree_byte_mismatches(repo, entries) == []


# ---------------------------------------------------------------------------
# 3. snapshot_tree passe par stage_changes (filtre clean refusé, jamais exécuté)
# ---------------------------------------------------------------------------

def test_snapshot_tree_refuses_unsafe_filter_without_executing_it(tmp_path):
    """Un filtre clean posé dans .git/config est REFUSÉ avant tout `git add` — et
    son script n'est JAMAIS exécuté par le pipeline (avant, snapshot_tree le
    lançait alors que le commit le refusait)."""
    filtre = tmp_path / "filtre_clean.sh"
    marqueur = tmp_path / "MARQUEUR_FILTRE"
    filtre.write_text(f"#!/bin/sh\ntouch {marqueur}\ncat\n")
    filtre.chmod(0o755)
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "config", "filter.maudit.clean", str(filtre))
    _git(repo, "config", "filter.maudit.required", "true")
    (repo / "nouveau.txt").write_text("x\n")
    with pytest.raises(UnsafeGitConfig):
        stage_changes(repo)
    assert snapshot_tree(repo) is None
    assert not marqueur.exists()   # le filtre n'a PAS tourné


def test_snapshot_tree_uses_the_same_staging_as_the_commit(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    (repo / "nouveau.txt").write_text("x\n")
    sha = snapshot_tree(repo)
    assert sha == publish_gate.staged_tree(repo)[0]
    assert sha == _git(repo, "write-tree")


def test_snapshot_tree_none_on_non_repo(tmp_path):
    assert snapshot_tree(tmp_path) is None


# ---------------------------------------------------------------------------
# 4. Scan de secrets : extraction des octets publiés (binaires + commits du run)
# ---------------------------------------------------------------------------

def test_changed_post_image_paths_unions_staged_and_branch_commits(tmp_path):
    repo = _init_repo(tmp_path / "repo", {"supprime.txt": "à supprimer\n"})
    _git(repo, "checkout", "-q", "-b", "feat_x")
    # commit créé « pendant les tests » : invisible de --staged
    (repo / "commit_pendant_tests.txt").write_text("secret du commit\n")
    _stage_all(repo)
    _git(repo, "commit", "-q", "-m", "commit du harnais")
    # travail indexé non commité + suppression d'un fichier suivi
    (repo / "travail_indexe.txt").write_text("secret du staging\n")
    _stage_all(repo)
    _git(repo, "rm", "-q", "supprime.txt")
    chemins, erreur = ss._changed_post_image_paths(repo, "main")
    assert erreur is None
    assert "commit_pendant_tests.txt" in chemins
    assert "travail_indexe.txt" in chemins
    assert "supprime.txt" not in chemins
    assert len(chemins) == len(set(chemins))   # dédupliqué


def test_changed_post_image_paths_fails_closed_on_unknown_base(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    chemins, erreur = ss._changed_post_image_paths(repo, "branche-inexistante")
    assert chemins == [] and erreur


def test_extract_publication_blobs_writes_exact_raw_bytes(tmp_path):
    """Octet nul et octets non-UTF8 : extraits TELS QUELS depuis l'objet database
    (le mode `git` de gitleaks les rendait invisibles — « Binary files differ »).
    Lot 86 : noms neutres sans extension — la cartographie relie au chemin réel."""
    repo = _init_repo(tmp_path / "repo")
    brut = b"clef = AKIA\x00EXAMPLE\r\n\xff\xfe binaire\n"
    (repo / "binaire.bin").write_bytes(brut)
    (repo / "texte.txt").write_text("lisible\n")
    _stage_all(repo)
    dest = tmp_path / "extraction"
    dest.mkdir()
    mapping: dict[str, str] = {}
    sautes = ss.extract_publication_blobs(repo, ["binaire.bin", "texte.txt", "absent.txt"], dest, mapping)
    assert sautes == ["absent.txt"]
    assert mapping == {"b00001": "binaire.bin", "b00002": "texte.txt"}
    assert (dest / "b00001").read_bytes() == brut
    assert (dest / "b00002").read_text() == "lisible\n"


def test_extract_publication_blobs_skips_oversized_and_unsafe_paths(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    (repo / "gros.bin").write_bytes(b"x" * 100)
    (repo / "normal.txt").write_text("ok\n")
    _stage_all(repo)
    monkeypatch.setattr(ss, "_MAX_BLOB_BYTES", 50)
    dest = tmp_path / "extraction"
    dest.mkdir()
    mapping: dict[str, str] = {}
    sautes = ss.extract_publication_blobs(repo, ["gros.bin", "normal.txt", "../evade", ""], dest, mapping)
    assert "gros.bin" in sautes and "../evade" in sautes and "" in sautes
    assert mapping == {"b00001": "normal.txt"}   # lot 86 : seul normal.txt est extrait
    assert not any(p.name.startswith("gros") for p in dest.iterdir())


def _fake_gitleaks_only(monkeypatch, calls, staged_exit=0, dir_exit=0, dir_findings=None):
    """Remplace run_cmd : les commandes gitleaks sont simulées, les commandes GIT
    passent par le vrai git_ops.run (l'extraction tourne sur un vrai dépôt)."""
    real_run = git_ops.run

    def fake(cmd, cwd=None, **kwargs):
        if cmd and cmd[0] == ss.GITLEAKS_BIN:
            calls.append(cmd)
            if "--staged" in cmd:
                Path(cmd[cmd.index("--report-path") + 1]).write_text("[]", encoding="utf-8")
                return CmdResult(staged_exit, "", "")
            if cmd[1] == "dir":
                findings = json.dumps(dir_findings or [], ensure_ascii=False)
                Path(cmd[cmd.index("--report-path") + 1]).write_text(findings, encoding="utf-8")
                return CmdResult(dir_exit, "", "")
        return real_run(cmd, cwd=cwd, **kwargs)

    monkeypatch.setattr(ss, "run_cmd", fake)
    monkeypatch.setattr(ss.shutil, "which", lambda name: "/usr/local/bin/gitleaks")


DIR_FINDING = {"RuleID": "aws-key", "Description": "AWS Access Key", "File": "commit_pendant_tests.txt",
               "StartLine": 1, "Secret": "AKIAEXAMPLE", "Match": "AKIAEXAMPLE"}


def test_scan_extended_catches_leak_in_commit_created_during_the_run(tmp_path, monkeypatch):
    """Le scénario du rapport : un faux jeton committé pendant les tests partait
    dans l'historique poussé sans scan (--staged ne voit que index↔HEAD). Le
    second passage (octets bruts de base...HEAD) le détecte."""
    config = _publish_config(tmp_path)
    config.secret_scan_enabled = True
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "checkout", "-q", "-b", "feat_x")
    (repo / "commit_pendant_tests.txt").write_text("token = AKIAEXAMPLE\n")
    _stage_all(repo)
    _git(repo, "commit", "-q", "-m", "commit du harnais de tests")
    assert subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=repo).returncode == 0  # index propre

    calls: list[list[str]] = []
    _fake_gitleaks_only(monkeypatch, calls, dir_findings=[DIR_FINDING])
    outcome = ss.scan_staged_secrets(repo, config, base_branch="main")
    assert outcome is not None and outcome.blocked and outcome.findings == 1
    assert "commit_pendant_tests.txt" in outcome.note
    assert "AKIAEXAMPLE" not in outcome.note   # --redact simulé : jamais recopié
    assert any("--staged" in c for c in calls) and any(c[1] == "dir" for c in calls)


def test_scan_dir_failure_is_fail_closed(tmp_path, monkeypatch):
    config = _publish_config(tmp_path)
    config.secret_scan_enabled = True
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "checkout", "-q", "-b", "feat_x")
    (repo / "f.txt").write_text("x\n")
    _stage_all(repo)
    calls: list[list[str]] = []
    _fake_gitleaks_only(monkeypatch, calls, dir_exit=1)
    outcome = ss.scan_staged_secrets(repo, config, base_branch="main")
    assert outcome is not None and outcome.blocked
    assert "scan dir" in outcome.blocked


def test_scan_unknown_base_branch_is_fail_closed(tmp_path, monkeypatch):
    config = _publish_config(tmp_path)
    config.secret_scan_enabled = True
    repo = _init_repo(tmp_path / "repo")
    calls: list[list[str]] = []
    _fake_gitleaks_only(monkeypatch, calls)
    outcome = ss.scan_staged_secrets(repo, config, base_branch="branche-inexistante")
    assert outcome is not None and outcome.blocked
    assert "périmètre du push incalculable" in outcome.blocked


def test_dir_scan_command_never_trusts_the_repo(tmp_path):
    cmd = ss.dir_scan_command(Path("/work-dir-tmp"), Path("/work-dir-tmp/blobs"))
    assert cmd[1] == "dir" and "--staged" not in cmd
    assert cmd[cmd.index("--config") + 1] == "/work-dir-tmp/gitleaks.toml"
    assert "--gitleaks-ignore-path" not in cmd   # l'extraction est contrôlée par le pipeline


# ---------------------------------------------------------------------------
# 5. status::to_test posé APRÈS la publication
# ---------------------------------------------------------------------------

def _task_result(row: int, repos: list[str], success: bool = True) -> dict:
    return {"row_number": row, "success": success, "repos": repos}


def _repo_result(repo: str, status: str, mr_url: str | None = None) -> dict:
    return {"repo_name": repo, "status": status, "mr_url": mr_url, "fix_attempts": 0, "modified_tests": []}


def test_to_test_candidates_requires_every_repo_published():
    task_results = [_task_result(1, ["todo-backend", "todo-frontend"]),
                    _task_result(2, ["todo-backend"], success=False)]
    repo_results = [
        _repo_result("todo-backend", "mr_created", "https://gitlab.example/x/-/mrs/1"),
        _repo_result("todo-frontend", "mr_created", "https://gitlab.example/x/-/mrs/2"),
    ]
    candidats = _to_test_candidates(task_results, repo_results)
    assert [(row, lignes) for row, lignes in candidats] == [
        (1, ["- `todo-backend` : MR — https://gitlab.example/x/-/mrs/1",
             "- `todo-frontend` : MR — https://gitlab.example/x/-/mrs/2"]),
    ]
    # un repo en échec interdit le label
    repo_results[1]["status"] = "tests_failed"
    assert _to_test_candidates(task_results, repo_results) == []
    # un repo ABSENT des résultats interdit le label (échec fermé)
    repo_results[1]["status"] = "mr_created"
    assert _to_test_candidates(task_results, [repo_results[0]]) == []
    # no_changes et delivered_local sont des états terminaux valides
    repo_results[1]["status"] = "no_changes"
    repo_results[0]["status"] = "delivered_local"
    repo_results[0]["mr_url"] = None
    candidats = _to_test_candidates(task_results, repo_results)
    assert candidats[0][0] == 1 and "livraison locale" in candidats[0][1][0]


class _FakeGitLabToTest:
    def __init__(self):
        self.statuses: list[tuple] = []
        self.notes: list[tuple] = []

    def set_status_confirmed(self, project, iid, add_label, remove_labels, expected_text_fingerprint=None):
        self.statuses.append((iid, add_label, list(remove_labels)))

    def post_note(self, project, iid, body):
        self.notes.append((iid, body))

    def statuses_of(self, iid):
        return [s[1] for s in self.statuses if s[0] == iid]


class _FakeTelegramToTest:
    suppressed_count = 0

    def __init__(self):
        self.messages: list[str] = []

    def send_message(self, chat_id, text, **kwargs):
        self.messages.append(text)
        return True


def test_confirm_to_test_after_publish_sets_label_note_and_phase(tmp_path):
    config = _publish_config(tmp_path)
    gitlab, telegram = _FakeGitLabToTest(), _FakeTelegramToTest()
    task_results = [_task_result(7, ["todo-backend"]), _task_result(8, ["todo-frontend"], success=False)]
    repo_results = [_repo_result("todo-backend", "mr_created", "https://gitlab.example/x/-/mrs/3")]
    confirms = _confirm_to_test_after_publish(config, gitlab, telegram, task_results, repo_results)
    assert confirms == 1
    assert gitlab.statuses_of(7) == ["status::to_test"]
    assert gitlab.statuses_of(8) == []
    note = next(body for iid, body in gitlab.notes if iid == 7)
    assert "Publication terminée" in note and "https://gitlab.example/x/-/mrs/3" in note


def test_confirm_to_test_failure_is_soft_and_notified(tmp_path):
    config = _publish_config(tmp_path)
    gitlab, telegram = _FakeGitLabToTest(), _FakeTelegramToTest()

    def boom(*a, **k):
        raise RuntimeError("GitLab indisponible")

    gitlab.set_status_confirmed = boom
    task_results = [_task_result(7, ["todo-backend"])]
    repo_results = [_repo_result("todo-backend", "mr_created", "https://gitlab.example/x/-/mrs/3")]
    confirms = _confirm_to_test_after_publish(config, gitlab, telegram, task_results, repo_results)
    assert confirms == 0
    assert any("to_test non confirmé" in m for m in telegram.messages)


# ---------------------------------------------------------------------------
# 6. Permissions agent : les contournements sont refusés
# ---------------------------------------------------------------------------

def test_bypass_invocations_of_git_write_are_denied():
    from opencode_pipeline.agent_permissions import decide, effective_bash_rules
    rules = effective_bash_rules({})
    for cmd in (
        "/usr/bin/git push origin main",
        "/usr/local/bin/git commit -m x",
        "bash -c 'git push origin main'",
        'sh -c "git commit -m sabotage"',
        "env git push origin main",
        "xargs git push origin main",
        "git -C /tmp/repo push origin main",
        "git --git-dir=/tmp/repo/.git push origin main",
        "echo x && git push origin main",
        "/usr/bin/git commit-tree HEAD",
        "sudo /usr/bin/git push origin main",
    ):
        assert decide(rules, cmd) == "deny", cmd
    for cmd in ("git status", "git diff", "git log --oneline"):
        assert decide(rules, cmd) == "allow", cmd


def test_probe_commands_cover_the_bypasses():
    from opencode_pipeline.agent_permissions import (
        check_rules,
        effective_bash_rules,
        probe_commands,
    )
    commandes = probe_commands({})
    for motif in ("/usr/bin/git push origin main", "bash -c 'git push origin main'",
                  "env git push origin main", "git -C /tmp/repo push origin main"):
        assert any(cmd == motif for cmd, _ in commandes), motif
    assert check_rules(effective_bash_rules({})) == []


def test_git_write_allowed_lifts_the_whole_git_write_barrier():
    """AGENT_ALLOW_GIT_WRITE=true lève la barrière git-write dans TOUTES ses
    formes (invocations directes ET indirections) — choix explicite de
    l'opérateur, tracé ; le push destructif reste refusé."""
    from opencode_pipeline.agent_permissions import (
        check_rules,
        decide,
        effective_bash_rules,
    )
    environ = {"AGENT_ALLOW_GIT_WRITE": "true"}
    rules = effective_bash_rules(environ)
    for cmd in ("git push origin main", "git commit -m x",
                "/usr/bin/git push origin main", "bash -c 'git push origin main'"):
        assert decide(rules, cmd) == "allow", cmd
    assert decide(rules, "git push --force origin main") == "deny"   # toujours refusé
    assert decide(rules, "git status") == "allow"
    assert check_rules(rules, environ) == []   # sondes cohérentes avec la bascule


# ---------------------------------------------------------------------------
# 7. Fil d'exécution complet : reprise avec commits non publiés → push + MR + to_test
# ---------------------------------------------------------------------------

class _FakeGitLabFlow:
    def __init__(self, issues):
        self.issues = issues
        self.statuses: list[tuple] = []
        self.notes: list[tuple] = []
        self.mrs: list[dict] = []

    def list_todo_issues(self, project):
        return self.issues

    def get_issue(self, project, iid):
        return None

    def list_issues_by_label(self, project, label, updated_before=None):
        return []

    def list_label_events(self, project, iid):
        return []

    def list_system_notes(self, project, iid):
        return []

    def current_username(self):
        return "pipeline-bot"

    def set_status(self, project, iid, add_label, remove_labels):
        self.statuses.append((iid, add_label, list(remove_labels)))

    def set_status_confirmed(self, project, iid, add_label, remove_labels, expected_text_fingerprint=None):
        self.set_status(project, iid, add_label, remove_labels)

    def post_note(self, project, iid, body):
        self.notes.append((iid, body))

    def create_merge_request(self, project, source_branch, target_branch, title, description, draft):
        mr = {"web_url": f"https://gitlab.example/{project}/-/merge_requests/{len(self.mrs) + 1}"}
        self.mrs.append(mr)
        return mr

    def statuses_of(self, iid):
        return [s[1] for s in self.statuses if s[0] == iid]


def test_resume_with_unpublished_commits_goes_to_push_mr_and_to_test(tmp_path, sample_issue, monkeypatch):
    """P1-5 + P1-4 bout en bout : run interrompu après le commit → la reprise ne
    s'arrête plus en no_changes ; le push part, la MR est ouverte et status::to_test
    est posé APRÈS la publication (avec la note de publication)."""
    config = _publish_config(tmp_path)
    repo = config.data_dir / "todo-backend"
    _init_repo(repo)
    # --resume sans historique : nom de branche DÉTERMINISTE par issue (lot 32)
    _git(repo, "checkout", "-q", "-b", "feat_resume_issue9")
    (repo / "travail.txt").write_text("travail commité avant l'interruption\n")
    _stage_all(repo)
    _git(repo, "commit", "-q", "-m", "Auto: travail interrompu")
    # HEAD reste sur feat_resume_issue9, arbre de travail PROPRE, commits non poussés.

    gitlab, telegram = _FakeGitLabFlow([sample_issue]), _FakeTelegramToTest()
    commits_pushes: list[list[str]] = []

    def fake_commit_and_push(repo_dir, branch, message, *args, **kwargs):
        commits_pushes.append([branch, message])
        return CmdResult(0, "[push simulé]", "")

    scans: list[dict] = []

    def fake_scan(repo_dir, cfg, **kwargs):
        scans.append(kwargs)
        return None

    with patch("opencode_pipeline.pipeline.GitLabClient", return_value=gitlab), \
         patch("opencode_pipeline.pipeline.TelegramClient", return_value=telegram), \
         patch("opencode_pipeline.pipeline.generate_local_branch_name", return_value="feat_genere_xyz"), \
         patch("opencode_pipeline.pipeline.create_or_checkout_branch", return_value=OK), \
         patch("opencode_pipeline.pipeline.run_task", return_value=(0, "ok")), \
         patch("opencode_pipeline.pipeline._test_with_autocorrect",
               return_value=AutocorrectOutcome(OK, 0)), \
         patch("opencode_pipeline.pipeline.has_changes", return_value=False), \
         patch("opencode_pipeline.pipeline.excluded_untracked_files", return_value=[]), \
         patch("opencode_pipeline.pipeline.scan_repo", return_value=None), \
         patch("opencode_pipeline.pipeline.scan_staged_secrets", side_effect=fake_scan), \
         patch("opencode_pipeline.pipeline.run_ecc_checks", return_value=None), \
         patch("opencode_pipeline.pipeline.commit_and_push", side_effect=fake_commit_and_push):
        outcome = pipeline.run_pipeline(config, target_issue=9, resume=True)

    assert outcome["outcome"] == "completed"
    status_repo = next(r for r in outcome["repo_results"] if r["repo_name"] == "todo-backend")
    assert status_repo["status"] == "mr_created"   # et non plus no_changes
    # le push part sur la branche de reprise (message = description de l'issue,
    # comme pour tout commit pipeline — le commit existant n'est pas recréé)
    assert commits_pushes == [["feat_resume_issue9", "Ajouter un endpoint ping"]]
    assert len(gitlab.mrs) == 1
    # le scan étendu reçoit la branche de base (les commits du run sont couverts)
    assert scans and scans[0].get("base_branch") == "main"
    # P1-4 : to_test posé APRÈS la publication, avec la note de publication
    assert gitlab.statuses_of(9) == ["status::in_progress", "status::to_test"]
    note = next(body for iid, body in gitlab.notes if iid == 9 and "Publication terminée" in body)
    assert "merge_requests/1" in note


def test_no_changes_without_branch_commits_stays_no_changes(tmp_path, sample_issue, monkeypatch):
    """Non-régression : une tâche qui n'a rien produit (aucun commit, dépôt propre)
    reste en no_changes — le flux ne pousse pas pour rien."""
    config = _publish_config(tmp_path)
    repo = config.data_dir / "todo-backend"
    _init_repo(repo)   # propre, branche main, aucun commit de travail
    gitlab, telegram = _FakeGitLabFlow([sample_issue]), _FakeTelegramToTest()
    pushes: list = []

    with patch("opencode_pipeline.pipeline.GitLabClient", return_value=gitlab), \
         patch("opencode_pipeline.pipeline.TelegramClient", return_value=telegram), \
         patch("opencode_pipeline.pipeline.generate_local_branch_name", return_value="feat_genere_xyz"), \
         patch("opencode_pipeline.pipeline.create_or_checkout_branch", return_value=OK), \
         patch("opencode_pipeline.pipeline.run_task", return_value=(0, "ok")), \
         patch("opencode_pipeline.pipeline._test_with_autocorrect",
               return_value=AutocorrectOutcome(OK, 0)), \
         patch("opencode_pipeline.pipeline.has_changes", return_value=False), \
         patch("opencode_pipeline.pipeline.excluded_untracked_files", return_value=[]), \
         patch("opencode_pipeline.pipeline.scan_repo", return_value=None), \
         patch("opencode_pipeline.pipeline.commit_and_push",
               side_effect=lambda *a, **k: pushes.append(a) or CmdResult(0, "", "")):
        outcome = pipeline.run_pipeline(config, target_issue=9)

    status_repo = next(r for r in outcome["repo_results"] if r["repo_name"] == "todo-backend")
    assert status_repo["status"] == "no_changes"
    assert pushes == []   # ni commit ni push
    assert gitlab.mrs == []
    # la tâche « sans changement » reste un succès terminal → to_test (note sans MR)
    assert gitlab.statuses_of(9) == ["status::in_progress", "status::to_test"]
