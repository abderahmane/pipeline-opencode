"""Lot 75 : cinq constats « Orchestration » de l'opérateur, fermés.

1. La recherche de MR ne lisait que la PREMIÈRE page de résultats — la MR du
   pipeline pouvait être masquée sous un lot de MR plus récentes et être
   recréée en doublon. Désormais la recherche suit TOUTES les pages (helper
   `_get_all` borné, échec fermé) — `test_recherche_mr_lit_toutes_les_pages`.

2. Une MR venant d'un FORK (mêmes noms de branches) était réutilisée comme si
   c'était celle du pipeline — ses commits ne le sont pas. Une MR dont
   `source_project_id` diffère de `target_project_id` est ignorée (ni
   réutilisée, ni bloquante) — `test_mr_dun_fork_meme_branches_est_ignoree`,
   `test_mr_dun_fork_autre_cible_ne_bloque_plus`.

3. Le budget de reprise comptait des runs qui n'ont rien exécuté (verrou
   refusé) et comptait DEUX fois une tentative interrompue (l'enregistrement
   propre du run tué + l'archive de récupération, même `run_id`).
   `count_runs_for_issue` compte des TENTATIVES —
   `test_budget_reprise_ne_compte_pas_les_refus_de_verrou`,
   `test_budget_reprise_compte_une_fois_une_tentative_interrompue`.

4. Un fichier d'état mal encodé était écrasé sans que ses octets soient
   gardés (l'UnicodeDecodeError faisait abandonner la récupération) ; après
   `os.replace`, le dossier n'était pas synchronisé — le remplacement pouvait
   être perdu à la coupure de courant. Désormais : encodage invalide = raison
   normalisée, octets bruts archivés (fichier `.corrupt-<horodatage>`,
   plafonné), fsync du dossier après chaque remplacement —
   `test_etat_mal_encode_archive_ses_octets`,
   `test_etat_non_json_archive_ses_octets`,
   `test_archives_corrupt_plafonnees`,
   `test_ecriture_etat_synchronise_le_dossier`.

5. Un message Telegram de plus de 4 096 caractères était refusé en bloc par
   l'API (HTTP 400 « message is too long ») et perdu — le repli sans mise en
   forme ne change rien à la taille. Désormais le message est DÉCOUPÉ en
   plusieurs messages consécutifs (coupe de préférence en fin de ligne) —
   `test_message_trop_long_est_decoupe_et_tout_est_envoye`,
   `test_decoupe_coupe_en_fin_de_ligne`, `test_decoupe_morceaux_sous_le_plafond`.
"""
from __future__ import annotations

import json

import pytest
import requests

from opencode_pipeline import history, run_state
from opencode_pipeline.gitlab_client import GitLabClient, GitLabError
from opencode_pipeline.telegram_client import TelegramClient, decoupe_message


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text="", headers=None):
        self.status_code = status_code
        self.headers = headers or {}
        self.ok = 200 <= status_code < 300
        self._json = json_data if json_data is not None else {}
        self.text = text or str(self._json)

    def json(self):
        return self._json

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


def _mr(iid, source="feat_resume_issue9", target="main", **extra):
    base = {
        "iid": iid,
        "web_url": f"https://gitlab.com/ns/repo/-/merge_requests/{iid}",
        "source_branch": source,
        "target_branch": target,
        "state": "opened",
    }
    base.update(extra)
    return base


# ================================================================== constat 1

def test_recherche_mr_lit_toutes_les_pages(monkeypatch):
    """Constat 1 : la MR du pipeline sur la 2e page de résultats doit être
    trouvée (avant : la recherche s'arrêtait à la première page — 100 MR plus
    récentes suffisaient à masquer la nôtre — et la création échouait ou
    doublonnait). Page 1 = 100 MR de NOTRE projet depuis la même branche vers
    une AUTRE cible (incompatibles), page 2 = notre MR vers la bonne cible."""
    client = GitLabClient("tok")
    page1 = [_mr(i, target="develop", source_project_id=42, target_project_id=42)
             for i in range(100, 200)]
    la_notre = _mr(999, source_project_id=42, target_project_id=42)
    appels = []

    def fake_get(url, **kw):
        appels.append(kw.get("params", {}).get("page"))
        if kw.get("params", {}).get("page") == 1:
            return FakeResponse(200, page1, headers={"X-Next-Page": "2"})
        return FakeResponse(200, [la_notre])

    monkeypatch.setattr(client.session, "get", fake_get)
    exact, incompatible, ok = client._search_open_merge_request("ns/repo", "feat_resume_issue9", "main")
    assert ok is True
    assert appels == [1, 2]                       # les DEUX pages ont été lues
    assert exact is not None and exact["iid"] == 999   # la nôtre, malgré la page pleine


