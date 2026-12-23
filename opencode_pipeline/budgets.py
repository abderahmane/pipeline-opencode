"""Budgets IA — maîtrise des tentatives, des durées et de la consommation observable (lot 43).

Trois outils complémentaires, tous ADDITIFS au comportement existant :

1. `TaskBudget` : le budget d'UNE tâche. Durée totale configurable
   (TASK_BUDGET_TOTAL_SEC, 0 = pas de plafond supplémentaire) contrôlée avant
   chaque appel IA de développement et avant chaque correction ; le nombre de
   corrections (TEST_FIX_MAX_ATTEMPTS) et de reprises techniques
   (OPENCODE_MAX_TRIES) reste APPLIQUÉ par leurs boucles respectives — le
   budget les comptabilise et les rend traçables, il ne les duplique pas.

2. `Ledger` (registre du run, ContextVar, ouvert par begin_ledger()) : chaque
   appel IA est consigné TENTATIVE PAR TENTATIVE — action (dev, fix, revue de
   sécurité, relecture, message de commit), modèle, durée mesurée, code de
   sortie. Le résumé agrégé part dans l'historique du run (champ `ai`).

3. `stale_correction_verdict()` : détection des corrections STÉRILES de la
   boucle d'auto-correction, à partir de deux empreintes — l'erreur des tests
   (extrait envoyé à l'IA) et l'arbre git du dépôt :
   - « diff_unchanged » : la correction n'a modifié AUCUN fichier (retester
     l'identique ne peut pas donner un résultat différent) ;
   - « repetition » : même erreur ET même état de dépôt qu'un état d'échec
     déjà observé (la correction a réintroduit ou ramené le même problème).
   Un état d'échec JAMAIS vu et un diff non vide restent autorisés : la boucle
   ne s'arrête que sur une stérilité PROUVÉE, jamais sur une simple répétition
   de texte — les plafonds existants (nombre d'essais, budget de temps) bornent
   le reste.

Consommation : le CLI `opencode` n'expose NI jetons NI coût (aucune sortie
d'usage ; la sortie est du texte libre). Le pipeline n'invente donc PAS de
coût : seules les métriques réellement observables sont enregistrées (durées
mesurées, nombre d'appels et de tentatives, modèles configurés, codes de
sortie). Si le fournisseur expose un jour une consommation réelle, elle pourra
être ajoutée au registre — jamais simulée.

Changement de modèle : aucun HORS la chaîne de fallback OPTIONNELLE
(MODEL_FALLBACK_ENABLED, false par défaut — lot 69, README « Fallback
automatique de modèles »). Ni la dégradation contrôlée (fournisseur
indisponible, cf. opencode_runner.classify_provider_failure) ni l'épuisement
d'un budget ne basculent sur un autre modèle : un modèle diffèrent changerait
les garanties (comportement, règles de l'agent, permissions) et une bascule
automatique pourrait contourner des choix de sécurité. Hors fallback activé
explicitement par l'opérateur, le choix d'un modèle reste une décision
EXPLICITE de configuration (MODEL_DEV, MODEL_FIX, ECC_MODEL_*).
"""
from __future__ import annotations

import hashlib
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from opencode_pipeline.operational_limits import setting

from .config import Config

logger = logging.getLogger(__name__)


def now() -> float:
    """Horloge des budgets (time.monotonic par défaut). Point d'injection des
    tests : monkeypatcher `budgets.now` rend les scénarios de budget déterministes
    sans sommeil réel."""
    return time.monotonic()


# Actions d'appel IA consignées dans le registre (une entrée par TENTATIVE).
ACTION_DEV = "dev"                # développement d'une tâche (MODEL_DEV)
ACTION_FIX = "fix"                # correction d'auto-correction (MODEL_FIX / /build-fix)
ACTION_SECURITY = "security"      # revue de sécurité ECC (lecture seule)
ACTION_REVIEW = "review"          # relecture de code ECC (lecture seule)
ACTION_COMMIT_MSG = "commit_msg"  # message de commit Conventional Commits
ACTION_ACCEPTANCE = "acceptance"  # vérification des critères d'acceptation (lecture seule)
ACTION_DESIGN = "design"  # revue de conception avant implémentation (plan + reviewers, lecture seule)

# Raisons d'arrêt d'une boucle de correction (valeurs stables, destinées aux
# logs et aux notes d'issue).
STOP_DIFF_UNCHANGED = "diff_unchanged"   # la correction n'a rien modifié
STOP_REPETITION = "repetition"           # même erreur + même état qu'un échec déjà vu
STOP_TASK_BUDGET = "budget_tache"        # budget de durée de la tâche épuisé
STOP_TIME_BUDGET = "budget_temps"        # budget de temps cumulé des corrections épuisé

