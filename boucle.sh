#!/usr/bin/env bash
# Passages répétés pour un type de projet : bash boucle.sh flutter [pause_en_secondes]
#   setsid nohup bash boucle.sh flutter > /workspace/boucle.log 2>&1 &
# Arrêt : pkill -f boucle.sh   (un passage en cours se termine ; docker kill du conteneur pipeline-run pour l'interrompre)
# Un type par boucle : plusieurs types = plusieurs boucles, ou un cron qui appelle passage.sh.
set -uo pipefail
cd "$(dirname "$0")"
TYPE="${1:?usage : bash boucle.sh <flutter|node|angular|spring> [pause_en_secondes]}"
PAUSE="${2:-240}"
while true; do
  echo "[boucle] $(date '+%F %T') passage $TYPE"
  bash passage.sh "$TYPE" || echo "[boucle] passage terminé avec le code $?"
  sleep "$PAUSE"
done
