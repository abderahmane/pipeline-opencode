"""Lot 78 — le cycle « après status::error », verrouillé par des tests réels.

Le mot de l'opérateur (« après status::error ») prolonge le test 4 du lot 77 :
que se passe-t-il QUAND une tâche finit — ou repart — du statut `status::error` ?
Cinq scénarios, tous sur VRAI git (dépôt, branche, commit-tree/update-ref, push
sur un remote nu) et VRAI client `GitLabClient` (le serveur GitLab n'est simulé
qu'au niveau de la session HTTP — labels réellement appliqués, `updated_at`
actualisé, filtre `updated_before` honoré) :

1. Une issue laissée en `status::error` par un run précédent n'est JAMAIS
   relancée par un run normal (contrat README : « une issue en status::error
   n'est jamais relancée automatiquement ») — ni sélectionnée, ni notée, ni
   passée à l'IA, pendant qu'une autre issue `status::todo` du même run est
   traitée et publiée normalement (témoin).
2. Interruption PENDANT le push, puis run suivant : l'orpheline
   `status::in_progress` périmée passe en `status::error` (« Run précédent
   interrompu », note + Telegram) et n'est PAS relancée pour autant ; le run
   d'après ne la touche plus (aucune note ni notification en double). Note :
   une coupure PENDANT l'appel IA suit une autre voie, volontaire — le pipeline
   remet LUI-MÊME la tâche en `status::todo` (reprise au prochain run), elle ne
   devient jamais une orpheline ; le scénario « orpheline » ne couvre que la
   fenêtre publication (in_progress sans issue terminale).
3. Orpheline RÉCENTE (modifiée depuis moins de LOCK_STALE_MINUTES) : la
   récupération ne la touche PAS — une issue qu'un humain vient de labelliser
   (ou qu'un run encore vivant porte) reste `in_progress`, sans note ni erreur.
4. Après `status::error`, la relance HUMAINE (relabel `status::todo`) et la
   reprise `--issue N --resume` : le budget TASK_RESUME_MAX_ATTEMPTS compte
   TOUTES les tentatives antérieures, l'échec compris — au-delà, refus net
   (`status::error` + note d'arbitrage, IA jamais lancée) ; limite relevée, la
   reprise repart POUR DE VRAI : le commit DÉJÀ PRÉSENT de la tentative perdue
   est poussé tel quel (aucun re-commit), MR ouverte, `status::to_test`.
5. `--issue N` sur une issue `status::error` : refus immédiat et PRÉCIS
   (diagnostic citant le statut réel), aucun appel IA, aucune note, aucun label
   changé, aucun dépôt touché.

Choix méthodologique (même principe que test_lot77) : tout ce qui touche aux
objets git et aux labels GitLab est RÉEL ; seules les coutures IA/tests restent
des doublons explicites (run_task, run_tests) et les scans sont hors périmètre
ici (déjà couverts pour de vrai par test_lot77 test 2).
"""
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import requests

from opencode_pipeline import git_ops, pipeline
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.gitlab_client import GitLabClient

OK = CmdResult(0, "", "ok")

BRANCHE = "feat_lot78_publie"      # run normal (nom monkeypatché, déterministe)
# Branche du mode reprise : resume_branch_name(9) = feat_resume_issue9 (déterministe)


# ---------------------------------------------------------------------------
# Harnais git réel (même convention que test_lot77)
# ---------------------------------------------------------------------------

def _git(path: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=path, capture_output=True, text=True)
    assert result.returncode == 0, f"git {args} a échoué : {result.stderr}"
    return result.stdout.strip()


