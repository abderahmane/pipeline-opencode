"""Lot 69 : fallback automatique de modèles — tests SANS réseau (exécuteur simulé).

Mission (demande opérateur) : quand une requête OpenCode échoue pour une raison
récupérable (402 crédits insuffisants, 429, 5xx, timeout, modèle indisponible),
le pipeline rejoue la requête sur le modèle de secours suivant, avec :
- classification explicite et testable (8 catégories, code de sortie d'abord) ;
- politique configurable (budgets, backoffs, attente 429, catégories) ;
- résultat structuré (succès, modèle final, tentatives, trace) ;
- absence TOTALE de boucle infinie (borne = chaîne × budget) ;
- comportement STRICTEMENT inchangé quand le fallback est désactivé.

Les 12 points de la mission sont couverts (les docstrings le nomment) ; chaque
scénario vérifie les COMMANDES générées (--model de chaque tentative) et le
nombre EXACT de tentatives, pas seulement le verdict final. Aucun appel
réseau : `_run_ai` est patché par un exécuteur scripté."""
from __future__ import annotations

import contextlib
import logging
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from opencode_pipeline import model_fallback, pipeline
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.config_check import check_model_fallback
from opencode_pipeline.git_ops import redact_text
from opencode_pipeline.model_fallback import (
    DEFAULT_FALLBACK_CATEGORIES,
    FallbackPolicy,
    classify_model_failure,
    plan_next,
    policy_from_config,
)
from opencode_pipeline.opencode_runner import run_task

PRINCIPAL = "opencode/qwen3.8-flash"
SECONDAIRE = "opencode/deepseek-v4.1-flash-free"
TERCIAIRE = "opencode/glm-5.3-flash-free"


@pytest.fixture
def cfg(tmp_path):
    data = tmp_path / "data"
    (data / "todo-frontend").mkdir(parents=True)
    return Config(repos=[RepoConfig("todo-frontend", "angular")], data_dir=data,
                  state_dir=tmp_path / "state", gitlab_token="t",
                  telegram_bot_token="t", telegram_chat_id="1",
                  tasks_project="fake/tasks", secret_scan_enabled=False)


@pytest.fixture
def politique():
    """Politique de test : budgets courts, attentes quasi nulles (pas de sommeil réel)."""
    return FallbackPolicy(
        models=(SECONDAIRE, TERCIAIRE), max_attempts_per_model=2,
        max_retries_transient=1, backoff_base_sec=0.01, backoff_max_sec=0.02,
        rate_limit_wait_sec=0.01,
    )


class ExecuteurSimule:
    """Exécuteur OpenCode simulé : script de (sortie, code | « TIMEOUT ») par
    appel, commandes capturées. Aucun réseau, aucun sous-processus."""

    def __init__(self, script: list[tuple[str, object]]):
        self.script = list(script)
        self.modeles: list[str] = []
        self.cmds: list[list[str]] = []

    def __call__(self, cmd: list[str], **kwargs):
        self.cmds.append(list(cmd))
        self.modeles.append(cmd[cmd.index("--model") + 1])
        sortie, code = self.script.pop(0)
        if sortie:
            kwargs["stdout"].write(sortie)
        if code == "TIMEOUT":
            raise subprocess.TimeoutExpired(cmd, 10)
        return subprocess.CompletedProcess(cmd, int(code), stdout="", stderr="")


@contextlib.contextmanager
def dossier_temporaire(tmp: Path | None):
    if tmp is not None:
        yield tmp
        return
    with tempfile.TemporaryDirectory() as t:
        yield Path(t)


def executer(
    monkeypatch, exe: ExecuteurSimule, politique_: FallbackPolicy | None,
    tmp: Path | None = None, max_tries: int = 1, on_attempt=None,
) -> tuple[int, dict, str]:
    """run_task sur exécuteur simulé ; retourne (code, rapport, CONTENU du log)."""
    with dossier_temporaire(tmp) as dossier:
        log = dossier / "run.log"
        rapport = model_fallback.new_report(PRINCIPAL, politique_)
        code, _ = run_task(
            dossier, "prompt de test", PRINCIPAL, 10, log,
            fallback=politique_, fallback_report=rapport,
            max_tries=max_tries, on_attempt=on_attempt,
        )
        return code, rapport, log.read_text("utf-8")


