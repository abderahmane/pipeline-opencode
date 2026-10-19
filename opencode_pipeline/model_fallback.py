"""Fallback automatique de modèles (lot 69) — bascule vers un modèle de secours
quand une requête OpenCode échoue pour une raison récupérable.

Mécanisme INDÉPENDANT de tout plugin externe (aucun recours à
`@smart-coders-hq/opencode-model-fallback` ni à un mécanisme équivalent) : la
chaîne de modèles, la politique par catégorie d'erreur et les limites de
tentatives sont portées par la configuration du pipeline (Config, variables
`MODEL_FALLBACK_*`, README « Fallback automatique de modèles »).

Désactivé par défaut (MODEL_FALLBACK_ENABLED=false) : sans fallback, le
comportement de `opencode_runner.run_task` est strictement inchangé.

Classification des échecs (classify_model_failure) — 8 catégories explicites
et testables, par ordre de priorité :

  1. timeout          : exit 124 — NOTRE timeout local a tué le groupe de
                        processus (procgroup a vérifié l'arrêt : SIGTERM, grâce,
                        SIGKILL) ; le provider n'a pas répondu à temps.
  2. upstream_auth    : exit 75 ou « Upstream authentication failed » — le jeton
                        amont de la passerelle IA de test est refusé ; problème
                        de la ROUTE fournisseur, pas de notre configuration.
  3. credits          : 402 / crédits insuffisants / quota épuisé (motifs
                        « insufficient ... funds/credits/balance », « payment
                        required », « quota exceeded/exhausted », « 402 »
                        contexté) — réessayer le MÊME modèle ne sert à rien :
                        passage au suivant.
  4. rate_limit       : 429 / too many requests / rate limit / resource
                        exhausted — attente progressive puis nouvel essai sur
                        le même modèle, puis modèle suivant.
  5. model_unavailable: 404 / modèle inconnu / « model not found » — le modèle
                        n'existe pas (ou plus) chez le fournisseur : passage au
                        suivant sans réessai.
  6. auth             : 401/403 / unauthorized / invalid api key — clé refusée
                        par CE fournisseur : passage au suivant sans réessai
                        (une clé morte ne se répare pas en rejouant) ; si la
                        clé est globalement mauvaise, chaque modèle échouera à
                        son tour et la chaîne s'arrêtera — bornée, sans boucle.
  7. transient_server : 5xx / « Unexpected server error » / bad gateway /
                        connexion réinitialisée — nombre limité d'essais avec
                        backoff sur le même modèle, puis modèle suivant.
  8. unknown          : échec sans motif connu — PAS de supposition de
                        récupérabilité : retry même-modèle selon la sémantique
                        historique, JAMAIS de fallback (politique explicite).

LIMITES DE DÉTECTION (documentées, exigence lot 69) : opencode ne fournit PAS
le statut HTTP sous forme structurée (pas de code de sortie HTTP, pas de JSON
d'erreur exploitable de façon stable). La classification combine donc : le
CODE DE SORTIE (124 et 75 sont les seuls codes porteurs de sens Stable), puis
les MOTIFS TEXTELS de la FIN de la tentative (convention existante : seule la
fin est examinée, casse ignorée, contexte exigé pour les codes HTTP — un
nombre isolé dans la sortie de l'IA ne suffit pas). Un 402 rendu sans aucun
motif connu (message non standard, sortie vide) tombe en « unknown » : pas de
fallback automatique dans ce cas — c'est le prix de l'absence de statut
structuré, assumé et documenté. « quota exhausted/exceeded » est classé
« credits » (le quota épuisé d'un compte ne se lève pas en quelques secondes)
ALORS QUE « resource exhausted » reste « rate_limit » (formulation 429 de
Google) : la priorité credits > rate_limit tranche l'ambiguïté.

Lot 76 — la classification n'est plus leurrée par le CONTENU produit par l'IA :
les motifs textuels ne sont cherchés que dans le message d'erreur FINAL
(final_error_text : ~400 derniers caractères de la tentative, lignes
ressemblant à du code écartées — indentation, guillemets, syntaxe, diff,
préfixes pytest, URL). Un « HTTP 402 … quota exceeded » ÉCRIT DANS UN FICHIER
par l'IA (ou repris par une sortie de test) ne déclenche plus de changement de
modèle ni de remise en todo. Coût assumé : une vraie erreur fournisseur rendue
en JSON ou entre guillemets n'est plus reconnue et rejoint « unknown » —
réessai même-modèle, jamais de bascule automatique (le choix prudent).

Planification (plan_next) — fonction PURE, testable, sans horloge :
  - credits / auth / model_unavailable / upstream_auth : UNE seule tentative
    par modèle, puis modèle suivant (ou arrêt si la catégorie est exclue de la
    politique) — « éviter les répétitions inutiles » ;
  - rate_limit : jusqu'à max_attempts_per_model tentatives avec attente
    progressive (rate_limit_wait_sec doublé à chaque essai, plafonné à
    backoff_max_sec), puis modèle suivant ;
  - transient_server : jusqu'à min(max_attempts_per_model,
    1 + max_retries_transient) tentatives avec backoff exponentiel
    (backoff_base_sec doublé, plafonné), puis modèle suivant ;
  - timeout : jusqu'à max_attempts_per_model tentatives (sémantique
    historique : un 124 est déjà rejoué), puis modèle suivant ;
  - unknown : jusqu'à max_attempts_per_model tentatives même-modèle
    (sémantique historique), puis ARRÊT — jamais de modèle suivant.

Borne globale : la chaîne est finie et chaque modèle a un budget fini — le
nombre total de tentatives est ≤ len(chaîne) × max_attempts_per_model. Aucune
boucle infinie possible. Les erreurs de LANCEMENT (exit 122/126/127 : capture
tronquée, opencode inexistant/inexécutable) ne sont ni rejouées ni basculées :
le problème n'est pas le modèle.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .opencode_runner import (
    _PROVIDER_TRANSIENT_RE,
    _RATE_LIMIT_RE,
    _STATUS,
    EXIT_UPSTREAM_AUTH,
    UPSTREAM_AUTH_MARKER,
    classify_failure,
    final_error_text,
)

if TYPE_CHECKING:  # pragma: no cover - annotations seulement
    from .config import Config

logger = logging.getLogger(__name__)

# Contexte exigé pour les codes HTTP (« status 402 », « HTTP 401 ») : un nombre
# isolé dans la sortie de l'IA ne suffit pas (convention opencode_runner). Le
# 402 est aussi reconnu SANS préfixe quand il est suivi d'un motif de crédit
# (« 402 Upstream request failed: Insufficient account funds ») : le nombre
# ouvre alors la phrase, le motif textuel porte le sens.
_CREDITS_RE = re.compile(
    _STATUS + r"402\b|\b402\b\D{0,20}(?:upstream|payment|insufficient|funds)"
    r"|payment required|insufficient (?:account )?(?:funds|credits?|balance)"
    r"|out of credit|quota (?:exceeded|exhausted)",
    re.IGNORECASE,
)
_MODEL_UNAVAILABLE_RE = re.compile(
    _STATUS + r"404\b|model[ _]not[ _]found|unknown model|required to use the free tier",
    re.IGNORECASE,
)
_AUTH_RE = re.compile(
    _STATUS + r"(?:401|403)\b|unauthori[sz]ed|forbidden|invalid[ _]api[ _]key|incorrect api key",
    re.IGNORECASE,
)

# Catégories explicites (classify_model_failure) — l'ordre de classification est
# documenté en tête de module. « unknown » n'est jamais éligible au fallback.
CATEGORIES = frozenset({
    "credits", "rate_limit", "timeout", "upstream_auth",
    "model_unavailable", "auth", "transient_server", "unknown",
})
# Catégories qui autorisent le passage au modèle suivant, par défaut.
DEFAULT_FALLBACK_CATEGORIES = frozenset(CATEGORIES - {"unknown"})
# Catégories « une seule tentative par modèle » : réessayer le même modèle ne
# peut pas réussir (crédits épuisés, clé refusée, modèle inexistant, jeton
# amont de la route refusé).
_IMMEDIATE_SWITCH = frozenset({"credits", "auth", "model_unavailable", "upstream_auth"})


def classify_model_failure(exit_code: int, text: str) -> str:
    """Catégorie d'un échec d'appel OpenCode (voir la table en tête de module).

    exit_code d'abord (124/75 sont porteurs de sens), puis motifs textuels du
    message d'erreur FINAL (opencode_runner.final_error_text : fenêtre courte
    en fin de tentative, lignes ressemblant à du code écartées). Aucune
    correspondance : « unknown » (jamais supposé récupérable).

    Lot 76 : le texte produit par l'IA (code écrit, extraits de tests) ne peut
    plus faire classer un échec « credits »/« rate_limit »/etc. — un « HTTP 402
    … quota exceeded » écrit dans un fichier par l'IA ne déclenche plus de
    changement de modèle."""
    tail = final_error_text(text)
    if exit_code == 124:
        return "timeout"
    if exit_code == EXIT_UPSTREAM_AUTH or UPSTREAM_AUTH_MARKER in tail:
        return "upstream_auth"
    if _CREDITS_RE.search(tail):
        return "credits"
    if classify_failure(tail) == "rate_limit" or _RATE_LIMIT_RE.search(tail):
        return "rate_limit"
    if _MODEL_UNAVAILABLE_RE.search(tail):
        return "model_unavailable"
    if _AUTH_RE.search(tail):
        return "auth"
    if _PROVIDER_TRANSIENT_RE.search(tail):
        return "transient_server"
    return "unknown"


@dataclass(frozen=True)
class FallbackPolicy:
    """Politique de fallback (immuable, validée) — voir Config pour les variables."""

    models: tuple[str, ...]                       # modèles de SECOURS, ordonnés (sans le principal)
    max_attempts_per_model: int = 2               # budget par modèle (rate_limit/timeout/unknown)
    max_retries_transient: int = 1                # essais supplémentaires pour transient_server
    backoff_base_sec: float = 5.0                 # backoff transient/timeout : base × 2^n
    backoff_max_sec: float = 60.0                 # plafond d'une attente (toutes catégories)
    rate_limit_wait_sec: float = 30.0             # attente 429 : base progressive
    categories: frozenset[str] = DEFAULT_FALLBACK_CATEGORIES  # catégories autorisant le fallback
    timeout_sec: int | None = None                # None : timeout de l'appelant inchangé

    def validate(self) -> None:
        """ValueError citant la variable fautive si la politique est incohérente."""
        if not self.models:
            raise ValueError(
                "MODEL_FALLBACK_CHAIN : liste vide — le fallback activé exige au moins un "
                "modèle de secours (sinon laisser MODEL_FALLBACK_ENABLED=false)"
            )
        if any(not m.strip() for m in self.models):
            raise ValueError("MODEL_FALLBACK_CHAIN : nom de modèle vide dans la liste")
        if len(set(self.models)) != len(self.models):
            raise ValueError("MODEL_FALLBACK_CHAIN : doublon dans la liste de secours")
        if self.max_attempts_per_model < 1:
            raise ValueError("MODEL_FALLBACK_MAX_ATTEMPTS_PER_MODEL : doit être >= 1")
        if self.max_retries_transient < 0:
            raise ValueError("MODEL_FALLBACK_MAX_RETRIES_TRANSIENT : doit être >= 0")
        if self.backoff_base_sec <= 0 or self.backoff_max_sec <= 0:
            raise ValueError(
                "MODEL_FALLBACK_BACKOFF_BASE_SEC / MODEL_FALLBACK_BACKOFF_MAX_SEC : doivent être > 0"
            )
        if self.rate_limit_wait_sec < 0:
            raise ValueError("MODEL_FALLBACK_RATE_LIMIT_WAIT_SEC : doit être >= 0")
        if self.timeout_sec is not None and self.timeout_sec < 1:
            raise ValueError("MODEL_FALLBACK_TIMEOUT_SEC : doit être >= 1 (ou vide)")
        inconnues = sorted(self.categories - CATEGORIES)
        if inconnues:
            raise ValueError(
                "MODEL_FALLBACK_CATEGORIES : catégorie inconnue (catégories valides : "
                f"{', '.join(sorted(CATEGORIES))})"
            )

    def budget_pour(self, category: str) -> int:
        """Nombre MAXIMAL de tentatives sur UN modèle pour cette catégorie."""
        if category == "transient_server":
            return max(1, min(self.max_attempts_per_model, 1 + self.max_retries_transient))
        return self.max_attempts_per_model

    def attente_pour(self, category: str, essais_deja_faits: int) -> float:
        """Attente (s) avant le prochain essai MÊME MODÈLE (progressif, plafonné)."""
        if category == "rate_limit":
            base = self.rate_limit_wait_sec
        else:
            base = self.backoff_base_sec
        return float(min(base * (2 ** max(0, essais_deja_faits - 1)), self.backoff_max_sec))


def plan_next(
    category: str, essais_deja_faits: int, policy: FallbackPolicy,
) -> tuple[str, float, str]:
    """Décision après un échec classé — fonction PURE (pas d'horloge, pas d'I/O).

    Retourne (action, attente_s, raison) avec action parmi :
      - «retry_same»  : rejouer le MÊME modèle après attente_s ;
      - «next_model»  : passer au modèle de secours suivant (attente_s appliquée) ;
      - «stop»        : abandonner (échec final, aucune bascule)."""
    if category in _IMMEDIATE_SWITCH:
        if category in policy.categories:
            return ("next_model", 0.0,
                    f"{category} : réessayer le même modèle ne peut pas réussir, "
                    "passage au modèle suivant")
        return ("stop", 0.0,
                f"{category} : catégorie exclue du fallback, aucun réessai (répétition inutile)")
    if category == "unknown":
        if essais_deja_faits < policy.max_attempts_per_model:
            return ("retry_same", policy.attente_pour(category, essais_deja_faits),
                    "erreur inconnue : sémantique historique (même modèle), "
                    "jamais de fallback")
        return ("stop", 0.0,
                "erreur inconnue : tentatives épuisées, fallback non autorisé "
                "(pas de supposition de récupérabilité)")
    if essais_deja_faits >= policy.budget_pour(category):
        if category in policy.categories:
            return ("next_model", 0.0,
                    f"{category} : budget de tentatives épuisé sur ce modèle, "
                    "passage au suivant")
        return ("stop", 0.0,
                f"{category} : budget épuisé, catégorie exclue du fallback")
    return ("retry_same", policy.attente_pour(category, essais_deja_faits),
            f"{category} : nouvel essai sur le même modèle")


def policy_from_config(config: Config) -> FallbackPolicy | None:
    """Politique construite depuis la Config, ou None si désactivée.

    Config() a déjà validé les champs (démarrage refusé sinon) ; validate() est
    rejoué ici par ceinture et bretelles (l'appelant peut aussi construire la
    politique à la main dans les tests)."""
    if not config.model_fallback_enabled:
        return None
    policy = FallbackPolicy(
        models=tuple(config.model_fallback_chain),
        max_attempts_per_model=config.model_fallback_max_attempts_per_model,
        max_retries_transient=config.model_fallback_max_retries_transient,
        backoff_base_sec=config.model_fallback_backoff_base_sec,
        backoff_max_sec=config.model_fallback_backoff_max_sec,
        rate_limit_wait_sec=config.model_fallback_rate_limit_wait_sec,
        categories=frozenset(config.model_fallback_categories),
        timeout_sec=config.model_fallback_timeout_sec,
    )
    policy.validate()
    return policy


def new_report(primary: str, policy: FallbackPolicy | None) -> dict[str, Any]:
    """Rapport structuré vierge (exigence lot 69 : succès/échec, modèle utilisé,
    nombre de tentatives, erreur éventuelle). Rempli par run_task via
    fallback_report ; jamais lu par la logique de décision (trace seule)."""
    chain = [primary]
    if policy is not None:
        chain += list(policy.models)
    return {
        "active": policy is not None,
        "success": False,
        "model": primary,
        "attempts": 0,
        "chain": chain,
        "per_attempt": [],       # [{model, exit_code, duration_sec, category}]
        "error": None,           # {category, exit_code, extrait} du DERNIER échec
        "budget_stop": None,     # lot 70 : raison si une échéance de temps a arrêté la chaîne
    }


def log_summary(report: dict[str, Any], contexte: str) -> None:
    """Trace UNE ligne de synthèse du rapport (redigée : l'extrait d'erreur est
    passé par redact_text côté run_task ; la ligne ne porte aucun prompt)."""
    if not report.get("active"):
        return
    verdict = "succès" if report.get("success") else "échec"
    err = report.get("error") or {}
    logger.info(
        "[IA][FALLBACK] %s : %s après %d tentative(s), modèle final=%s, chaîne=%s%s",
        contexte, verdict, report.get("attempts", 0), report.get("model"),
        " → ".join(report.get("chain", [])),
        f", dernière erreur={err.get('category')}" if err else "",
    )