def test_recherche_mr_pagination_cassee_echec_ferme(monkeypatch):
    """Un en-tête de pagination invalide reste un échec fermé (indécis) —
    jamais une réponse partielle prise pour un verdict."""
    client = GitLabClient("tok")
    monkeypatch.setattr(client.session, "get",
                        lambda url, **kw: FakeResponse(200, [_mr(1)], headers={"X-Next-Page": "0"}))
    exact, incompatible, ok = client._search_open_merge_request("ns/repo", "b", "main")
    assert (exact, incompatible, ok) == (None, None, False)


# ================================================================== constat 2

def test_mr_dun_fork_meme_branches_est_ignoree(monkeypatch, caplog):
    """Constat 2 : une MR d'un fork avec les MÊMES noms de branches n'est pas
    réutilisée : le pipeline cherche (et crée au besoin) la SIENNE."""
    client = GitLabClient("tok")
    fork = _mr(7, source_project_id=555, target_project_id=42)   # même source, même cible
    la_notre = _mr(8, source_project_id=42, target_project_id=42)
    posts: list = []

    def fake_get(url, **kw):
        return FakeResponse(200, [fork, la_notre])

    def fake_post(url, **kw):
        posts.append(url)
        return FakeResponse(201, _mr(99, source_project_id=42, target_project_id=42))

    monkeypatch.setattr(client.session, "get", fake_get)
    monkeypatch.setattr(client.session, "post", fake_post)
    mr = client.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)
    assert mr["web_url"] == la_notre["web_url"]     # NOTRE MR, pas celle du fork
    assert posts == []                              # trouvée : pas de création


def test_mr_dun_fork_meme_branches_nempeche_pas_la_creation(monkeypatch):
    """Une MR de fork seule (pas de MR à nous) n'est ni réutilisée ni bloquante :
    le pipeline crée la SIENNE."""
    client = GitLabClient("tok")
    fork = _mr(7, source_project_id=555, target_project_id=42)
    monkeypatch.setattr(client.session, "get", lambda url, **kw: FakeResponse(200, [fork]))
    monkeypatch.setattr(client.session, "post",
                        lambda url, **kw: FakeResponse(201, _mr(99, source_project_id=42, target_project_id=42)))
    mr = client.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)
    assert mr["iid"] == 99


def test_mr_dun_fork_autre_cible_ne_bloque_plus(monkeypatch):
    """Une MR de fork vers une autre cible ne déclenche plus l'échec
    « MR incompatible » : elle n'est pas la nôtre, elle est ignorée."""
    client = GitLabClient("tok")
    fork = _mr(7, target="develop", source_project_id=555, target_project_id=42)
    monkeypatch.setattr(client.session, "get", lambda url, **kw: FakeResponse(200, [fork]))
    monkeypatch.setattr(client.session, "post",
                        lambda url, **kw: FakeResponse(201, _mr(99, source_project_id=42, target_project_id=42)))
    mr = client.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)
    assert mr["iid"] == 99


def test_mr_incompatible_de_notre_projet_bloque_toujours(monkeypatch):
    """Non-régression : une MR de NOTRE projet vers une autre cible reste un
    échec explicite (le garde lot 42 est intact)."""
    client = GitLabClient("tok")
    notre = _mr(5, target="develop", source_project_id=42, target_project_id=42)
    monkeypatch.setattr(client.session, "get", lambda url, **kw: FakeResponse(200, [notre]))
    with pytest.raises(GitLabError):
        client.create_merge_request("ns/repo", "feat_resume_issue9", "main", "t", "d", True)


# ================================================================== constat 3

def _seed_runs(config, runs):
    for r in runs:
        history.append_record(config, r)