def sans_sommeils(monkeypatch) -> list[float]:
    """Remplace time.sleep par un enregistreur (aucune attente réelle).

    Lot 111 : la capture est resserrée aux sommeils demandés par le CODE DU
    PROJET (paquet opencode_pipeline). time.sleep est un attribut de module
    global : la capture historique (sommeils.append) enregistrait les sommeils
    de TOUT le process, y compris ceux d'un thread tertiaire (dépendance,
    infrastructure) qui passerait par là pendant la fenêtre du test. Sur le
    job CI « pytest (logique métier) » (état lot 110), un sommeil parasite de
    0.001 s s'est ainsi intercalé avant l'attente attendue (5.0) et a fait
    échouer test_12 alors qu'aucun code du projet n'avait changé — constat run
    GitHub : « At index 0 diff: 0.001 != 5.0 » ; code, dépendances épinglées
    (requirements-dev.lock) et pytest 9.0.3 prouvés propres en local (suite
    complète verte en 9.0.2 comme en 9.0.3), défaut non reproductible.

    Le filtre par pile d'appel ne MASQUE rien : un sommeil demandé par
    opencode_pipeline reste compté exactement comme avant (le contrat reste
    armé — test_12 et test_13 vérifient toujours [5.0]) ; chaque sommeil
    ignoré est imprimé avec sa pile d'appel (pytest n'affiche la sortie que
    du test en échec : silence en vert, diagnostic complet en rouge — si un
    jour le parasite vient du paquet lui-même, le log CI nomme son appelant)."""
    sommeils: list[float] = []
    paquet = Path(model_fallback.__file__).resolve().parent

    def _enregistreur(secondes: float) -> None:
        frame = sys._getframe(1)
        parcouru = frame
        while parcouru is not None:
            fichier = parcouru.f_code.co_filename
            if fichier and Path(fichier).resolve().is_relative_to(paquet):
                sommeils.append(secondes)
                return
            parcouru = parcouru.f_back
        pile = []
        while frame is not None and len(pile) < 6:
            code = frame.f_code
            pile.append(f"{code.co_filename}:{code.co_firstlineno} ({code.co_name})")
            frame = frame.f_back
        print(
            f"[lot111] sommeil ignoré (hors paquet pipeline) : {secondes}s — pile : "
            + " <- ".join(pile)
        )

    monkeypatch.setattr("opencode_pipeline.opencode_runner.time.sleep", _enregistreur)
    return sommeils


# ------------------------------------------------- classification (unitaires)

@pytest.mark.parametrize("code,texte,attendu", [
    (1, "402 Upstream request failed: Insufficient account funds", "credits"),
    (1, "HTTP 402 Payment Required", "credits"),
    (1, "quota exhausted for this account", "credits"),
    (1, "status 429: too many requests", "rate_limit"),
    (1, "RESOURCE_EXHAUSTED: resource exhausted", "rate_limit"),
    (1, "HTTP 500 Internal Server Error", "transient_server"),
    (1, "Unexpected server error, please retry", "transient_server"),
    (1, "status 401 Unauthorized: invalid api key", "auth"),
    (1, "Error: model not found: opencode/qwen3.8-flash", "model_unavailable"),
    (1, "status 404", "model_unavailable"),
    (1, "required to use the free tier for this model", "model_unavailable"),
    (75, "Upstream authentication failed", "upstream_auth"),
    (1, "Upstream authentication failed", "upstream_auth"),
    (1, "chaos total sans aucun motif connu", "unknown"),
    (0, "", "unknown"),
])
def test_classification_8_categories(code, texte, attendu):
    """Classification explicite (mission §4) : chaque catégorie reconnue par
    ses motifs — code de sortie + motifs contextuels, jamais un nombre isolé."""
    assert classify_model_failure(code, texte) == attendu


def test_classification_timeout_par_code_sortie():
    """Le timeout est porté par le CODE DE SORTIE 124 (notre tueur local),
    pas par le texte — un 124 sans texte reste « timeout »."""
    assert classify_model_failure(124, "") == "timeout"
    assert classify_model_failure(124, "n'importe quoi") == "timeout"


def test_priorite_credits_avant_rate_limit():
    """« quota exhausted » = crédits (un quota de compte ne se lève pas en
    quelques secondes) ; « resource exhausted » = limite de débit (formulation
    429 de Google) — la priorité credits > rate_limit tranche l'ambiguïté."""
    assert classify_model_failure(1, "quota exhausted") == "credits"
    assert classify_model_failure(1, "resource exhausted") == "rate_limit"


# ------------------------------------------------- planification (unitaires)

def test_plan_bascule_immediate_sans_reessai(politique):
    """402/crédits, auth, modèle indisponible, upstream auth : UNE tentative
    par modèle puis bascule — « ne pas réessayer inutilement le même modèle »."""
    for categorie in ("credits", "auth", "model_unavailable", "upstream_auth"):
        action, attente, raison = plan_next(categorie, 1, politique)
        assert action == "next_model", categorie
        assert attente == 0.0
        assert "suivant" in raison