_STOP_LABELS = {
    STOP_DIFF_UNCHANGED: "une correction n'a modifié aucun fichier",
    STOP_REPETITION: "même échec réobtenu après correction (erreur et état du dépôt identiques)",
    STOP_TASK_BUDGET: "budget IA de la tâche épuisé",
    STOP_TIME_BUDGET: "budget de temps cumulé des corrections épuisé",
}


def stop_reason_label(reason: str | None) -> str:
    """Raison d'arrêt lisible pour une note d'issue ('' si aucune)."""
    if not reason:
        return ""
    return _STOP_LABELS.get(reason, reason)


def fingerprint(text: str) -> str:
    """Empreinte courte et stable d'un texte (erreur des tests, arbre git).
    Le texte est normalisé au minimum (fin de lignes) : deux exécutions du même
    échec doivent donner la même empreinte."""
    normalized = (text or "").replace("\r\n", "\n").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# Budget d'une tâche
# ---------------------------------------------------------------------------

@dataclass
class TaskBudget:
    """Budget d'une tâche : durée totale, compteurs de tentatives.

    `total_sec` None (ou 0 à la lecture de la config) = pas de plafond de durée
    supplémentaire : les plafonds par étape existants (TIMEOUT_DEV_SEC,
    TIMEOUT_TEST_SEC, TEST_FIX_MAX_TOTAL_SEC...) restent seuls actifs, comme
    avant le lot 43. Les compteurs ne DÉCIDENT que de la durée : le nombre de
    corrections et de reprises techniques est appliqué par leurs boucles
    respectives et seulement COMPTABILISÉ ici (traçabilité)."""

    row: int
    total_sec: float | None = None
    max_corrections: int = 0
    max_technical_retries: int = 1
    started: float = field(default_factory=lambda: now())
    corrections_used: int = 0
    technical_retries_used: int = 0
    ai_calls: int = 0
    ai_seconds: float = 0.0

    @classmethod
    def from_config(cls, config: Config, row: int) -> TaskBudget:
        return cls(
            row=row,
            total_sec=float(config.task_budget_total_sec) if config.task_budget_total_sec > 0 else None,
            max_corrections=config.test_fix_max_attempts,
            max_technical_retries=config.opencode_max_tries,
        )

    def elapsed_sec(self) -> float:
        return max(0.0, now() - self.started)

    def remaining_sec(self) -> float | None:
        """Secondes restantes, ou None sans plafond de durée."""
        if self.total_sec is None:
            return None
        return max(0.0, self.total_sec - self.elapsed_sec())

    def exhausted(self) -> bool:
        return self.total_sec is not None and self.elapsed_sec() >= self.total_sec

    def exhausted_reason(self) -> str | None:
        """Raison lisible si le budget est épuisé, sinon None."""
        if not self.exhausted():
            return None
        return (
            f"durée totale dépassée ({self.elapsed_sec():.0f}s >= {self.total_sec:.0f}s) "
            f"après {self.ai_calls} appel(s) IA, {self.corrections_used} correction(s), "
            f"{self.technical_retries_used} reprise(s) technique(s)"
        )

    def record_call(self, duration_sec: float, *, correction: bool = False,
                    technical_retry: bool = False) -> None:
        """Comptabilise un appel IA de la tâche (durée mesurée, jamais estimée)."""
        self.ai_calls += 1
        self.ai_seconds += max(0.0, duration_sec)
        if correction:
            self.corrections_used += 1
        if technical_retry:
            self.technical_retries_used += 1

    def summary(self) -> dict[str, Any]:
        return {
            "row": self.row,
            "total_sec": self.total_sec,
            "elapsed_sec": round(self.elapsed_sec(), 1),
            "corrections_used": self.corrections_used,
            "technical_retries_used": self.technical_retries_used,
            "ai_calls": self.ai_calls,
            "ai_seconds": round(self.ai_seconds, 1),
        }


# ---------------------------------------------------------------------------
# Registre de consommation du run (par appel, par tentative)
# ---------------------------------------------------------------------------

@dataclass
class AiCall:
    """Une tentative d'appel IA, telle qu'observée (durée mesurée autour du
    processus). Aucun champ de coût : le fournisseur n'en expose pas via
    `opencode run`, et le pipeline n'invente pas de métrique."""

    action: str
    model: str
    duration_sec: float
    exit_code: int
    attempt: int = 1          # n-ième tentative technique du MÊME appel (1, 2...)
    issue: int | None = None
    repo: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action, "model": self.model,
            "duration_sec": round(self.duration_sec, 2), "exit_code": self.exit_code,
            "attempt": self.attempt,
            "issue": self.issue, "repo": self.repo,
        }


# Au-delà, les entrées individuelles ne sont plus retenues (l'agrégat continue
# de compter) : l'historique reste borné même sur un run pathologique.
_MAX_LEDGER_CALLS = setting('budgets.max_ledger_calls', 400)

# Code de sortie d'un appel tué par NOTRE délai local (opencode_runner) : un
# timeout est identifiable dans le registre, donc corrélable côté viewer (lot 45).
TIMEOUT_EXIT_CODE = 124