def _git_optionnel(path: Path, *args: str) -> str | None:
    """Sortie git si la commande réussit, None sinon (présence d'une ref...)."""
    result = subprocess.run(["git", *args], cwd=path, capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def _init_repo(path: Path, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", branch)
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("initial\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")
    return path


def _remote_nu(tmp_path: Path, repo: Path) -> Path:
    """Remote nu local + push de main : le push du pipeline part pour DE VRAI."""
    bare = tmp_path / "remotes" / "todo-backend.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    _git(repo, "push", "-q", str(bare), "main")
    return bare


def _config_publique(tmp_path: Path, *, resume_max_attempts: int = 3) -> Config:
    (tmp_path / "todo-backend").mkdir(parents=True, exist_ok=True)
    (tmp_path / "todo-frontend").mkdir(parents=True, exist_ok=True)
    return Config(
        repos=[RepoConfig("todo-backend", "node"), RepoConfig("todo-frontend", "angular")],
        data_dir=tmp_path,
        gitlab_token="faux-jeton", telegram_bot_token="faux-jeton", telegram_chat_id="1",
        namespace="ns", tasks_project="ns/taches",
        secret_scan_enabled=False,   # scans hors périmètre ici (couverts par test_lot77)
        resume_max_attempts=resume_max_attempts,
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

    Les labels modifiés par un PUT sont appliqués (comme GitLab) et `updated_at`
    est actualisé, pour que le filtre `updated_before` de la récupération des
    orphelines se comporte comme en réel. `vieillit()` simule le temps qui passe
    (au-delà de LOCK_STALE_MINUTES) sans refaire un PUT qui rajeuirait l'issue.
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
    def notes_issue(self, iid: int) -> list[str]:
        return [body for iid_note, body in self.notes if iid_note == iid]

    def vieillit(self, iid: int, minutes: int = 180) -> None:
        """Simule le temps qui passe SANS repasser par un PUT (un PUT rajeuirait
        l'issue) : `updated_at` recule au-delà du seuil LOCK_STALE_MINUTES."""
        vieille = (datetime.now(UTC) - timedelta(minutes=minutes)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        self.issues[iid]["updated_at"] = vieille

    def remet_en_todo(self, iid: int) -> None:
        """L'action de l'OPÉRATEUR entre deux runs : remettre la tâche en todo
        (README : remplacer le label status::error / status::to_test par status::todo)."""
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
                     issues: list[dict], *, resume_max_attempts: int = 3,
                     journal_ia: list[str] | None = None,
                     coupure_push: dict | None = None,
                     ) -> tuple[Config, Path, Path, _ServeurGitLab, _TelegramFaux]:
    """Dépôt git réel + remote nu + VRAI client GitLab sur serveur HTTP factice.

    journal_ia : liste remplie par le double d'IA (un prompt par appel).
    coupure_push : si fourni ({"active": True}), chaque `git push` lève
    KeyboardInterrupt TANT QUE le drapeau reste vrai — simulation d'une coupure
    pendant la publication (l'issue reste in_progress : c'est la fenêtre des
    orphelines ; une coupure pendant l'IA, elle, est remise en todo par le
    pipeline lui-même)."""
    config = _config_publique(tmp_path, resume_max_attempts=resume_max_attempts)
    repo = config.data_dir / "todo-backend"
    _init_repo(repo)
    bare = _remote_nu(tmp_path, repo)
    monkeypatch.setattr(git_ops, "_remote_url", lambda *a, **k: str(bare))
    client = GitLabClient(config.gitlab_token, dry_run=config.dry_run,
                          base_url=config.gitlab_base_url)
    serveur = _ServeurGitLab(client, issues)
    monkeypatch.setattr(client.session, "get", serveur.get)
    monkeypatch.setattr(client.session, "post", serveur.post)
    monkeypatch.setattr(client.session, "put", serveur.put)
    monkeypatch.setattr(pipeline, "GitLabClient", lambda *a, **k: client)
    telegram = _TelegramFaux()
    monkeypatch.setattr(pipeline, "TelegramClient", lambda *a, **k: telegram)
    # AgentShield et gitleaks hors périmètre du flux complet (test_lot77 test 2)
    monkeypatch.setattr(pipeline, "scan_repo", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "scan_staged_secrets", lambda *a, **k: None)

    def ia(repo_dir: Path, prompt: str, *args: Any, **kwargs: Any) -> tuple[int, str]:
        if journal_ia is not None:
            journal_ia.append(prompt)
        (repo_dir / "src").mkdir(parents=True, exist_ok=True)
        (repo_dir / "src" / "ping.py").write_text("PONG = 'pong'\n")
        return 0, "ok"

    monkeypatch.setattr(pipeline, "run_task", ia)
    monkeypatch.setattr(pipeline, "run_tests", lambda repo_dir, rt, timeout: OK)

    if coupure_push is not None:
        run_reel = git_ops.run

        def run_avec_coupure(cmd: list[str], *args: Any, **kwargs: Any):
            if coupure_push["active"] and cmd[:2] == ["git", "push"]:
                raise KeyboardInterrupt("simulation d'une coupure pendant le push")
            return run_reel(cmd, *args, **kwargs)

        monkeypatch.setattr(git_ops, "run", run_avec_coupure)
    return config, repo, bare, serveur, telegram


def _issue_todo(iid: int = 9) -> dict:
    return {
        "iid": iid,
        "labels": ["status::todo", "repo::todo-backend"],
        "description": "## Description\nAjouter un endpoint ping\n\n## Prompt\n"
                       "Ajoute GET /ping qui retourne pong.",
        "title": "Endpoint ping",
        "milestone": None,
        "state": "opened",
    }


def _issue_en_erreur(iid: int = 9) -> dict:
    """Issue laissée par un run précédent qui a ÉCHOUE (label status::error)."""
    issue = _issue_todo(iid)
    issue["labels"] = ["status::error", "repo::todo-backend"]
    return issue


def _statut_repo(outcome: dict, nom: str = "todo-backend") -> dict:
    return next(r for r in outcome["repo_results"] if r["repo_name"] == nom)


def _branches_au_dela_de_main(repo: Path, branche: str) -> int:
    return int(_git(repo, "rev-list", "--count", f"main..{branche}"))


def _notes_orphelines(serveur: _ServeurGitLab, iid: int = 9) -> list[str]:
    return [n for n in serveur.notes_issue(iid) if "Run précédent interrompu" in n]


def _telegrams(messages: list[str], motif: str) -> list[str]:
    return [m for m in messages if motif in m]


def _lire_historique(config: Config) -> list[dict]:
    lignes = config.history_file.read_text().splitlines() if config.history_file.exists() else []
    return [json.loads(ligne) for ligne in lignes if ligne.strip()]


# ---------------------------------------------------------------------------
# Test 1 — une issue en status::error n'est JAMAIS relancée par un run normal
# ---------------------------------------------------------------------------

def test_1_issue_en_erreur_jamais_relancee_par_un_run_normal(tmp_path, monkeypatch):
    """Contrat README (« une issue en status::error n'est jamais relancée
    automatiquement ») : le run normal traite l'issue status::todo (#8) et
    publie pour de vrai ; l'issue status::error (#9) du même projet n'est ni
    sélectionnée, ni notée, ni passée à l'IA, et son label ne bouge pas."""
    journal: list[str] = []
    config, repo, bare, serveur, telegram = _harnais_complet(
        tmp_path, monkeypatch, [_issue_todo(8), _issue_en_erreur(9)], journal_ia=journal)
    monkeypatch.setattr(pipeline, "generate_local_branch_name", lambda *a, **k: BRANCHE)

    outcome = pipeline.run_pipeline(config)

    # Témoin : l'issue status::todo est traitée et publiée NORMALEMENT.
    assert outcome["outcome"] == "completed"
    assert outcome["tasks_total"] == 1 and outcome["tasks_ok"] == 1
    assert _statut_repo(outcome)["status"] == "mr_created"
    assert len(journal) == 1, "un seul appel IA : celui de l'issue status::todo"
    labels_8 = serveur.issues[8]["labels"]
    assert "status::to_test" in labels_8 and "status::in_progress" not in labels_8
    assert any("Publication terminée" in n for n in serveur.notes_issue(8))
    assert _git(bare, "rev-parse", f"refs/heads/{BRANCHE}") == \
        _git(repo, "rev-parse", f"refs/heads/{BRANCHE}"), "le push est parti pour de vrai"

    # L'issue en status::error : AUCUN effet de bord du run.
    labels_9 = serveur.issues[9]["labels"]
    assert sorted(labels_9) == ["repo::todo-backend", "status::error"], \
        "le label de l'issue en erreur ne doit pas bouger"
    assert serveur.notes_issue(9) == [], "aucune note ne doit être postée sur l'issue en erreur"
    assert not any("Tâche en erreur" in m for m in telegram.messages), \
        "aucune notification d'échec ne doit concerner l'issue en erreur"
    # La récupération des orphelines (status::in_progress) ne la regarde pas non plus.
    assert not _telegrams(telegram.messages, "orpheline")


# ---------------------------------------------------------------------------
# Test 2 — interruption au push : orpheline → status::error, jamais relancée
# ---------------------------------------------------------------------------

def test_2_interruption_puis_run_suivant_orpheline_en_error_sans_relance(tmp_path, monkeypatch):
    """Un run est tué PENDANT le push : l'issue reste in_progress, le commit
    existe en local, le remote est vierge, le fichier d'état porte la trace. Le
    run SUIVANT (run normal, sans --issue) passe l'orpheline périmée en
    status::error (« Run précédent interrompu », note + Telegram) et NE LA
    RELANCE PAS ; le run d'après ne la touche plus."""
    journal: list[str] = []
    coupure = {"active": True}
    config, repo, bare, serveur, telegram = _harnais_complet(
        tmp_path, monkeypatch, [_issue_todo(9)], journal_ia=journal, coupure_push=coupure)

    # --- run n°1 : coupure pendant la publication -----------------------------
    with pytest.raises(KeyboardInterrupt):
        pipeline.run_pipeline(config, target_issue=9, resume=True)
    assert "status::in_progress" in serveur.issues[9]["labels"]
    sha_perdu = _git(repo, "rev-parse", "refs/heads/feat_resume_issue9")
    assert _branches_au_dela_de_main(repo, "feat_resume_issue9") == 1, "le commit existe"
    assert _git_optionnel(bare, "rev-parse", "-q", "--verify",
                          "refs/heads/feat_resume_issue9") is None, "rien n'est parti"
    assert config.run_state_file.exists(), "le fichier d'état prouve le run tué"
    assert len(journal) == 1

    # --- run n°2 : l'orpheline périmée passe en status::error, sans relance ---
    serveur.vieillit(9)   # le temps passe (au-delà de LOCK_STALE_MINUTES)
    orphelines_avant = len(_telegrams(telegram.messages, "orpheline"))
    outcome2 = pipeline.run_pipeline(config)

    assert outcome2["outcome"] == "no_tasks", "la tâche en erreur n'est pas relancée"
    labels = serveur.issues[9]["labels"]
    assert set(labels) == {"status::error", "repo::todo-backend"}
    notes = _notes_orphelines(serveur)
    assert len(notes) == 1 and "remets `status::todo`" in notes[0], \
        "une note « Run précédent interrompu » demande l'action humaine"
    nouveau = _telegrams(telegram.messages, "orpheline")
    assert len(nouveau) == orphelines_avant + 1
    assert "status::error" in nouveau[-1] and "[9]" in nouveau[-1]
    assert any("Push en suspens" in m for m in telegram.messages), \
        "l'archivage de l'état réconcilie le push en suspens"
    assert len(journal) == 1, "l'IA n'a PAS été relancée par le run suivant"
    assert not config.run_state_file.exists(), "l'état interrompu a été archivé"
    archives = [r for r in _lire_historique(config) if r.get("outcome") == "interrupted"]
    assert archives, "le run tué est archivé dans l'historique"
    assert archives[-1]["interrupted"]["pending"].get("push_attempted") == ["todo-backend"], \
        "l'archive note le push en cours au moment du crash"
    assert any(r["remote"] == "absent" for r in archives[-1]["interrupted"]["reconciliation"]), \
        "la réconciliation constate la branche absente du remote"
    # Le commit perdu n'a PAS été effacé par la récupération : il reste en local.
    assert _git(repo, "rev-parse", "refs/heads/feat_resume_issue9") == sha_perdu

    # --- run n°3 : plus aucun toucher (pas de note ni notification en double) --
    outcome3 = pipeline.run_pipeline(config)
    assert outcome3["outcome"] == "no_tasks"
    assert set(serveur.issues[9]["labels"]) == {"status::error", "repo::todo-backend"}
    assert len(_notes_orphelines(serveur)) == 1, "pas de note en double"
    assert len(_telegrams(telegram.messages, "orpheline")) == orphelines_avant + 1, \
        "pas de notification en double"
    assert len(journal) == 1, "toujours aucune relance automatique"


# ---------------------------------------------------------------------------
# Test 3 — orpheline RÉCENTE : la récupération ne la touche pas
# ---------------------------------------------------------------------------

def test_3_orpheline_recente_non_touchee_lock_stale(tmp_path, monkeypatch):
    """Une issue in_progress modifiée RÉCEMMENT (dans LOCK_STALE_MINUTES) n'est
    pas considérée orpheline : elle reste in_progress, sans note, sans erreur —
    un humain vient peut-être de la labelliser, ou un run vivant la porte."""
    journal: list[str] = []
    config, repo, bare, serveur, telegram = _harnais_complet(
        tmp_path, monkeypatch, [_issue_todo(9)], journal_ia=journal,
        coupure_push={"active": True})

    with pytest.raises(KeyboardInterrupt):
        pipeline.run_pipeline(config, target_issue=9, resume=True)
    assert "status::in_progress" in serveur.issues[9]["labels"]
    # PAS de vieillissement : le PUT in_progress datait de quelques secondes.

    outcome = pipeline.run_pipeline(config)

    assert outcome["outcome"] == "no_tasks"
    assert sorted(serveur.issues[9]["labels"]) == ["repo::todo-backend", "status::in_progress"], \
        "l'orpheline récente reste in_progress (protection LOCK_STALE_MINUTES)"
    notes_avant = serveur.notes_issue(9)
    assert not _notes_orphelines(serveur), "aucune note d'orpheline sur l'issue récente"
    assert len(notes_avant) == 1, "la note de tests du run tué, rien de plus"
    assert not _telegrams(telegram.messages, "orpheline"), \
        "la récupération d'orphelines n'a rien signalé"
    # L'état du run tué, lui, est bien archivé (les deux mécanismes sont distincts).
    assert any("Run précédent interrompu" in m for m in telegram.messages)
    assert not config.run_state_file.exists()
    assert len(journal) == 1, "l'IA n'a pas été relancée"


# ---------------------------------------------------------------------------
# Test 4 — après status::error : relance humaine, budget de reprises, publication
# ---------------------------------------------------------------------------

def test_4_apres_error_relance_humaine_budget_puis_publication_reelle(tmp_path, monkeypatch):
    """Le cycle complet après status::error : coupure au push (commit perdu en
    local, issue in_progress) → run suivant → orpheline en status::error (jamais
    relancée) → l'opérateur remet en todo → reprise --resume REFUSÉE (budget
    TASK_RESUME_MAX_ATTEMPTS=1 : la tentative perdue compte) → status::error +
    note d'arbitrage, IA jamais lancée → limite relevée par l'opérateur, la
    reprise repart POUR DE VRAI : le commit DÉJÀ PRÉSENT est poussé tel quel
    (aucun re-commit), MR ouverte, status::to_test."""
    journal: list[str] = []
    coupure = {"active": True}
    config, repo, bare, serveur, telegram = _harnais_complet(
        tmp_path, monkeypatch, [_issue_todo(9)], journal_ia=journal,
        coupure_push=coupure, resume_max_attempts=1)

    # --- run n°1 : coupure au push (tentative n°1, perdue) --------------------
    with pytest.raises(KeyboardInterrupt):
        pipeline.run_pipeline(config, target_issue=9, resume=True)
    sha_perdu = _git(repo, "rev-parse", "refs/heads/feat_resume_issue9")
    assert _branches_au_dela_de_main(repo, "feat_resume_issue9") == 1
    assert len(journal) == 1
    serveur.vieillit(9)

    # --- run n°2 : l'orpheline finit en status::error --------------------------
    outcome2 = pipeline.run_pipeline(config)
    assert outcome2["outcome"] == "no_tasks"
    assert set(serveur.issues[9]["labels"]) == {"status::error", "repo::todo-backend"}

    # --- run n°3 : relabel humain puis reprise REFUSÉE (budget épuisé) --------
    serveur.remet_en_todo(9)
    outcome3 = pipeline.run_pipeline(config, target_issue=9, resume=True)
    assert outcome3["outcome"] == "no_repos_to_test" and outcome3["tasks_ko"] == 1, \
        "la reprise refusée est un échec de tâche, sans repo à tester"
    assert set(serveur.issues[9]["labels"]) == {"status::error", "repo::todo-backend"}, \
        "la reprise refusée repart en status::error"
    notes = serveur.notes_issue(9)
    assert any("Budget de reprises épuisé" in n and "arbitrer" in n for n in notes), \
        "la note demande un arbitrage humain"
    assert any("Tâche en erreur" in m for m in telegram.messages)
    assert len(journal) == 1, "l'IA n'a JAMAIS été lancée par la reprise refusée"
    assert _git(repo, "rev-parse", "refs/heads/feat_resume_issue9") == sha_perdu, \
        "le commit de la tentative perdue n'a pas été touché"
    assert _git_optionnel(bare, "rev-parse", "-q", "--verify",
                          "refs/heads/feat_resume_issue9") is None, "rien n'a été poussé"

    # --- run n°4 : budget relevé (nouvelle décision opérateur) → vraie reprise -
    serveur.remet_en_todo(9)
    coupure["active"] = False   # le push repart pour de vrai
    config_large = _config_publique(tmp_path, resume_max_attempts=3)
    outcome4 = pipeline.run_pipeline(config_large, target_issue=9, resume=True)

    assert outcome4["outcome"] == "completed"
    statut = _statut_repo(outcome4)
    assert statut["status"] == "mr_created"
    assert len(journal) == 2, "l'IA a bien été relancée une fois le budget relevé"
    assert len(serveur.mrs) == 1
    # Le commit DÉJÀ PRÉSENT est poussé TEL QUEL — aucun re-commit.
    assert _git(bare, "rev-parse", "refs/heads/feat_resume_issue9") == sha_perdu
    assert _branches_au_dela_de_main(repo, "feat_resume_issue9") == 1
    labels = serveur.issues[9]["labels"]
    assert "status::to_test" in labels and "status::in_progress" not in labels
    assert any("Publication terminée" in n for n in serveur.notes_issue(9))


# ---------------------------------------------------------------------------
# Test 5 — --issue N sur une issue status::error : refus précis, zéro effet
# ---------------------------------------------------------------------------

def test_5_issue_ciblee_en_error_refus_precis_sans_effet(tmp_path, monkeypatch):
    """`--issue 9` quand l'issue #9 est en status::error : le run s'arrête AVANT
    toute action avec un diagnostic qui cite le statut réel ; aucun appel IA,
    aucune note, aucun label changé, aucun dépôt touché."""
    journal: list[str] = []
    config, repo, bare, serveur, telegram = _harnais_complet(
        tmp_path, monkeypatch, [_issue_en_erreur(9)], journal_ia=journal)
    sha_initial = _git(repo, "rev-parse", "HEAD")

    outcome = pipeline.run_pipeline(config, target_issue=9)

    assert outcome["outcome"] == "target_not_found"
    assert outcome["tasks_total"] == 0
    indisponible = _telegrams(telegram.messages, "Tâche ciblée indisponible")
    assert indisponible, "le refus est notifié"
    assert "n'est pas status::todo" in indisponible[0]
    assert "statut actuel : status::error" in indisponible[0], \
        "le diagnostic cite le statut RÉEL de l'issue"
    assert len(journal) == 0, "aucun appel IA"
    assert serveur.notes_issue(9) == [], "aucune note postée"
    assert sorted(serveur.issues[9]["labels"]) == ["repo::todo-backend", "status::error"], \
        "les labels ne bougent pas"
    assert _git(repo, "rev-parse", "HEAD") == sha_initial, "aucun commit"
    assert _git(repo, "status", "--porcelain") == "", "aucun fichier touché"
    assert _git_optionnel(repo, "rev-parse", "-q", "--verify",
                          "refs/heads/feat_resume_issue9") is None, "aucune branche créée"
    assert not config.run_state_file.exists(), "le run s'est terminé proprement"
    # Et le remote n'a rien reçu de plus que main.
    assert _git(bare, "for-each-ref", "--format=%(refname:short)") == "main"
