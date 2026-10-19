#!/bin/sh
# Lot 73 — vérification RÉELLE (dans Docker) du périmètre réseau du conteneur agent.
#
# Le lot 73 ferme le canal de fuite GitLab/Telegram : Squid identifie le client par son
# IP fixe (pipeline .20 / agent .30) et l'agent n'a que allowlist-agent.txt. Ce script
# exécute les sondes DEPUIS le conteneur agent et vérifie :
#   - GitLab et Telegram : REFUSÉS par le proxy (canal de fuite fermé) ;
#   - registre npm et fournisseur Anthropic : ACCEPTÉS (l'agent reste fonctionnel).
# La connexion est tentée SANS proxy (réseau interne : doit échouer) puis VIA le proxy
# (le verdict du filtre, lui, doit être explicite).
#
# Usage (sur l'hôte Docker) :  scripts/verif_egress_agent.sh
# Code 0 : périmètre conforme. Code 1 : écart — NE PAS ignorer.
set -eu

cd "$(dirname "$0")/.."

docker compose -f docker-compose.egress.yml -f docker-compose.agent.yml exec -T agent python3 - <<'PY'
import sys

from opencode_pipeline.egress import direct_connection_possible, proxy_allows

proxy = "egress-proxy:3128"
# (hôte, autorisé_via_proxy, joignable_en_direct)
attendus = [
    ("gitlab.com", False, False),
    ("api.telegram.org", False, False),
    ("registry.npmjs.org", True, False),
    ("api.anthropic.com", True, False),
]

echecs = []
for host, autorise, direct in attendus:
    via_proxy = proxy_allows(proxy, host)
    if via_proxy is not autorise:
        echecs.append(f"{host} via proxy : {via_proxy} (attendu {autorise})")
    if direct_connection_possible(host):
        echecs.append(f"{host} joignable SANS proxy : le réseau interne n'est pas en place")

if echecs:
    print("PÉRIMÈTRE AGENT NON CONFORME :")
    for e in echecs:
        print(f"  - {e}")
    sys.exit(1)
print("Périmètre réseau de l'agent conforme : GitLab/Telegram refusés, registres et "
      "fournisseurs IA autorisés, aucune route directe.")
PY
