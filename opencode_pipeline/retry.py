"""
Décorateur de retry générique — équivalent de `retryOnFail: true, maxTries: 3,
waitBetweenTries: 2000` utilisé sur plusieurs nodes n8n (appels GitLab et
opérations git réseau).

Fonctionne avec deux types de fonctions :
- celles qui lèvent une exception en cas d'échec (ex: requests + raise_for_status)
- celles qui retournent un objet avec un attribut `.ok` (ex: CmdResult de git_ops)

Lot 42 : temporisation progressive (backoff exponentiel) et jitter pour les
erreurs transitoires, et lecture de l'en-tête `Retry-After` d'une réponse 429
quand le serveur demande explicitement d'attendre. Par défaut (backoff_factor=1,
jitter=0, retry_after=False) le comportement historique est inchangé : attente
fixe `wait_seconds`.
"""
from __future__ import annotations

import functools
import logging
import random
import time
from collections.abc import Callable
from typing import Any, TypeVar

from opencode_pipeline.operational_limits import setting

logger = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable)

# Plafond d'une attente entre deux essais : un Retry-After très grand ou un
# backoff dérivé d'une tentative élevée ne doit jamais bloquer le pipeline
# des minutes entières (l'opérateur garde la main via les remises en file).
_MAX_WAIT_SEC = setting('retry.max_wait_sec', 60.0)


def retry_after_seconds(exc: Exception) -> float | None:
    """Secondes demandées par le serveur via l'en-tête `Retry-After` d'une
    HTTPError 429 (None sinon). Seule la forme en secondes est lue — celle de
    GitLab et de Telegram ; une valeur invalide, négative ou NaN est ignorée."""
    response = getattr(exc, "response", None)
    if response is None:
        return None
    if getattr(response, "status_code", None) != 429:
        return None
    raw = ""
    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            raw = headers.get("Retry-After") or ""
        except Exception:  # noqa: BLE001 — un en-tête exotique ne doit pas planter le retry
            return None
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if value != value or value < 0:  # NaN ou négatif : indication inexploitable
        return None
    return value


def backoff_delay(attempt: int, base: float, factor: float, jitter: float,
                  *, cap: float = _MAX_WAIT_SEC) -> float:
    """Attente avant l'essai suivant : base * factor^(tentative-1) plus un hasard
    uniforme de ±jitter (fraction de l'attente) pour désynchroniser deux workers
    qui subiraient la même panne. Toujours plafonné à `cap` secondes."""
    delay = base * (factor ** (attempt - 1))
    if jitter > 0:
        delay += random.uniform(0, jitter * delay)
    return min(delay, cap)


def retry(
    max_tries: int = 3, wait_seconds: float = 2.0,
    retry_on: Callable[[Exception], bool] | None = None,
    *,
    backoff_factor: float = 1.0,
    jitter: float = 0.0,
    retry_after: bool = False,
    retry_after_max: float = _MAX_WAIT_SEC,
) -> Callable[[F], F]:
    """retry_on : prédicat qui dit si une exception vaut un nouvel essai. None = toutes
    (comportement historique). Une exception refusée par le prédicat remonte tout de suite.

    backoff_factor > 1 : attente progressive (2 s → 4 s → 8 s...). jitter : fraction
    d'aléa ajoutée. retry_after : si l'exception porte une réponse 429 avec Retry-After,
    la temporisation demandée par le serveur remplace l'attente calculée (plafonnée à
    retry_after_max)."""
    def decorator(func: F) -> F:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            result = None
            for attempt in range(1, max_tries + 1):
                try:
                    result = func(*args, **kwargs)
                except Exception as exc:  # noqa: BLE001 — on relance après la dernière tentative
                    func_name = getattr(func, "__name__", repr(func))
                    if attempt == max_tries or (retry_on is not None and not retry_on(exc)):
                        raise
                    delay = backoff_delay(attempt, wait_seconds, backoff_factor, jitter)
                    if retry_after:
                        asked = retry_after_seconds(exc)
                        if asked is not None:
                            delay = min(asked, retry_after_max)
                            logger.warning(
                                "%s a échoué (tentative %d/%d) : HTTP 429, temporisation demandée "
                                "par le serveur (%.1fs, plafond %.0fs)",
                                func_name, attempt, max_tries, delay, retry_after_max,
                            )
                            time.sleep(delay)
                            continue
                    logger.warning(
                        "%s a échoué (tentative %d/%d) : %s — nouvel essai dans %.1fs",
                        func_name, attempt, max_tries, exc, delay,
                    )
                    time.sleep(delay)
                    continue

                # Pas d'exception : si le résultat porte un indicateur d'échec (CmdResult.ok),
                # on réessaie aussi tant qu'il reste des tentatives.
                if hasattr(result, "ok") and not result.ok and attempt < max_tries:
                    delay = backoff_delay(attempt, wait_seconds, backoff_factor, jitter)
                    logger.warning(
                        "%s a échoué (tentative %d/%d) — nouvel essai dans %.1fs",
                        getattr(func, "__name__", repr(func)), attempt, max_tries, delay,
                    )
                    time.sleep(delay)
                    continue

                return result
            return result

        return wrapper  # type: ignore[return-value]

    return decorator