def test_budget_reprise_ne_compte_pas_les_refus_de_verrou(config):
    """Constat 3a : un run refusé par le verrou (outcome « locked ») n'a rien
    exécuté — il ne consomme pas le budget de reprises."""
    _seed_runs(config, [
        {"run_id": "r1", "outcome": "completed", "target_issue": 9},
        {"run_id": "r2", "outcome": "locked", "target_issue": 9},
        {"run_id": "r3", "outcome": "locked", "target_issue": 9},
    ])
    assert history.count_runs_for_issue(config, 9) == 1


def test_budget_reprise_compte_une_fois_une_tentative_interrompue(config):
    """Constat 3b : une tentative interrompue laisse DEUX enregistrements (le
    sien propre + l'archive de récupération du run suivant, même run_id) —
    comptés UNE fois (avant : le budget était dépensé sans exécution)."""
    _seed_runs(config, [
        {"run_id": "run-crash", "outcome": "error", "target_issue": 9, "attempt_no": 1},
        {"run_id": "run-crash", "outcome": "interrupted", "target_issue": 9, "attempt_no": 1},
        {"run_id": "run2", "outcome": "completed", "target_issue": 9},
    ])
    assert history.count_runs_for_issue(config, 9) == 2


def test_budget_reprise_non_regression_lot43(config):
    """Le contrat lot 43 reste vert : deux runs distincts = deux tentatives."""
    _seed_runs(config, [
        {"run_id": "r1", "outcome": "completed", "target_issue": 9},
        {"run_id": "r2", "outcome": "interrupted", "issues": [9, 10]},
        {"run_id": "r3", "outcome": "completed", "target_issue": 10},
        {"run_id": "r4", "outcome": "completed", "target_issue": 11},
    ])
    assert history.count_runs_for_issue(config, 9) == 2
    assert history.count_runs_for_issue(config, 10) == 2
    assert history.count_runs_for_issue(config, 99) == 0


# ================================================================== constat 4

def test_etat_mal_encode_archive_ses_octets(config):
    """Constat 4 : un fichier d'état mal ENCODÉ (octets non UTF-8) ne fait plus
    abandonner la récupération — il est archivé dans l'historique ET ses octets
    bruts restent inspectables sur disque avant que le fichier ne disparaisse."""
    config.run_state_file.write_bytes(b'{"schema": 1, "run_id": "\xff\xfe tronqu\xe9')
    gitlab = type("G", (), {"branch_exists": staticmethod(lambda *a: None)})()
    assert run_state.recover_interrupted_run(config, gitlab, None) == 1
    archive = history.read_records(config)[0]
    assert archive["interrupted"]["malformed"] is True
    assert "encodage invalide" in archive["interrupted"]["reason"]
    nom_archive = archive["interrupted"]["archived_file"]
    assert nom_archive and nom_archive.startswith(config.run_state_file.name + ".corrupt-")
    archive_bytes = (config.run_state_file.parent / nom_archive).read_bytes()
    assert archive_bytes == b'{"schema": 1, "run_id": "\xff\xfe tronqu\xe9'   # les octets sont intacts
    assert not config.run_state_file.exists()


def test_etat_non_json_archive_ses_octets(config):
    """Un état tronqué (non JSON) est lui aussi archivé en octets — avant, seul
    un résumé partait dans l'historique et les octets étaient détruits."""
    brut = b'{"schema": 1, "run_id": "trun'
    config.run_state_file.write_bytes(brut)
    assert run_state.recover_interrupted_run(config, None, None) == 1
    archive = history.read_records(config)[0]
    nom_archive = archive["interrupted"]["archived_file"]
    assert (config.run_state_file.parent / nom_archive).read_bytes() == brut


class _TelegramSilencieux:
    def send_message(self, *a, **k):
        return False


def test_archives_corrupt_plafonnees(config):
    """Les archives d'états inexploitables sont plafonnées : seules les plus
    récentes restent (pas de croissance non bornée du STATE_DIR)."""
    from opencode_pipeline import run_state as rs
    for i in range(rs._MALFORMED_KEEP + 3):
        brut = f'{{"n": {i}, "tronque'.encode()
        config.run_state_file.write_bytes(brut)
        config.history_file.write_text("", encoding="utf-8")   # historique vierge à chaque tour
        assert run_state.recover_interrupted_run(config, None, _TelegramSilencieux()) == 1
    restantes = sorted(config.run_state_file.parent.glob(config.run_state_file.name + ".corrupt-*"))
    assert len(restantes) == rs._MALFORMED_KEEP


