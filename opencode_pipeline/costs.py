"""Coûts mesurés des contrôles de sécurité d'un run (lot 46).

Le lot 43 consigne chaque appel IA dans le registre `ai` de l'historique, et le
lot 45 horodate les phases du run (durées des tests, de l'IA, de la publication,
lisibles dans le viewer). Les contrôles de sécurité restaient sans mesure propre :
scan AgentShield avant chaque appel IA, scan gitleaks du diff indexé, scan
opencode.json. Ce module agrège leurs durées RÉELLES (mesurées avec
time.monotonic au point d'appel) pour l'enregistrement `sec` de l'historique.

Le triptyque demandé par le lot 46 est ainsi complet, chaque poste mesuré :
- IA et revues (security/review/commit_msg incluses) : registre `ai` (lot 43) ;
- tests : phases horodatées (lot 45) ;
- contrôles de sécurité : registre `sec` (ce module).

Écriture ADDITIVE : les anciens enregistrements restent lisibles, les anciens
lecteurs ignorent ce champ. Aucun coût n'est inventé — seules des durées
mesurées ; un scan indisponible compte comme du temps passé quand même (c'est
le coût réel du contrôle dans le run)."""
from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Any

logger = logging.getLogger(__name__)

# Les trois contrôles de sécurité mesurés. Tout autre type est ignoré (une
# mesure fautive ne doit jamais casser un run) : le résumé reste un
# dictionnaire fermé sur ces clés, préfixées par _ms pour les durées.
KINDS = ("agentshield", "gitleaks", "opencode_json")

_registre: ContextVar[dict[str, Any] | None] = ContextVar("lot46_costs_registry", default=None)


def begin() -> None:
    """Ouvre le registre du run. Réinitialisation systématique : un ContextVar
    survit au run précédent dans le même processus (même motif que
    budgets.begin_ledger, qui crée toujours une instance neuve)."""
    _registre.set({
        "count": 0,
        "total_ms": 0.0,
        "by_kind": {kind: 0.0 for kind in KINDS},
    })


def record_scan(kind: str, duration_ms: float) -> None:
    """Enregistre la durée MESURÉE d'un contrôle de sécurité.

    Hors run ouvert (appel direct, test unitaire) : ignoré — la mesure ne doit
    jamais créer d'état parasite ni lever. Une durée négative ou illisible est
    ramenée à 0 : la ligne reste comptée (le contrôle a bien eu lieu)."""
    reg = _registre.get()
    if reg is None:
        return
    if kind not in KINDS:
        logger.debug("[coûts] type de contrôle inconnu ignoré : %s", kind)
        return
    try:
        duree = max(0.0, float(duration_ms))
    except (TypeError, ValueError):
        duree = 0.0
    reg["count"] += 1
    reg["total_ms"] += duree
    reg["by_kind"][kind] += duree


def scans_summary() -> dict[str, Any] | None:
    """Résumé du run : total général, nombre de contrôles, total par type
    (clé `<type>_ms`, seulement pour les types réellement mesurés).

    None : aucun contrôle mesuré — les runs sans aucun contrôle (comme les
    anciens enregistrements) ne portent pas de champ `sec`."""
    reg = _registre.get()
    if reg is None or not reg["count"]:
        return None
    summary: dict[str, Any] = {
        "total_ms": round(reg["total_ms"], 1),
        "count": reg["count"],
    }
    for kind in KINDS:
        if reg["by_kind"][kind] > 0.0:
            summary[f"{kind}_ms"] = round(reg["by_kind"][kind], 1)
    return summary


def end() -> None:
    """Ferme le registre du run (remise à None) — symétrique de begin(),
    appelé dans le finally de run_pipeline (lot 48) : le registre ne survit
    jamais au run, y compris sur KeyboardInterrupt/SystemExit. Idempotent."""
    _registre.set(None)
