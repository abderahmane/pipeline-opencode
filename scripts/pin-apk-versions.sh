#!/bin/sh
# Découvre les versions apk EXACTES actuellement disponibles dans l'image de
# base pinnée (node:24.16.0-alpine3.22), et génère la ligne `RUN apk add`
# entièrement épinglée, prête à coller dans le Dockerfile.
#
# Usage : ./scripts/pin-apk-versions.sh
#
# Nécessite Docker (utilise l'image de base réelle pour interroger le vrai
# dépôt apk à cet instant — c'est la seule façon fiable de connaître les
# versions exactes disponibles, pas de raccourci sans docker).

set -eu

BASE_IMAGE="node:24.16.0-alpine3.22@sha256:191c9f0080fcbbc6547a85dc0ff7988072214a355aabdc1d2ec55a7dae5eea8a"
PACKAGES="git tini python3 py3-pip openjdk21 maven gradle chromium ripgrep"

echo "Interrogation du dépôt apk réel via $BASE_IMAGE..." >&2

VERSIONS=$(docker run --rm "$BASE_IMAGE" sh -c "
  apk update -q >/dev/null 2>&1
  for p in $PACKAGES; do
    apk list \"\$p\" 2>/dev/null | head -1 | awk '{print \$1}' | \
      sed -E 's/^([a-zA-Z0-9_+.-]+)-([0-9][^-]*-r[0-9]+)\$/\1=\2/'
  done
")

echo "" >&2
echo "Versions trouvées :" >&2
echo "$VERSIONS" >&2
echo "" >&2
echo "Ligne à coller dans le Dockerfile (remplace le RUN apk add existant) :" >&2
echo "" >&2

printf 'RUN apk add --no-cache'
for v in $VERSIONS; do
  printf ' %s' "$v"
done
printf '\n'
