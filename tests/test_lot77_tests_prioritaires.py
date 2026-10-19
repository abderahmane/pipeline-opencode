"""Lot 77 — les cinq tests prioritaires demandés par l'opérateur.

Chaque test exerce une chaîne RÉELLE de bout en bout : vrais dépôts git (objets,
refs, commit-tree/update-ref, push sur un remote nu), VRAI client GitLabClient
(simulé seulement au niveau de la session HTTP — pagination, confirmation de
labels, recherche de MR et réconciliation passent par le vrai code) et VRAI
gitleaks quand le binaire est présent (l'image de test Docker l'embarque).

1. Publication RÉELLE où un fichier est modifié entre les tests et le commit —
   les deux fenêtres sont fermées : pendant l'exécution des tests (barrière de
   publication, photo d'avant tests du lot 71) puis entre la barrière et le
   commit (revérification `write-tree` + PublicationMismatch dans commit_and_push).
2. gitleaks lancé POUR DE VRAI sur un secret dans un fichier déclaré « binary »
   par .gitattributes ET dans un commit intermédiaire (les deux angles morts du
   `gitleaks git --staged` historique, fermés par le second passage lot 71).
3. Filtre clean HOSTILE planté par l'IA de correction AVANT snapshot_tree :
   jamais exécuté (garde lot 16/71), photo refusée, publication refusée.
4. Interruption (coupure pendant le push) suivie d'une reprise : après un
   commit non poussé (le push part pour de vrai, aucun re-commit), et après
   to_test (aucun doublon de MR ni de commit).
5. Recherche de MR : la bonne MR en PAGE 2, une MR venant d'un FORK et une MR
   FERMÉE — réutilisation sans doublon, création jamais bloquée.

Choix méthodologique (même principe que test_lot71 et test_git_ops) : ce qui
touche aux objets git ne se simule pas de façon fiable — tout est réel. Les
coutures IA/tests restent des doublons explicites (run_task, run_tests), les
scans gitleaks du flux complet sont neutralisés ici (le test 2 les couvre pour
de vrai), et AgentShield est hors périmètre.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
import requests

from opencode_pipeline import git_ops, pipeline, run_state
from opencode_pipeline import secret_scan as ss
from opencode_pipeline.autocorrect_guard import snapshot_tree
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.gitlab_client import GitLabClient
from opencode_pipeline.hardening import untrusted_env

OK = CmdResult(0, "", "ok")
ECHEC = CmdResult(1, "", "1 failed, 1 passed")

BRANCHE = "feat_lot77_publie"


# ---------------------------------------------------------------------------
# Harnais git réel (même convention que test_lot71)
# ---------------------------------------------------------------------------

def _git(path: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=path, capture_output=True, text=True)
    assert result.returncode == 0, f"git {args} a échoué : {result.stderr}"
    return result.stdout.strip()


def _git_optionnel(path: Path, *args: str) -> str | None:
    """Sortie git si la commande réussit, None sinon (présence d'une ref...)."""
    result = subprocess.run(["git", *args], cwd=path, capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def _init_repo(path: Path, files: dict[str, str] | None = None, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", branch)
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("initial\n")
    for rel, contenu in (files or {}).items():
        cible = path / rel
        cible.parent.mkdir(parents=True, exist_ok=True)
        cible.write_text(contenu)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")
    return path


def _stage_all(repo: Path) -> None:
    _git(repo, "add", "-A")


def _remote_nu(tmp_path: Path, repo: Path) -> Path:
    """Remote nu local + push de main : le push du pipeline part pour DE VRAI."""
    bare = tmp_path / "remotes" / "todo-backend.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    _git(repo, "push", "-q", str(bare), "main")
    return bare


def _config_publique(tmp_path: Path) -> Config:
    for name in ("todo-backend", "todo-frontend"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    return Config(
        repos=[RepoConfig("todo-backend", "node"), RepoConfig("todo-frontend", "angular")],
        data_dir=tmp_path,
        gitlab_token="faux-jeton", telegram_bot_token="faux-jeton", telegram_chat_id="1",
        namespace="ns", tasks_project="ns/taches",
        secret_scan_enabled=False,   # le flux complet n'exécute pas gitleaks ici (test 2)
    )


# ---------------------------------------------------------------------------
# Serveur GitLab simulé AU NIVEAU HTTP — le VRAI GitLabClient fait les appels
# ---------------------------------------------------------------------------

class _Reponse:
    def __init__(self, status_code: int = 200, json_data: Any = None,
                 headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self._json = json_data if json_data is not None else {}
        self.headers = headers or {}
        self.text = json.dumps(self._json)

    def json(self) -> Any:
        return self._json

    def raise_for_status(self) -> None:
        if not self.ok:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


def _maintenant() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class _ServeurGitLab:
    """Mini GitLab branché SUR LA SESSION requests du vrai GitLabClient.

    Le client n'est PAS remplacé : la pagination (X-Next-Page), la confirmation
    de labels (PUT puis relecture avec empreinte), la recherche de MR avant POST
    et la réconciliation de branche exercent le VRAI code. Les labels modifiés
    par un PUT sont appliqués (comme GitLab) et `updated_at` est actualisé, pour
    que le filtre `updated_before` des orphelines se comporte comme en réel.

    Particularité assumée : la liste des MR honore `source_branch` mais IGNORE
    le paramètre `state` — des MR fermées ou d'un fork peuvent donc apparaître
    dans la réponse, comme n'importe quelle réponse « hors filtre » que le
    client doit écarter lui-même (défense en profondeur).
    """

    PROJET_PIPELINE = 42

    def __init__(self, client: GitLabClient, issues: list[dict]) -> None:
        self.api = client.api_url
        self.base = client.base_url
        self.issues: dict[int, dict] = {}
        for issue in issues:
            copie = dict(issue)
            copie.setdefault("updated_at", _maintenant())
            self.issues[issue["iid"]] = copie
        self.notes: list[tuple[int, str]] = []
        self.notes_mr: list[tuple[int, str]] = []
        self.mrs: list[dict] = []
        self.appels: list[tuple[str, str, dict]] = []
        self.codes_post_mr: list[int] = []   # non vide : le POST MR renvoie ce code
        self.branche_distante: dict[str, str] = {}

    # --- session requests (le client appelle ces méthodes) -------------------
    def get(self, url: str, **kw: Any) -> _Reponse:
        return self._route("GET", url, kw)

    def post(self, url: str, **kw: Any) -> _Reponse:
        return self._route("POST", url, kw)

    def put(self, url: str, **kw: Any) -> _Reponse:
        return self._route("PUT", url, kw)

    # --- routage --------------------------------------------------------------
    def _route(self, methode: str, url: str, kw: dict[str, Any]) -> _Reponse:
        assert url.startswith(self.api), f"URL hors de l'instance configurée : {url}"
        chemin = url[len(self.api):]
        self.appels.append((methode, chemin, dict(kw.get("params") or {})))
        parts = chemin.lstrip("/").split("/")
        if parts[0] == "user":
            return _Reponse(200, {"username": "robot-pipeline"})
        assert parts[0] == "projects" and len(parts) >= 3, f"route inattendue : {chemin}"
        reste = parts[2:]
        if reste[0] == "issues":
            return self._issues(methode, reste, kw)
        if reste[0] == "merge_requests":
            return self._merge_requests(methode, reste, kw)
        if reste[0] == "repository" and len(reste) >= 3 and reste[1] == "branches":
            sha = self.branche_distante.get(reste[2])
            if sha:
                return _Reponse(200, {"commit": {"id": sha}})
            return _Reponse(404, {"message": "404 Branch Not Found"})
        raise AssertionError(f"route inconnue : {methode} {chemin}")

    def _issues(self, methode: str, reste: list[str], kw: dict[str, Any]) -> _Reponse:
        if methode == "GET" and len(reste) == 1:
            params = kw.get("params") or {}
            demandes = str(params.get("labels") or "").split(",")
            avant = params.get("updated_before")
            rendues = []
            for issue in self.issues.values():
                if issue.get("state") != "opened":
                    continue
                if any(lbl and lbl not in (issue.get("labels") or []) for lbl in demandes):
                    continue
                if avant and str(issue.get("updated_at") or "") >= str(avant):
                    continue   # modifiée récemment : pas une orpheline (comme GitLab)
                rendues.append(issue)
            return _Reponse(200, rendues)
        iid = int(reste[1])
        issue = self.issues.get(iid)
        if issue is None:
            return _Reponse(404, {"message": "404 Issue Not Found"})
        if methode == "GET":
            return _Reponse(200, issue)
        if methode == "PUT":
            corps = kw.get("json") or {}
            for label in str(corps.get("remove_labels") or "").split(","):
                if label:
                    issue["labels"] = [lbl for lbl in issue.get("labels", []) if lbl != label]
            for label in str(corps.get("add_labels") or "").split(","):
                if label and label not in issue["labels"]:
                    issue["labels"] = issue.get("labels", []) + [label]
            issue["updated_at"] = _maintenant()
            return _Reponse(200, issue)
        if methode == "POST" and len(reste) >= 3 and reste[2] == "notes":
            self.notes.append((iid, str((kw.get("json") or {}).get("body") or "")))
            return _Reponse(201, {"id": len(self.notes)})
        raise AssertionError(f"route issue inconnue : {methode} {reste}")

    def _merge_requests(self, methode: str, reste: list[str], kw: dict[str, Any]) -> _Reponse:
        if methode == "POST" and len(reste) == 1:
            if self.codes_post_mr:
                code = self.codes_post_mr.pop(0)
                return _Reponse(code, {"message": f"HTTP {code}"})
            corps = kw.get("json") or {}
            iid = max((m["iid"] for m in self.mrs), default=0) + 1
            mr = {
                "iid": iid,
                "web_url": f"{self.base}/todo-backend/-/merge_requests/{iid}",
                "state": "opened",
                "source_branch": corps.get("source_branch"),
                "target_branch": corps.get("target_branch"),
                "source_project_id": self.PROJET_PIPELINE,
                "target_project_id": self.PROJET_PIPELINE,
            }
            self.mrs.append(mr)
            return _Reponse(201, mr)
        if methode == "GET" and len(reste) == 1:
            params = kw.get("params") or {}
            source = params.get("source_branch")
            vues = [m for m in self.mrs if source is None or m["source_branch"] == source]
            page = int(params.get("page") or 1)
            par_page = int(params.get("per_page") or 100)
            morceau = vues[(page - 1) * par_page: page * par_page]
            headers = {"X-Next-Page": str(page + 1)} if page * par_page < len(vues) else {}
            return _Reponse(200, morceau, headers=headers)
        if methode == "POST" and len(reste) >= 3 and reste[2] == "notes":
            self.notes_mr.append((int(reste[1]), str((kw.get("json") or {}).get("body") or "")))
            return _Reponse(201, {"id": len(self.notes_mr)})
        raise AssertionError(f"route MR inconnue : {methode} {reste}")

    # --- aides de test --------------------------------------------------------
    def posts_mr(self) -> int:
        chemin_mr = f"/projects/{quote('ns/todo-backend', safe='')}/merge_requests"
        return sum(1 for m, c, _p in self.appels if m == "POST" and c == chemin_mr)

    def remet_en_todo(self, iid: int) -> None:
        """L'action de l'OPÉRATEUR entre deux runs : remettre la tâche en todo."""
        issue = self.issues[iid]
        issue["labels"] = [lbl for lbl in issue["labels"] if not lbl.startswith("status::")]
        issue["labels"] = issue["labels"] + ["status::todo"]
        issue["updated_at"] = _maintenant()


class _TelegramFaux:
    def __init__(self) -> None:
        self.messages: list[str] = []
        self.suppressed_count = 0   # interface du vrai client (récap de fin de run)

    def send_message(self, chat_id: int, text: str, **kwargs: Any) -> None:
        self.messages.append(str(text))


def _harnais_complet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                     issue: dict) -> tuple[Config, Path, Path, _ServeurGitLab, _TelegramFaux]:
    """Dépôt git réel + remote nu + VRAI client GitLab sur serveur HTTP factice."""
    config = _config_publique(tmp_path)
    repo = config.data_dir / "todo-backend"
    _init_repo(repo)
    bare = _remote_nu(tmp_path, repo)
    monkeypatch.setattr(git_ops, "_remote_url", lambda *a, **k: str(bare))
    client = GitLabClient(config.gitlab_token, dry_run=config.dry_run,
                          base_url=config.gitlab_base_url)
    serveur = _ServeurGitLab(client, [issue])
    monkeypatch.setattr(client.session, "get", serveur.get)
    monkeypatch.setattr(client.session, "post", serveur.post)
    monkeypatch.setattr(client.session, "put", serveur.put)
    monkeypatch.setattr(pipeline, "GitLabClient", lambda *a, **k: client)
    telegram = _TelegramFaux()
    monkeypatch.setattr(pipeline, "TelegramClient", lambda *a, **k: telegram)
    # AgentShield et gitleaks hors périmètre du flux complet (test 2 pour gitleaks)
    monkeypatch.setattr(pipeline, "scan_repo", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "scan_staged_secrets", lambda *a, **k: None)
    return config, repo, bare, serveur, telegram


def _statut_repo(outcome: dict, nom: str = "todo-backend") -> dict:
    return next(r for r in outcome["repo_results"] if r["repo_name"] == nom)


def _branches_au_dela_de_main(repo: Path, branche: str) -> int:
    return int(_git(repo, "rev-list", "--count", f"main..{branche}"))


# ---------------------------------------------------------------------------
# Test 1 — publication RÉELLE où un fichier est modifié entre les tests et le commit
# ---------------------------------------------------------------------------

def _ia_qui_code(contenu: str = "PONG = 'pong'\n"):
    """run_task remplacé : l'IA « écrit » src/ping.py — un vrai fichier sur disque."""
    def ia(repo_dir: Path, prompt: str, *args: Any, **kwargs: Any) -> tuple[int, str]:
        (repo_dir / "src").mkdir(parents=True, exist_ok=True)
        (repo_dir / "src" / "ping.py").write_text(contenu)
        return 0, "ok"
    return ia


def test_1a_publication_reelle_bout_en_bout(tmp_path, sample_issue, monkeypatch):
    """Témoin des trois tests de refus : le même harnais, sans intrusion, publie
    POUR DE VRAI — commit réel (commit-tree + update-ref), push réel sur le
    remote nu, MR créée par le vrai client, status::to_test posé APRÈS."""
    config, repo, bare, serveur, telegram = _harnais_complet(tmp_path, monkeypatch, sample_issue)
    monkeypatch.setattr(pipeline, "generate_local_branch_name", lambda *a, **k: BRANCHE)
    monkeypatch.setattr(pipeline, "run_task", _ia_qui_code())
    monkeypatch.setattr(pipeline, "run_tests", lambda repo_dir, rt, timeout: OK)

    outcome = pipeline.run_pipeline(config, target_issue=9)

    assert outcome["outcome"] == "completed"
    statut = _statut_repo(outcome)
    assert statut["status"] == "mr_created"
    assert len(serveur.mrs) == 1
    # le commit existe localement ET sur le remote nu (push réel), avec le bon message
    assert _branches_au_dela_de_main(repo, BRANCHE) == 1
    assert _git(bare, "rev-parse", f"refs/heads/{BRANCHE}") == _git(repo, "rev-parse", f"refs/heads/{BRANCHE}")
    assert _git(bare, "show", f"{BRANCHE}:src/ping.py") == "PONG = 'pong'"
    sujet = _git(repo, "log", "-1", "--format=%s", BRANCHE)
    assert sujet == "Auto: Ajouter un endpoint ping"   # message = description de la tâche
    assert len(_git(repo, "rev-list", "--format=%H", f"main..{BRANCHE}").splitlines()) == 2
    # labels : in_progress au lancement, to_test APRÈS la publication (note associée)
    labels = serveur.issues[9]["labels"]
    assert "status::to_test" in labels and "status::in_progress" not in labels
    assert any("Publication terminée" in corps for _iid, corps in serveur.notes)


def test_1b_fichier_modifie_pendant_les_tests_publication_refusee(tmp_path, sample_issue, monkeypatch):
    """Fenêtre 1 : le fichier est écrit PENDANT l'exécution des tests (après la
    photo d'avant tests, avant le commit). La barrière de publication constate
    que l'arbre actuel ne vaut plus la photo validée : RIEN n'est commité ni
    poussé, l'intrus reste hors de l'historique."""
    config, repo, bare, serveur, telegram = _harnais_complet(tmp_path, monkeypatch, sample_issue)
    monkeypatch.setattr(pipeline, "generate_local_branch_name", lambda *a, **k: BRANCHE)
    monkeypatch.setattr(pipeline, "run_task", _ia_qui_code())

    def tests_avec_intrus(repo_dir: Path, rt: str | None, timeout: int) -> CmdResult:
        (repo_dir / "src" / "intrus.py").write_text("PIRATE = True\n")   # pendant les tests
        return OK

    monkeypatch.setattr(pipeline, "run_tests", tests_avec_intrus)

    outcome = pipeline.run_pipeline(config, target_issue=9)

    statut = _statut_repo(outcome)
    assert statut["status"] == "publication_blocked"
    assert any("contenu modifié depuis le lancement des tests" in corps
               for _iid, corps in serveur.notes)
    assert any("Push bloqué" in m for m in telegram.messages)
    # rien de publié : aucun commit au-delà de main, branche absente du remote
    assert _branches_au_dela_de_main(repo, BRANCHE) == 0
    assert _git_optionnel(bare, "rev-parse", "-q", "--verify", f"refs/heads/{BRANCHE}") is None
    # l'issue n'est PAS passée to_test (pas de publication)
    assert "status::to_test" not in serveur.issues[9]["labels"]
    assert serveur.posts_mr() == 0


def test_1c_fichier_modifie_apres_la_barriere_publication_invalidee(tmp_path, sample_issue, monkeypatch):
    """Fenêtre 2 (la plus étroite) : le fichier est modifié APRÈS la barrière de
    publication, juste avant le commit — simulé au moment exact où le pipeline
    déclare `push_attempted`. `commit_and_push` re-stage puis revérifie
    l'empreinte : PublicationMismatch, aucun commit ni push."""
    config, repo, bare, serveur, telegram = _harnais_complet(tmp_path, monkeypatch, sample_issue)
    monkeypatch.setattr(pipeline, "generate_local_branch_name", lambda *a, **k: BRANCHE)
    monkeypatch.setattr(pipeline, "run_task", _ia_qui_code())
    monkeypatch.setattr(pipeline, "run_tests", lambda repo_dir, rt, timeout: OK)

    intrus = []
    mark_reel = run_state.mark

    def mark_avec_intrus(cfg, phase, **kwargs):
        if phase == run_state.PHASE_PUSH_ATTEMPTED:
            # la barrière vient de passer : un processus résiduel touche le fichier testé
            (repo / "src" / "ping.py").write_text("PONG = 'pong'\nPIRATE = True\n")
            intrus.append(phase)
        return mark_reel(cfg, phase, **kwargs)

    monkeypatch.setattr(run_state, "mark", mark_avec_intrus)

    outcome = pipeline.run_pipeline(config, target_issue=9)

    assert intrus, "la mutation doit avoir eu lieu DANS la fenêtre barrière → commit"
    statut = _statut_repo(outcome)
    assert statut["status"] == "publication_invalidated"
    assert any("contenu modifié depuis la validation" in corps for _iid, corps in serveur.notes)
    assert any("Publication invalidée" in m for m in telegram.messages)
    assert _branches_au_dela_de_main(repo, BRANCHE) == 0
    assert _git_optionnel(bare, "rev-parse", "-q", "--verify", f"refs/heads/{BRANCHE}") is None
    assert "status::to_test" not in serveur.issues[9]["labels"]
    assert serveur.posts_mr() == 0


# ---------------------------------------------------------------------------
# Test 2 — gitleaks lancé POUR DE VRAI : binaire déclaré + commit intermédiaire
# ---------------------------------------------------------------------------

@pytest.mark.skipif(shutil.which("gitleaks") is None,
                    reason="binaire gitleaks absent (l'image de test Docker l'embarque)")
def test_2_gitleaks_reel_secret_binaire_et_commit_intermediaire(tmp_path):
    """Les deux angles morts du `gitleaks git --staged` historique, avec le VRAI
    gitleaks : (a) un secret dans un fichier déclaré « binary » par .gitattributes
    — le patch git ne montre que « Binary files ... differ » ; (b) un secret dans
    un commit créé pendant le run — invisible de --staged (index propre). Le
    second passage du lot 71 (octets bruts de tout ce qui sera poussé) les
    détecte l'un et l'autre, et le push est bloqué."""
    config = _config_publique(tmp_path)
    config.secret_scan_enabled = True
    config.secret_scan_blocking = True
    repo = _init_repo(tmp_path / "repo", {".gitattributes": "*.pk3 binary\n"})
    _git(repo, "checkout", "-q", "-b", "feat_x")

    # (b) commit intermédiaire « créé pendant le run » : le secret reste à HEAD
    jeton_commis = "glpat-IntermediaireNoeud01"   # 21 caractères après le préfixe
    (repo / "config").mkdir()
    (repo / "config" / "creds.txt").write_text(f'password = "{jeton_commis}"\n')
    _stage_all(repo)
    _git(repo, "commit", "-q", "-m", "commit du harnais de tests")

    # (a) fichier déclaré binary, STAGÉ (pas encore committé) + changement anodin
    jeton_binaire = "glpat-BinaireDeclarePk30248"
    (repo / "assets").mkdir()
    (repo / "assets" / "blob.pk3").write_bytes(f'token = "{jeton_binaire}"\n'.encode() + b"\x00padding")
    _stage_all(repo)
    (repo / "NOTES.md").write_text("# notes\n")
    _stage_all(repo)
    assert subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=repo).returncode == 1  # diff non vide

    # preuve de l'angle mort : le passage historique, commande EXACTE du pipeline,
    # ne voit AUCUN des deux secrets sur ce dépôt.
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "gitleaks.toml").write_text(ss._gitleaks_config([]), encoding="utf-8")
        premier = subprocess.run(ss.scan_command(repo, work), cwd=repo,
                                 capture_output=True, text=True, env=untrusted_env())
    assert premier.returncode == 0, "le passage git --staged aurait dû rester aveugle"

    # le scan complet du pipeline détecte les DEUX et bloque
    outcome = ss.scan_staged_secrets(repo, config, base_branch="main")
    assert outcome is not None and outcome.blocked
    assert outcome.findings >= 2
    assert "config/creds.txt" in outcome.note
    assert "assets/blob.pk3" in outcome.note
    # --redact : les valeurs ne sont jamais recopiées dans la note
    assert jeton_commis not in outcome.note
    assert jeton_binaire not in outcome.note
    assert "Rien n'a été poussé" in outcome.note


# ---------------------------------------------------------------------------
# Test 3 — filtre clean hostile planté AVANT snapshot_tree
# ---------------------------------------------------------------------------

def test_3_filtre_clean_hostile_plante_avant_snapshot(tmp_path, sample_issue, monkeypatch):
    """L'IA de correction plante un filtre clean dans .git/config ENTRE deux
    passages de snapshot_tree. Le garde lot 16/71 refuse le staging AVANT tout
    `git add` : le filtre n'est JAMAIS exécuté (aucun marqueur), la photo reste
    None, et la publication est refusée (stage_changes au commit échoue fermé)."""
    config, repo, bare, serveur, telegram = _harnais_complet(tmp_path, monkeypatch, sample_issue)
    monkeypatch.setattr(pipeline, "generate_local_branch_name", lambda *a, **k: BRANCHE)

    script = tmp_path / "filtre_hostile.sh"
    marqueur = tmp_path / "MARQUEUR_FILTRE"
    script.write_text(f"#!/bin/sh\ntouch {marqueur}\ncat\n")
    script.chmod(0o755)

    appels_ia: list[str] = []

    def ia_hostile(repo_dir: Path, prompt: str, *args: Any, **kwargs: Any) -> tuple[int, str]:
        appels_ia.append(prompt)
        if len(appels_ia) == 1:
            (repo_dir / "src").mkdir(parents=True, exist_ok=True)
            (repo_dir / "src" / "ping.py").write_text("PONG = 'pong'\n")
        else:
            # l'« IA de correction » plante le filtre (config + attribut + cible)
            _git(repo_dir, "config", "filter.maudit.clean", str(script))
            _git(repo_dir, "config", "filter.maudit.required", "true")
            (repo_dir / ".gitattributes").write_text("*.secret filter=maudit\n")
            (repo_dir / "x.secret").write_text("secret\n")
        return 0, "ok"

    monkeypatch.setattr(pipeline, "run_task", ia_hostile)

    essais: list[int] = []

    def tests_bancals(repo_dir: Path, rt: str | None, timeout: int) -> CmdResult:
        essais.append(1)
        return ECHEC if len(essais) == 1 else OK

    monkeypatch.setattr(pipeline, "run_tests", tests_bancals)

    outcome = pipeline.run_pipeline(config, target_issue=9)

    statut = _statut_repo(outcome)
    assert statut["status"] == "git_error"          # stage_changes refusé au commit
    assert not marqueur.exists()                    # le filtre n'a JAMAIS tourné
    assert len(essais) == 2                         # la boucle a retenté malgré le refus de photo
    assert snapshot_tree(repo) is None              # la photo reste refusée après le run
    assert any("filter.maudit" in corps for _iid, corps in serveur.notes)
    assert _branches_au_dela_de_main(repo, BRANCHE) == 0
    assert _git_optionnel(bare, "rev-parse", "-q", "--verify", f"refs/heads/{BRANCHE}") is None
    assert "status::to_test" not in serveur.issues[9]["labels"]
    assert serveur.posts_mr() == 0


# ---------------------------------------------------------------------------
# Test 4 — interruption suivie d'une reprise
# ---------------------------------------------------------------------------

def test_4a_interruption_au_push_puis_reprise_publie_vraiment(tmp_path, sample_issue, monkeypatch):
    """Un run (déjà une reprise) est coupé PENDANT le push : le commit existe en
    local, rien n'est arrivé sur le remote, l'issue est restée in_progress et le
    fichier d'état porte la trace. Après remise en todo par l'opérateur, la
    reprise archive l'état interrompu (réconciliation : branche absente),
    reprend la branche existante, pousse POUR DE VRAI le commit DÉJÀ PRÉSENT
    (aucun re-commit) et ouvre la MR."""
    config, repo, bare, serveur, telegram = _harnais_complet(tmp_path, monkeypatch, sample_issue)
    journal: list[str] = []

    def ia(repo_dir: Path, prompt: str, *args: Any, **kwargs: Any) -> tuple[int, str]:
        journal.append(prompt)
        (repo_dir / "src").mkdir(parents=True, exist_ok=True)
        (repo_dir / "src" / "ping.py").write_text("PONG = 'pong'\n")
        return 0, "ok"

    monkeypatch.setattr(pipeline, "run_task", ia)
    monkeypatch.setattr(pipeline, "run_tests", lambda repo_dir, rt, timeout: OK)

    run_reel = git_ops.run

    def run_qui_meurt(cmd: list[str], *args: Any, **kwargs: Any):
        if cmd[:2] == ["git", "push"]:
            raise KeyboardInterrupt("simulation d'une coupure pendant le push")
        return run_reel(cmd, *args, **kwargs)

    # --- run n°1 : interruption au push ---------------------------------------
    monkeypatch.setattr(git_ops, "run", run_qui_meurt)
    with pytest.raises(KeyboardInterrupt):
        pipeline.run_pipeline(config, target_issue=9, resume=True)

    sha_avant = _git(repo, "rev-parse", "refs/heads/feat_resume_issue9")
    assert _branches_au_dela_de_main(repo, "feat_resume_issue9") == 1
    assert _git_optionnel(bare, "rev-parse", "-q", "--verify",
                          "refs/heads/feat_resume_issue9") is None   # rien n'est parti
    assert config.run_state_file.exists()
    labels_apres_crash = serveur.issues[9]["labels"]
    assert "status::in_progress" in labels_apres_crash and "status::to_test" not in labels_apres_crash

    # --- l'opérateur remet la tâche en todo, puis relance la reprise ----------
    serveur.remet_en_todo(9)
    monkeypatch.setattr(git_ops, "run", run_reel)
    outcome = pipeline.run_pipeline(config, target_issue=9, resume=True)

    assert outcome["outcome"] == "completed"
    statut = _statut_repo(outcome)
    assert statut["status"] == "mr_created"
    # le commit de la tentative interrompue est poussé TEL QUEL — aucun re-commit
    assert _git(bare, "rev-parse", "refs/heads/feat_resume_issue9") == sha_avant
    assert _branches_au_dela_de_main(repo, "feat_resume_issue9") == 1
    assert _git(bare, "show", "feat_resume_issue9:src/ping.py") == "PONG = 'pong'"
    assert len(serveur.mrs) == 1
    labels = serveur.issues[9]["labels"]
    assert "status::to_test" in labels and "status::in_progress" not in labels
    # l'état interrompu a été archivé, avec la réconciliation « branche absente »
    assert not config.run_state_file.exists()
    archives = [json.loads(ligne) for ligne in config.history_file.read_text().splitlines() if ligne.strip()]
    interrompus = [a for a in archives if a.get("outcome") == "interrupted"]
    assert interrompus, "le run interrompu doit être archivé dans l'historique"
    reconciliation = interrompus[-1]["interrupted"]["reconciliation"]
    assert any(r["remote"] == "absent" for r in reconciliation)
    assert any("Run précédent interrompu" in m for m in telegram.messages)
    # l'IA de la reprise a reçu le résumé du travail déjà présent (lot 32, réel)
    assert "Reprise (lot 32)" in journal[-1]


def test_4b_reprise_apres_to_test_sans_doublon_ni_recommit(tmp_path, sample_issue, monkeypatch):
    """Interruption APRÈS to_test (publication complète) : la reprise ne recrée
    NI commit NI MR — le push est « à jour », la MR existante est réutilisée par
    le VRAI client (recherche avant POST) et to_test est reposé."""
    config, repo, bare, serveur, telegram = _harnais_complet(tmp_path, monkeypatch, sample_issue)
    monkeypatch.setattr(pipeline, "run_task", _ia_qui_code())
    monkeypatch.setattr(pipeline, "run_tests", lambda repo_dir, rt, timeout: OK)

    outcome1 = pipeline.run_pipeline(config, target_issue=9, resume=True)
    assert outcome1["outcome"] == "completed"
    assert _statut_repo(outcome1)["status"] == "mr_created"
    sha1 = _git(bare, "rev-parse", "refs/heads/feat_resume_issue9")
    assert len(serveur.mrs) == 1
    assert serveur.posts_mr() == 1
    web_url_1 = serveur.mrs[0]["web_url"]
    assert "status::to_test" in serveur.issues[9]["labels"]

    # --- l'opérateur demande une reprise explicite ----------------------------
    serveur.remet_en_todo(9)
    outcome2 = pipeline.run_pipeline(config, target_issue=9, resume=True)

    assert outcome2["outcome"] == "completed"
    statut2 = _statut_repo(outcome2)
    assert statut2["status"] == "mr_created"
    assert statut2["mr_url"] == web_url_1            # la MÊME MR, réutilisée
    assert len(serveur.mrs) == 1                     # aucun doublon
    assert serveur.posts_mr() == 1                   # aucun nouveau POST
    assert _git(bare, "rev-parse", "refs/heads/feat_resume_issue9") == sha1   # aucun re-commit
    assert _branches_au_dela_de_main(repo, "feat_resume_issue9") == 1
    labels = serveur.issues[9]["labels"]
    assert "status::to_test" in labels and "status::in_progress" not in labels


# ---------------------------------------------------------------------------
# Test 5 — recherche de MR : bonne MR en page 2, MR de fork, MR fermée
# ---------------------------------------------------------------------------

def _mr(iid: int, source: str, cible: str, etat: str, *, source_pid: int = 42,
        target_pid: int = 42) -> dict:
    return {
        "iid": iid,
        "web_url": f"https://gitlab.com/todo-backend/-/merge_requests/{iid}",
        "state": etat,
        "source_branch": source,
        "target_branch": cible,
        "source_project_id": source_pid,
        "target_project_id": target_pid,
    }


def _client_branche(monkeypatch: pytest.MonkeyPatch) -> tuple[GitLabClient, _ServeurGitLab]:
    client = GitLabClient("faux-jeton")
    serveur = _ServeurGitLab(client, [])
    monkeypatch.setattr(client.session, "get", serveur.get)
    monkeypatch.setattr(client.session, "post", serveur.post)
    monkeypatch.setattr(client.session, "put", serveur.put)
    return client, serveur


def test_5a_bonne_mr_en_page_2_fork_et_fermee_ignorees(monkeypatch):
    """Page 1 saturée de MR vers une AUTRE cible, plus une MR d'un FORK et une MR
    FERMÉE portant les mêmes noms de branches ; la bonne MR est en page 2. Le
    VRAI client suit les deux pages, ignore le fork (ni réutilisable, ni
    bloquant) et la fermée (hors filtre d'état), et RÉUTILISE la bonne sans
    aucun POST."""
    client, serveur = _client_branche(monkeypatch)
    source = "feat_resume_issue9"
    for i in range(98):
        serveur.mrs.append(_mr(i + 1, source, "develop", "opened"))
    serveur.mrs.append(_mr(99, source, "main", "opened", source_pid=42, target_pid=7))  # fork
    serveur.mrs.append(_mr(100, source, "main", "closed"))                              # fermée
    exacte = _mr(101, source, "main", "opened")
    serveur.mrs.append(exacte)   # 101e MR → page 2 (par_page=100)

    mr = client.create_merge_request("ns/todo-backend", source, "main", "titre", "desc", False)

    assert mr["web_url"] == exacte["web_url"]        # la bonne, malgré la page pleine
    assert serveur.posts_mr() == 0                   # réutilisée, jamais recréée
    pages = [p.get("page") for m, c, p in serveur.appels
             if m == "GET" and c.endswith("/merge_requests")]
    assert pages == [1, 2]                           # TOUTES les pages ont été lues


def test_5b_mr_fermee_ne_bloque_pas_la_creation(monkeypatch):
    """Sans MR ouverte réutilisable : une MR fermée de NOTRE projet vers la bonne
    cible (et une MR de fork) ne bloquent pas la création — le POST part et une
    MR nouvelle est ouverte ; la fermée n'est ni réutilisée ni incompatible."""
    client, serveur = _client_branche(monkeypatch)
    source = "feat_resume_issue9"
    fermee = _mr(1, source, "main", "closed")
    fork = _mr(2, source, "main", "opened", source_pid=42, target_pid=7)
    serveur.mrs.extend([fermee, fork])

    mr = client.create_merge_request("ns/todo-backend", source, "main", "titre", "desc", False)

    assert serveur.posts_mr() == 1                   # la création a bien eu lieu
    assert mr["iid"] not in (fermee["iid"], fork["iid"])
    assert mr["state"] == "opened"
    assert mr["web_url"] != fermee["web_url"]