def test_plan_rate_limit_progressif_puis_bascule():
    """429 : attente progressive (doublée, plafonnée) puis essai même-modèle,
    jusqu'au budget, puis modèle suivant."""
    politique = FallbackPolicy(models=(SECONDAIRE,), max_attempts_per_model=2,
                               rate_limit_wait_sec=0.01, backoff_base_sec=0.01)
    action, attente, _ = plan_next("rate_limit", 1, politique)
    assert action == "retry_same" and attente == pytest.approx(0.01)
    action, attente, _ = plan_next("rate_limit", 2, politique)
    assert action == "next_model" and attente == 0.0
    # progression et plafond sur une politique lisible
    grosse = FallbackPolicy(models=("x",), max_attempts_per_model=4,
                            rate_limit_wait_sec=30, backoff_max_sec=60,
                            backoff_base_sec=5)
    assert plan_next("rate_limit", 1, grosse)[1] == 30.0
    assert plan_next("rate_limit", 2, grosse)[1] == 60.0    # doublé
    assert plan_next("rate_limit", 3, grosse)[1] == 60.0    # plafonné (120 -> 60)


def test_plan_transient_backoff_borne_par_retries(politique):
    """5xx : budget effectif = min(attempts, 1 + retries) avec backoff, puis
    modèle suivant (mission §4 : « nombre limité de tentatives avec backoff »)."""
    action, attente, _ = plan_next("transient_server", 1, politique)
    assert action == "retry_same" and attente == pytest.approx(0.01)
    action, _, _ = plan_next("transient_server", 2, politique)
    assert action == "next_model"
    stricte = FallbackPolicy(models=("x",), max_attempts_per_model=2,
                             max_retries_transient=0)
    assert plan_next("transient_server", 1, stricte)[0] == "next_model"


def test_plan_unknown_jamais_de_fallback(politique):
    """Erreur inconnue : sémantique historique (essais même-modèle), puis ARRÊT
    — jamais de modèle suivant (mission §4 : « autres erreurs : politique
    explicite », pas de supposition de récupérabilité)."""
    action, attente, _ = plan_next("unknown", 1, politique)
    assert action == "retry_same"
    action, _, raison = plan_next("unknown", 2, politique)
    assert action == "stop" and "fallback non autorisé" in raison
    assert "unknown" not in politique.categories


# ------------------------------------------------- 1. succès du modèle principal