def test_ecriture_etat_synchronise_le_dossier(config, monkeypatch):
    """Constat 4 (durabilité) : après os.replace, le DOSSIER est synchronisé —
    le remplacement ne peut plus être perdu à la coupure de courant."""
    synchronises = []
    monkeypatch.setattr(run_state, "_sync_directory", lambda d: synchronises.append(d))
    run_state._write_atomic(config.run_state_file, '{"schema": 1}')
    assert synchronises == [config.run_state_file.parent]
    assert json.loads(config.run_state_file.read_text(encoding="utf-8"))["schema"] == 1


# ================================================================== constat 5

def test_decoupe_morceaux_sous_le_plafond():
    """Chaque morceau fait au plus 4096 caractères, et la concatenation rend le
    texte original (rien n'est perdu, rien n'est réécrit)."""
    texte = ("ligne de notification assez longue pour remplir plusieurs morceaux\n" * 300)
    morceaux = decoupe_message(texte)
    assert len(morceaux) > 1
    assert all(len(m) <= 4096 for m in morceaux)
    assert "".join(morceaux) == texte


def test_decoupe_coupe_en_fin_de_ligne():
    """La coupe a lieu en fin de ligne quand c'est possible (pas au milieu d'un
    mot), et un texte court n'est pas copié."""
    texte = "a" * 4000 + "\n" + "b" * 2000
    morceaux = decoupe_message(texte)
    assert len(morceaux) == 2
    assert morceaux[0] == "a" * 4000 + "\n"       # coupe après le retour à la ligne
    assert morceaux[1] == "b" * 2000
    assert decoupe_message("court") == ["court"]


def test_decoupe_ligne_plus_longue_que_le_plafond():
    """Une ligne sans retour à la ligne plus longue que le plafond est coupée
    sèche (le message part quand même, rien n'est perdu)."""
    morceaux = decoupe_message("x" * 9000)
    assert [len(m) for m in morceaux] == [4096, 4096, 808]
    assert "".join(morceaux) == "x" * 9000


def test_message_trop_long_est_decoupe_et_tout_est_envoye(monkeypatch):
    """Constat 5 : un message de plus de 4 096 caractères est envoyé en
    plusieurs messages Telegram — avant : HTTP 400 « too long » même sans mise
    en forme, notification perdue."""
    client = TelegramClient("tok", max_messages_per_run=None)
    message = ("🚀 *Récapitulatif du run*\n" + "détail de tâche avec un statut et une MR\n" * 400)
    assert len(message) > 4096
    posts: list[dict] = []

    def fake_post(url, chat_id, text, parse_mode):
        posts.append({"chat_id": chat_id, "text": text, "parse_mode": parse_mode})
        return FakeResponse(200, {"ok": True})

    monkeypatch.setattr(client, "_post", fake_post)
    assert client.send_message("chat", message) is True
    assert len(posts) > 1
    assert all(len(p["text"]) <= 4096 for p in posts)
    assert "".join(p["text"] for p in posts) == message   # contenu intégral, dans l'ordre


def test_message_trop_long_echec_partiel_retourne_false(monkeypatch):
    """Le contrat reste honnête : un morceau non confirmé → False (l'appelant
    qui doit savoir si l'alerte est partie n'est pas trompé)."""
    client = TelegramClient("tok", max_messages_per_run=None)
    message = "ligne\n" * 1200
    reponses = iter([FakeResponse(200, {"ok": True}), FakeResponse(400, {"ok": False}, text="too long")])

    def fake_post(url, chat_id, text, parse_mode):
        return next(reponses)

    monkeypatch.setattr(client, "_post", fake_post)
    assert client.send_message("chat", message, parse_mode=None) is False


def test_message_sous_le_plafond_inchange(monkeypatch):
    """Non-régression : un message court part en UN SEUL appel, texte identique."""
    client = TelegramClient("tok", max_messages_per_run=None)
    posts: list[dict] = []
    monkeypatch.setattr(client, "_post",
                        lambda url, chat_id, text, parse_mode: (posts.append({"text": text}),
                                                                FakeResponse(200, {"ok": True}))[1])
    assert client.send_message("chat", "rappel court") is True
    assert len(posts) == 1 and posts[0]["text"] == "rappel court"