@dataclass
class Ledger:
    calls: list[AiCall] = field(default_factory=list)
    truncated: bool = False

    def record(self, call: AiCall) -> None:
        if len(self.calls) >= _MAX_LEDGER_CALLS:
            self.truncated = True
            return
        self.calls.append(call)

    def summary(self) -> dict[str, Any]:
        """Agrégat écrit dans l'historique du run : totaux + détail par action.
        Seules des métriques observables figurent ici — pas de coût simulé.
        Lot 45 : les timeouts (code 124, délai local) sont comptés à part des
        autres échecs pour être affichés comme tels par le viewer."""
        by_action: dict[str, dict[str, Any]] = {}
        failed = 0
        timeouts = 0
        total_sec = 0.0
        retries = 0
        for call in self.calls:
            entry = by_action.setdefault(call.action, {
                "calls": 0, "failed": 0, "timeouts": 0, "total_sec": 0.0, "models": set(),
            })
            entry["calls"] += 1
            if call.attempt > 1:
                retries += 1
            if call.exit_code != 0:
                entry["failed"] += 1
                failed += 1
            if call.exit_code == TIMEOUT_EXIT_CODE:
                entry["timeouts"] += 1
                timeouts += 1
            entry["total_sec"] += call.duration_sec
            total_sec += call.duration_sec
            if call.model not in entry["models"]:
                entry["models"] = {*entry["models"], call.model}
        actions = {
            action: {
                "calls": entry["calls"], "failed": entry["failed"],
                "timeouts": entry["timeouts"],
                "total_sec": round(entry["total_sec"], 1),
                "models": sorted(entry["models"]),
            }
            for action, entry in sorted(by_action.items())
        }
        summary = {
            "calls": len(self.calls),
            "retries": retries,
            "failed": failed,
            "timeouts": timeouts,
            "total_sec": round(total_sec, 1),
            "by_action": actions,
        }
        if self.truncated:
            summary["truncated"] = True
        return summary


_LEDGER: ContextVar[Ledger | None] = ContextVar("pipeline_ai_ledger", default=None)


def begin_ledger() -> None:
    """Ouvre le registre du run courant — TOUJOURS une instance neuve : le
    registre est la consommation D'UN run, jamais un cumul entre runs."""
    _LEDGER.set(Ledger())


def record_ai_call(
    action: str, model: str, duration_sec: float, exit_code: int, *,
    attempt: int = 1, issue: int | None = None, repo: str | None = None,
) -> None:
    """Consigne une tentative d'appel IA dans le registre du run (no-op hors
    run : les tests unitaires qui appellent les fonctions directement
    n'écrivent rien)."""
    ledger = _LEDGER.get()
    if ledger is None:
        return
    ledger.record(AiCall(
        action=action, model=model, duration_sec=max(0.0, duration_sec),
        exit_code=exit_code, attempt=attempt, issue=issue, repo=repo,
    ))


def ledger_summary() -> dict[str, Any] | None:
    """Résumé du registre (None hors run)."""
    ledger = _LEDGER.get()
    return ledger.summary() if ledger is not None else None


def end_ledger() -> None:
    """Ferme le registre du run (remise à None). Appelé dans le `finally` de
    run_pipeline (lot 48) : le registre ne survit JAMAIS au run — y compris sur
    KeyboardInterrupt/SystemExit (remarque lot 45 : un Ctrl-C laissait la
    ContextVar ouverte et un run suivant dans le même processus aurait hérité
    du registre précédent). Idempotent par construction."""
    _LEDGER.set(None)


# ---------------------------------------------------------------------------
# Détection de corrections stériles (boucle d'auto-correction)
# ---------------------------------------------------------------------------

def stale_correction_verdict(
    seen_states: list[tuple[str, str]], error_sha: str,
    tree_before: str | None, tree_after: str | None,
) -> str | None:
    """Raison d'arrêt si la correction courante est stérile, sinon None.

    `seen_states` : les (empreinte erreur, empreinte arbre) des échecs déjà
    observés AVANT cette correction ; `error_sha` : empreinte de l'erreur des
    tests après la correction ; `tree_before`/`tree_after` : arbre git du dépôt
    juste avant/après le passage de l'IA de correction (None = photo
    indisponible : on ne conclut JAMAIS à partir de données manquantes).

    - arbre inchangé → STOP_DIFF_UNCHANGED : l'IA n'a rien modifié, retester ne
      peut pas donner un autre résultat ;
    - (erreur, arbre) déjà vu → STOP_REPETITION : la correction a ramené (ou
      laissé) le dépôt dans un état d'échec déjà traité — redemander la même
      correction sans nouvel élément est exactement ce que le budget interdit.
    """
    if tree_before is not None and tree_after is not None and tree_after == tree_before:
        return STOP_DIFF_UNCHANGED
    if tree_after is not None and (error_sha, tree_after) in seen_states:
        return STOP_REPETITION
    return None
