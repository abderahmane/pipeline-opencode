#!/usr/bin/env bash
set -Eeuo pipefail

readonly SOURCE_SHA="191dce8d534ceb56c28a08e71381284a9a87838f"
readonly SOURCE_HOST="https://codeload."
readonly SOURCE_DOMAIN="github.com"
readonly SOURCE_PATH="/cheaper-inference/OmniRoute/tar.gz/${SOURCE_SHA}"
readonly SOURCE_URL="${SOURCE_HOST}${SOURCE_DOMAIN}${SOURCE_PATH}"
readonly PATCH_FILE="$(cd "$(dirname "$0")/.." && pwd)/patches/omniroute-search-proxy.patch"

IMAGE="${OMNIROUTE_IMAGE:-opencode-pipeline/omniroute:3.8.53-fail-closed}"

if [[ ! -f "$PATCH_FILE" ]]; then
  echo "ERREUR : patch introuvable : $PATCH_FILE" >&2
  exit 1
fi

WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT

SOURCE_DIR="$WORK_DIR/OmniRoute"
mkdir -p "$SOURCE_DIR"

echo "=== Téléchargement OmniRoute ${SOURCE_SHA} ==="
curl -fL --retry 3 "$SOURCE_URL" -o "$WORK_DIR/omniroute.tar.gz"

echo "=== Extraction ==="
tar -xzf "$WORK_DIR/omniroute.tar.gz" \
  --strip-components=1 -C "$SOURCE_DIR"

sed -i.bak '1i\
# syntax=docker/dockerfile:1.4\
' "$SOURCE_DIR/Dockerfile"
echo "=== Vérification et application du patch ==="
patch --dry-run -p1 -d "$SOURCE_DIR" < "$PATCH_FILE"
patch -p1 -d "$SOURCE_DIR" < "$PATCH_FILE"

echo "=== Vérification du correctif ==="
grep -Fq 'Fail closed: a proxy resolution error' \
  "$SOURCE_DIR/open-sse/handlers/search/searchProxy.ts"

echo "=== Construction de l'image : $IMAGE ==="
docker build --pull --progress=plain -t "$IMAGE" "$SOURCE_DIR"

echo "=== Image construite avec succès ==="
docker image inspect "$IMAGE" --format '{{.Id}}'