def test_1_succes_principal_aucun_fallback(monkeypatch, politique, tmp_path):
    """Mission 1 : succès du principal dès la première tentative — un seul
    appel, aucun fallback, rapport succès sur le modèle principal."""
    exe = ExecuteurSimule([("", 0)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, rapport, log = executer(monkeypatch, exe, politique, tmp=tmp_path)
    assert code == 0
    assert exe.modeles == [PRINCIPAL]
    assert rapport["success"] is True and rapport["attempts"] == 1
    assert rapport["model"] == PRINCIPAL
    assert rapport["error"] is None
    assert "=== [FALLBACK]" not in log and "=== [RETRY]" not in log
    # la commande générée est bien `opencode run --model <modèle> ... -- <prompt>`
    # (lot 82 : le prompt passe EN DERNIER, après « -- », jamais parseable comme option)
    assert exe.cmds[0][:3] == ["opencode", "run", "--model"]
    assert exe.cmds[0][-2:] == ["--", "prompt de test"]


# ------------------------------------------------- 2. 402 : passage immédiat

def test_2_erreur_402_passe_au_suivant_immediatement(monkeypatch, politique, tmp_path):
    """Mission 2 : 402/crédits insuffisants — PAS de réessai du même modèle,
    passage immédiat au suivant (1 tentative par modèle, zéro attente)."""
    exe = ExecuteurSimule([
        ("402 Upstream request failed: Insufficient account funds", 1),
        ("", 0),
    ])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    sommeils = sans_sommeils(monkeypatch)
    code, rapport, log = executer(monkeypatch, exe, politique, tmp=tmp_path)
    assert code == 0
    assert exe.modeles == [PRINCIPAL, SECONDAIRE]       # exact : 1 essai par modèle
    assert sommeils == []                               # bascule immédiate, aucune attente
    assert rapport["success"] and rapport["attempts"] == 2
    assert rapport["per_attempt"][0]["category"] == "credits"
    assert rapport["per_attempt"][0]["exit_code"] == 1
    assert rapport["model"] == SECONDAIRE
    assert "=== [FALLBACK]" in log                      # bascule tracée dans le log


# ------------------------------------------------- 3. 429 : politique configurée

def test_3_erreur_429_attend_puis_bascule(monkeypatch, tmp_path):
    """Mission 3 : 429 — attente progressive sur le même modèle (budget 3 :
    30 s puis 60 s, doublée), puis bascule vers le secours qui réussit."""
    large = FallbackPolicy(models=(SECONDAIRE, TERCIAIRE), max_attempts_per_model=3,
                           max_retries_transient=2, rate_limit_wait_sec=30,
                           backoff_base_sec=5, backoff_max_sec=60)
    exe = ExecuteurSimule([
        ("status 429 too many requests", 1),
        ("status 429 too many requests", 1),
        ("status 429 too many requests", 1),
        ("", 0),
    ])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    sommeils = sans_sommeils(monkeypatch)
    code, rapport, log = executer(monkeypatch, exe, large, tmp=tmp_path)
    assert code == 0
    assert exe.modeles == [PRINCIPAL, PRINCIPAL, PRINCIPAL, SECONDAIRE]
    assert sommeils == [30.0, 60.0]                     # progressive, doublée, plafonnée
    assert rapport["per_attempt"][0]["category"] == "rate_limit"
    assert "=== [RETRY]" in log and "=== [FALLBACK]" in log


# ------------------------------------------------- 4. 5xx : retries limités

def test_4_serveur_temporaire_retries_limites_puis_fallback(monkeypatch, politique, tmp_path):
    """Mission 4 : 5xx — retries BORNÉS avec backoff sur le même modèle
    (min(attempts, 1+retries) = 2 ici), puis fallback, puis succès."""
    exe = ExecuteurSimule([
        ("HTTP 500 Internal Server Error", 1),
        ("HTTP 500 Internal Server Error", 1),
        ("", 0),
    ])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    sommeils = sans_sommeils(monkeypatch)
    code, rapport, _ = executer(monkeypatch, exe, politique, tmp=tmp_path)
    assert code == 0
    assert exe.modeles == [PRINCIPAL, PRINCIPAL, SECONDAIRE]   # exact : 2 essais puis bascule
    assert sommeils == [pytest.approx(0.01)]           # UNE attente de backoff (avant l'essai 2)
    assert rapport["per_attempt"][0]["category"] == "transient_server"
    assert rapport["attempts"] == 3


def test_5xx_retries_zero_une_seule_tentative_par_modele(monkeypatch, tmp_path):
    """max_retries_transient=0 : un 5xx ne donne qu'UNE tentative par modèle
    (min(attempts, 1+0)) — le budget « attempts » reste le plafond."""
    stricte = FallbackPolicy(models=(SECONDAIRE,), max_attempts_per_model=2,
                             max_retries_transient=0, backoff_base_sec=0.01)
    exe = ExecuteurSimule([("HTTP 503", 1), ("", 0)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, rapport, _ = executer(monkeypatch, exe, stricte, tmp=tmp_path)
    assert code == 0 and exe.modeles == [PRINCIPAL, SECONDAIRE]
    assert rapport["attempts"] == 2


# ------------------------------------------------- 5. timeout

def test_5_timeout_processus_arrete_puis_politique(monkeypatch, politique, tmp_path):
    """Mission 5 : timeout — l'exécuteur simule l'arrêt du processus
    (TimeoutExpired : groupe tué, exit 124, procgroup ayant vérifié l'arrêt) ;
    la politique s'applique : essais même-modèle jusqu'au budget puis bascule."""
    exe = ExecuteurSimule([("", "TIMEOUT"), ("", "TIMEOUT"), ("", 0)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, rapport, log = executer(monkeypatch, exe, politique, tmp=tmp_path)
    assert code == 0
    assert exe.modeles == [PRINCIPAL, PRINCIPAL, SECONDAIRE]   # budget 2 sur le principal
    assert rapport["per_attempt"][0]["category"] == "timeout"
    assert rapport["per_attempt"][0]["exit_code"] == 124
    assert "[TIMEOUT] la tâche a dépassé le délai imparti" in log
    assert "=== [FALLBACK]" in log


def test_timeout_requiert_le_budget_avant_la_bascule(monkeypatch, politique, tmp_path):
    """Un timeout isolé ne bascule PAS tout de suite : le budget même-modèle
    (2 ici) est consommé avant la bascule — sémantique historique préservée."""
    exe = ExecuteurSimule([("", "TIMEOUT"), ("", 0)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, rapport, _ = executer(monkeypatch, exe, politique, tmp=tmp_path)
    assert code == 0
    assert exe.modeles == [PRINCIPAL, PRINCIPAL]       # retry même modèle, succès
    assert rapport["attempts"] == 2 and rapport["model"] == PRINCIPAL


# ------------------------------------------------- 6. erreur d'authentification

def test_6_erreur_auth_sans_boucle_de_retries(monkeypatch, politique, tmp_path):
    """Mission 6 : auth (401/clé refusée) — UNE tentative par modèle, aucune
    boucle de retries, passage au suivant (clé provider-spécifique) ; si la
    clé est globalement mauvaise, la chaîne s'épuise SANS boucle."""
    exe = ExecuteurSimule([("status 401 Unauthorized: invalid api key", 1)] * 3)
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, rapport, _ = executer(monkeypatch, exe, politique, tmp=tmp_path)
    assert code != 0
    assert exe.modeles == [PRINCIPAL, SECONDAIRE, TERCIAIRE]   # 1 essai par modèle, aucun retry
    assert rapport["success"] is False
    assert rapport["error"]["category"] == "auth"


def test_auth_exclue_des_categories_arret_sans_bascule(monkeypatch, tmp_path):
    """auth EXCLUE de la politique (catégories explicites) : arrêt immédiat,
    ni retry même-modèle ni bascule (répétition inutile)."""
    sans_auth = FallbackPolicy(
        models=(SECONDAIRE, TERCIAIRE), max_attempts_per_model=2,
        categories=DEFAULT_FALLBACK_CATEGORIES - {"auth"})
    exe = ExecuteurSimule([("status 403 Forbidden", 1)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, rapport, log = executer(monkeypatch, exe, sans_auth, tmp=tmp_path)
    assert code != 0
    assert exe.modeles == [PRINCIPAL]                  # un seul appel, arrêt net
    assert "=== [FALLBACK]" not in log
    assert rapport["attempts"] == 1


# ------------------------------------------------- 7. tous les modèles échouent

def test_7_tous_les_modeles_echouent_echec_final_signale(monkeypatch, politique, tmp_path):
    """Mission 7 : toute la chaîne échoue — l'échec final est signalé (code
    non nul), le rapport porte le DERNIER modèle, le total de tentatives et la
    dernière erreur, et le tout est BORNÉ (chaîne × budget = 6 ici)."""
    exe = ExecuteurSimule([("HTTP 503 Service Unavailable", 1)] * 6)
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, rapport, log = executer(monkeypatch, exe, politique, tmp=tmp_path)
    assert code != 0
    assert len(exe.modeles) == 6                       # 3 modèles × budget 2 : BORNE exacte
    assert rapport["success"] is False and rapport["attempts"] == 6
    assert rapport["model"] == TERCIAIRE
    assert rapport["error"]["category"] == "transient_server"
    assert rapport["chain"] == [PRINCIPAL, SECONDAIRE, TERCIAIRE]
    assert rapport["per_attempt"][-1]["model"] == TERCIAIRE
    assert log.count("=== [FALLBACK]") == 2            # deux bascules tracées


# ------------------------------------------------- 8. secours indisponible

def test_8_modele_secours_indisponible_passage_au_suivant(monkeypatch, politique, tmp_path):
    """Mission 8 : le premier secours est indisponible (« model not found ») —
    une tentative, puis passage au secours suivant qui réussit."""
    exe = ExecuteurSimule([
        ("402 Upstream request failed: Insufficient account funds", 1),
        ("Error: model not found: " + SECONDAIRE, 1),
        ("", 0),
    ])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    code, rapport, _ = executer(monkeypatch, exe, politique, tmp=tmp_path)
    assert code == 0
    assert exe.modeles == [PRINCIPAL, SECONDAIRE, TERCIAIRE]
    assert rapport["success"] and rapport["attempts"] == 3
    assert rapport["per_attempt"][1]["category"] == "model_unavailable"
    assert rapport["model"] == TERCIAIRE


# ------------------------------------------------- 9. configuration invalide

def _config_avec_env(cfg, monkeypatch, **env):
    for cle, valeur in env.items():
        monkeypatch.setenv(cle, valeur)
    return Config(repos=[RepoConfig("todo-frontend", "angular")], data_dir=cfg.data_dir,
                  gitlab_token="t", telegram_bot_token="t", telegram_chat_id="1",
                  tasks_project="fake/tasks", secret_scan_enabled=False)


def test_9_config_active_sans_chaine_refusee(monkeypatch, cfg):
    """Mission 9 : fallback activé + chaîne vide — le démarrage est REFUSÉ
    (Config fail-closed, message citant les variables)."""
    monkeypatch.delenv("MODEL_FALLBACK_CHAIN", raising=False)
    with pytest.raises(ValueError, match="MODEL_FALLBACK_CHAIN"):
        _config_avec_env(cfg, monkeypatch, MODEL_FALLBACK_ENABLED="true")


def test_9_config_categorie_inconnue_refusee(monkeypatch, cfg):
    """Mission 9 : catégorie inconnue dans MODEL_FALLBACK_CATEGORIES — refusée
    au démarrage, message citant la variable."""
    with pytest.raises(ValueError, match="MODEL_FALLBACK_CATEGORIES"):
        _config_avec_env(cfg, monkeypatch, MODEL_FALLBACK_ENABLED="true",
                         MODEL_FALLBACK_CHAIN=SECONDAIRE,
                         MODEL_FALLBACK_CATEGORIES="credits,inconnu_au_bataillon")


def test_9_config_bornes_incoherentes_refusees(monkeypatch, cfg):
    """Mission 9 : bornes incohérentes (budget 0, retries négatif, backoffs
    nuls/négatifs, doublon de chaîne) — chaque cas refuse le démarrage."""
    cas = [
        {"MODEL_FALLBACK_MAX_ATTEMPTS_PER_MODEL": "0"},
        {"MODEL_FALLBACK_MAX_RETRIES_TRANSIENT": "-1"},
        {"MODEL_FALLBACK_BACKOFF_BASE_SEC": "0"},
        {"MODEL_FALLBACK_BACKOFF_MAX_SEC": "-5"},
        {"MODEL_FALLBACK_RATE_LIMIT_WAIT_SEC": "-1"},
        {"MODEL_FALLBACK_CHAIN": f"{SECONDAIRE},{SECONDAIRE}"},
    ]
    for extra in cas:
        env = {"MODEL_FALLBACK_ENABLED": "true",
               "MODEL_FALLBACK_CHAIN": f"{SECONDAIRE},{TERCIAIRE}"}
        env.update(extra)
        with pytest.raises(ValueError):
            _config_avec_env(cfg, monkeypatch, **env)


def test_9_chaine_vide_sans_activation_acceptee(cfg):
    """Mission 9 (symétrique) : chaîne vide + fallback DÉSACTIVÉ = état par
    défaut parfaitement valide (comportement historique)."""
    assert cfg.model_fallback_enabled is False
    assert cfg.model_fallback_chain == []
    assert policy_from_config(cfg) is None
    assert set(cfg.model_fallback_categories) == set(DEFAULT_FALLBACK_CATEGORIES)


def test_9_timeout_vide_reprend_le_timeout_appelant(cfg):
    """MODEL_FALLBACK_TIMEOUT_SEC vide : le timeout de l'APPELANT s'applique
    (aucun second mécanisme de timeout concurrent)."""
    base = cfg
    base.model_fallback_enabled = True
    base.model_fallback_chain = [SECONDAIRE]
    politique = policy_from_config(base)
    assert politique is not None and politique.timeout_sec is None


# ------------------------------------------------- 10. anti-boucle / bornes

def test_10_erreur_inconnue_borne_meme_modele_sans_bascule(monkeypatch, politique, tmp_path):
    """Mission 10 : une erreur SANS motif connu n'est jamais basculée — le
    budget même-modèle (2) est consommé puis l'échec final est prononcé ; la
    borne globale reste chaîne × budget mais n'est JAMAIS atteinte par des
    bascules (aucune boucle infinie possible, dans aucun cas)."""
    exe = ExecuteurSimule([("chaos permanent", 1)] * 100)   # script sur-abondant
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    sommeils = sans_sommeils(monkeypatch)
    code, rapport, log = executer(monkeypatch, exe, politique, tmp=tmp_path)
    assert code != 0
    assert len(exe.modeles) == 2                       # budget même-modèle, AUCUNE bascule
    assert sommeils == [pytest.approx(0.01)]           # une seule attente inter-essais
    assert len(exe.script) == 98                       # le surplus n'a JAMAIS été consommé
    assert "=== [FALLBACK]" not in log
    assert rapport["error"]["category"] == "unknown"


def test_10_erreurs_lancement_ni_reessai_ni_bascule(monkeypatch, politique, tmp_path):
    """`opencode` introuvable (127) : ni retry ni bascule — le problème n'est
    pas le modèle, la chaîne s'arrête net."""
    exe = ExecuteurSimule([])

    def lancement_impossible(cmd, **kwargs):
        exe.modeles.append(cmd[cmd.index("--model") + 1])
        raise FileNotFoundError("opencode")

    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", lancement_impossible)
    code, rapport, log = executer(monkeypatch, exe, politique, tmp=tmp_path)
    assert code == 127
    assert exe.modeles == [PRINCIPAL]                  # un seul appel
    assert rapport["attempts"] == 1
    assert "=== [FALLBACK]" not in log


# ------------------------------------------------- 11. propagation du diagnostic

def test_11_rapport_structure_complet(monkeypatch, politique, tmp_path):
    """Mission 11 : le rapport structuré porte succès/échec, modèle final, le
    nombre de tentatives, la trace par tentative (modèle, code, durée,
    catégorie) et la dernière erreur AVEC extrait redigé ; on_attempt reçoit
    la numérotation globale et la borne chaîne × budget."""
    token_factice = "ghp_" + "a" * 36
    exe = ExecuteurSimule([
        ("402 Upstream request failed: Insufficient account funds " + token_factice, 1),
        ("", 0),
    ])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    etapes: list[tuple[int, int, int, float, str]] = []
    code, rapport, _ = executer(monkeypatch, exe, politique, tmp=tmp_path,
                                on_attempt=lambda n, m, c, d, mo: etapes.append((n, m, c, d, mo)))
    assert code == 0
    assert rapport["success"] is True
    assert rapport["attempts"] == 2 and rapport["model"] == SECONDAIRE
    assert [e["model"] for e in rapport["per_attempt"]] == [PRINCIPAL, SECONDAIRE]
    assert rapport["per_attempt"][0]["category"] == "credits"
    assert rapport["per_attempt"][1]["exit_code"] == 0 and rapport["per_attempt"][1]["category"] is None
    assert isinstance(rapport["per_attempt"][0]["duration_sec"], float)
    # l'extrait d'erreur est REDIGÉ exactement comme git_ops.redact_text le fait
    assert rapport["error"]["extrait"] == redact_text(
        "402 Upstream request failed: Insufficient account funds " + token_factice)[:200]
    # on_attempt : numérotation GLOBALE + borne globale (3 modèles × budget 2)
    # lot 70 : le MODÈLE réellement utilisé est passé en 5e argument
    assert [e[:3] for e in etapes] == [(1, 6, 1), (2, 6, 0)]
    assert [e[4] for e in etapes] == [PRINCIPAL, SECONDAIRE]


class FakeGitLab:
    """Squelette minimal du sink GitLab (motif test_lot37_rate_limit)."""

    def __init__(self):
        self.statuses: list[tuple[int, str, list[str]]] = []
        self.notes: list[tuple[int, str]] = []

    def set_status(self, projet, row, statut, retirer=()):
        self.statuses.append((row, statut, list(retirer)))

    def set_status_confirmed(self, projet, row, statut, retirer=(), expected_text_fingerprint=None):
        self.statuses.append((row, statut, list(retirer)))

    def add_issue_note(self, projet, row, corps, **kwargs):
        self.notes.append((row, corps))

    def branch_head(self, projet, branche):
        return ("absent", None)


class FakeTelegram:
    def __init__(self):
        self.messages: list[str] = []

    def send(self, message, **kwargs):
        self.messages.append(message)

    def send_message(self, message, **kwargs):
        self.messages.append(message)


def test_11_pipeline_cable_le_fallback_sur_l_appel_dev(monkeypatch, cfg, caplog):
    """Mission 11 (suite) : le pipeline construit la politique depuis la config
    et la transmet à l'appel de génération (couture `_run_task_guarded`),
    puis trace la synthèse du rapport — et NE transmet RIEN quand le fallback
    est désactivé (params absents, comportement historique)."""
    cfg.model_fallback_enabled = True
    cfg.model_fallback_chain = [SECONDAIRE]
    captures: dict = {}

    def fake_run_task(repo_dir, prompt, model, timeout, log_file, **kwargs):
        captures.update(kwargs)
        captures["model"] = model
        return 0, "ok"

    monkeypatch.setattr("opencode_pipeline.pipeline.scan_repo", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "_run_task_guarded", fake_run_task)
    tache = [{"row_number": 1, "Repo": "todo-frontend", "Groupe": "",
              "Description": "tâche", "Prompt": "prompt"}]
    with caplog.at_level(logging.INFO, logger="opencode_pipeline.model_fallback"):
        pipeline._run_tasks(cfg, FakeGitLab(), FakeTelegram(), tache, ["todo-frontend"], "feat_x")
    assert captures.get("model") == cfg.model_dev
    politique = captures.get("fallback")
    assert politique is not None and politique.models == (SECONDAIRE,)
    rapport = captures.get("fallback_report")
    assert isinstance(rapport, dict) and rapport["active"] is True
    assert rapport["chain"] == [cfg.model_dev, SECONDAIRE]
    assert any("[IA][FALLBACK]" in r.getMessage() for r in caplog.records)

    # symétrique : fallback désactivé → fallback et rapport valent None (appel
    # explicitement inchangé), et aucune synthèse [IA][FALLBACK] supplémentaire
    captures.clear()
    cfg2 = Config(repos=[RepoConfig("todo-frontend", "angular")], data_dir=cfg.data_dir,
                  gitlab_token="t", telegram_bot_token="t", telegram_chat_id="1",
                  tasks_project="fake/tasks", secret_scan_enabled=False)
    monkeypatch.setattr(pipeline, "_run_task_guarded", fake_run_task)
    pipeline._run_tasks(cfg2, FakeGitLab(), FakeTelegram(), tache, ["todo-frontend"], "feat_x")
    assert captures.get("fallback") is None and captures.get("fallback_report") is None


# ------------------------------------------------- 12. non-régression sans fallback

def test_12_sans_fallback_comportement_strictement_inchange(monkeypatch, tmp_path):
    """Mission 12 : fallback désactivé (None) — la sémantique historique est
    intacte : MÊME modèle rejoué jusqu'à max_tries sur une erreur transitoire
    (attente retry_wait), marqueur [RETRY] historique, AUCUN marqueur ni
    rapport de fallback ; et fail-fast sur 429 (pas de nouvel essai)."""
    # (a) transitoire : retry même modèle avec retry_wait historique
    exe = ExecuteurSimule([("Unexpected server error", 1), ("", 0)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    sommeils = sans_sommeils(monkeypatch)
    code, rapport, log = executer(monkeypatch, exe, None, tmp=tmp_path, max_tries=2)
    assert code == 0
    assert exe.modeles == [PRINCIPAL, PRINCIPAL]       # MÊME modèle deux fois
    assert sommeils == [5.0]                           # retry_wait par défaut (PAS le backoff lot 69)
    assert "=== [RETRY]" in log and "=== [FALLBACK]" not in log
    assert rapport["active"] is False and rapport["attempts"] == 0

    # (b) 429 : fail-fast historique (un seul essai, pas de nouvel essai)
    exe2 = ExecuteurSimule([("status 429 too many requests", 1)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe2)
    sommeils2 = sans_sommeils(monkeypatch)
    code2, _, log2 = executer(monkeypatch, exe2, None, tmp=tmp_path, max_tries=2)
    assert code2 != 0
    assert exe2.modeles == [PRINCIPAL]                 # un seul essai
    assert sommeils2 == []                             # pas d'attente : arrêt fail-fast
    assert "=== [RETRY]" not in log2


def test_12_policy_from_config_active(cfg):
    """policy_from_config : None si désactivé, politique validée si activé —
    ceinture et bretelles (Config a déjà validé au démarrage)."""
    assert policy_from_config(cfg) is None
    cfg.model_fallback_enabled = True
    cfg.model_fallback_chain = [SECONDAIRE, TERCIAIRE]
    politique = policy_from_config(cfg)
    assert politique is not None
    assert politique.models == (SECONDAIRE, TERCIAIRE)
    assert politique.validate() is None
    with pytest.raises(ValueError):
        FallbackPolicy(models=()).validate()
    with pytest.raises(ValueError):
        FallbackPolicy(models=(SECONDAIRE, SECONDAIRE)).validate()


def test_12_check_config_affiche_la_politique(cfg):
    """--check-config affiche la politique résolue (non critique), activée ou
    non — l'opérateur voit ce qui se passera avant le premier run."""
    desactive = check_model_fallback(cfg)
    assert desactive.ok and "désactivé" in desactive.detail
    assert desactive.critical is False
    cfg.model_fallback_enabled = True
    cfg.model_fallback_chain = [SECONDAIRE]
    active = check_model_fallback(cfg)
    assert active.ok and "activé" in active.detail and SECONDAIRE in active.detail
    assert active.critical is False


# ------------------------------------------------- 13. capture des sommeils (lot 111)

def test_13_sommeils_hors_paquet_ignores_contrat_reste_arme(monkeypatch, tmp_path):
    """Lot 111 (constat CI « At index 0 diff: 0.001 != 5.0 » sur le job
    « pytest (logique métier) ») : un sommeil demandé par un appelant HORS du
    paquet opencode_pipeline (thread tertiaire, infrastructure) pendant la
    fenêtre du test n'est plus compté par la capture — le contrat du lot 69 ne
    peut plus être condamné par du code étranger au projet — TANDIS QUE le
    sommeil demandé par le paquet lui-même reste compté exactement comme
    avant (l'attente retry_wait historique de test_12 (a) : [5.0])."""
    # (1) appelants hors paquet — le constat CI exact (0.001 s), y compris en
    # vrai thread concurrent : ignorés et nommés sur la sortie (pytest ne la
    # montre qu'en échec : silence en vert, diagnostic complet en rouge).
    exe = ExecuteurSimule([("Unexpected server error", 1), ("", 0)])
    monkeypatch.setattr("opencode_pipeline.opencode_runner._run_ai", exe)
    sommeils = sans_sommeils(monkeypatch)
    arreter = threading.Event()

    def _thread_tertiaire():
        while not arreter.is_set():
            time.sleep(0.001)

    parasite = threading.Thread(target=_thread_tertiaire, daemon=True)
    parasite.start()
    try:
        time.sleep(0.015)          # lui-même hors paquet : ignoré aussi
        assert sommeils == []      # aucun sommeil du paquet n'a été demandé
    finally:
        arreter.set()
        parasite.join(timeout=5)

    # (2) le contrat du paquet reste armé : même scénario que test_12 (a) —
    # l'attente historique retry_wait (5.0) est comptée, le parasite non.
    code, rapport, log = executer(monkeypatch, exe, None, tmp=tmp_path, max_tries=2)
    assert code == 0
    assert exe.modeles == [PRINCIPAL, PRINCIPAL]
    assert sommeils == [5.0]       # SEUL le sommeil du code du projet est compté
    assert "=== [RETRY]" in log and "=== [FALLBACK]" not in log
    assert rapport["active"] is False and rapport["attempts"] == 0
