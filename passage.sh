#!/usr/bin/env bash
# Un passage du pipeline pour un type de projet (README « Déploiement »).
#   bash passage.sh flutter        # ou node, angular, spring
#
# Il lit .env.<type> (copié dans .env), s'assure que l'agent tourne avec le droit cgroup, puis lance UN passage.
# Variables facultatives :
#   PASSAGE_BUILD=1   reconstruit d'abord l'image du pipeline (make build RUNTIME=v1) et, pour flutter, celle de l'agent
#   REPOS_DIR         dossier des repos sur l'hôte (défaut ./data), lu aussi dans .env.<type>
# Un verrou (/tmp/pipeline.lock) empêche deux passages simultanés.
set -euo pipefail
cd "$(dirname "$0")"

TYPE="${1:-}"
case "$TYPE" in
  flutter|node|angular|spring) ;;
  *) echo "usage : bash passage.sh <flutter|node|angular|spring>" >&2; exit 2 ;;
esac
[ -f ".env.$TYPE" ] || { echo "Fichier .env.$TYPE introuvable : voir README « Déploiement »." >&2; exit 2; }

exec 9>/tmp/pipeline.lock
flock -n 9 || { echo "Un passage est déjà en cours : rien à faire." >&2; exit 0; }

install -m 600 ".env.$TYPE" .env
FILES="-f docker-compose.egress.yml -f docker-compose.agent.yml"
[ "$TYPE" = flutter ] && FILES="$FILES -f docker-compose.flutter.yml"

# Variable lue dans .env sans l'exécuter (pas de « source » : le fichier contient des secrets).
dotenv() { cat .env .env.agent 2>/dev/null | sed -n "s/^$1=//p" | tail -1 | tr -d '"'; }

# Dossier de l'hôte monté sur /data : permet d'afficher le chemin complet des logs et leur lien file://.
repos="${REPOS_DIR:-$(dotenv REPOS_DIR)}"
mkdir -p "${repos:-./data}"
HOST_DATA_DIR="$(cd "${repos:-./data}" && pwd)"
export HOST_DATA_DIR

if [ "${PASSAGE_BUILD:-0}" = 1 ]; then
  make build RUNTIME=v1
  [ "$TYPE" = flutter ] && docker compose $FILES build agent
fi

# Droit cgroup : sans lui l'agent refuse TOUTE commande (échec fermé, code 126). Le sous-arbre délégué doit
# appartenir à l'UID 1000 ; si ce n'est plus le cas (redémarrage, slice recréée), on rejoue make cgroup-setup.
delegue="${CGROUP_DELEGUE:-$(dotenv CGROUP_DELEGUE)}"
delegue="${delegue:-/sys/fs/cgroup/opencode-agent.slice}"
if [ "$(dotenv PIPELINE_CGROUP_REQUIRED)" != false ] && [ "$(stat -c %u "$delegue" 2>/dev/null || echo absent)" != 1000 ]; then
  echo "[passage] sous-arbre cgroup $delegue absent ou mal possédé : make cgroup-setup"
  make cgroup-setup
fi

docker compose $FILES up -d agent
exec docker compose $FILES run --rm pipeline
