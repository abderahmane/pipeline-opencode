#!/bin/sh
# --- Installation de Trivy (service scanner) ---------------------------------------------------
# Même garde que docker/install_gitleaks.sh : version ET somme sha256 EXIGÉES (build args), archive officielle
# de la release GitHub vérifiée au caractère près, échec fermé sinon. Les sommes se lisent dans
# trivy_<version>_checksums.txt de la release (https://github.com/aquasecurity/trivy/releases).
# Noms d'archive supposés : trivy_<version>_Linux-64bit.tar.gz (amd64) et trivy_<version>_Linux-ARM64.tar.gz (arm64) —
# à confirmer sur la release choisie : un 404 fait échouer le build (jamais d'installation non vérifiée).
set -eu

DEST="${1:-/usr/local/bin}"

if [ -z "${TRIVY_VERSION:-}" ]; then
  echo "trivy : TRIVY_VERSION vide — échec fermé (le service scanner n'a pas de sens sans l'outil)." >&2
  exit 1
fi

case "${TARGETARCH:-$(uname -m)}" in
  amd64|x86_64)  a=64bit; s="${TRIVY_SHA256_AMD64:-}" ;;
  arm64|aarch64) a=ARM64; s="${TRIVY_SHA256_ARM64:-}" ;;
  *) echo "trivy : architecture non gérée (${TARGETARCH:-$(uname -m)})" >&2; exit 1 ;;
esac
if [ -z "$s" ]; then
  echo "trivy : somme sha256 absente pour $a (TRIVY_SHA256_AMD64 / TRIVY_SHA256_ARM64 vide) — échec fermé." >&2
  exit 1
fi

f="trivy_${TRIVY_VERSION}_Linux-${a}.tar.gz"
url="https://github.com/aquasecurity/trivy/releases/download/v${TRIVY_VERSION}/${f}"
archive="${TMPDIR:-/tmp}/${f}"
max="${TRIVY_TENTATIVES:-4}"

ok=0
n=0
while [ "$n" -lt "$max" ]; do
  n=$((n + 1))
  echo "trivy : téléchargement de ${f} (tentative ${n}/${max})…"
  if wget -q -O "$archive" "$url"; then
    ok=1
    break
  fi
  echo "trivy : tentative ${n}/${max} en échec." >&2
  [ "$n" -lt "$max" ] && sleep "${TRIVY_PAUSE:-$((n * 3))}"
done
if [ "$ok" -ne 1 ]; then
  echo "trivy : téléchargement impossible après ${max} tentatives (DNS du builder, ou nom d'archive inexact pour cette version) — échec fermé." >&2
  rm -f "$archive"
  exit 1
fi

if ! echo "${s}  ${archive}" | sha256sum -c - >/dev/null; then
  echo "trivy : somme sha256 invalide pour ${f} — archive corrompue ou altérée, échec fermé (rien n'est installé)." >&2
  rm -f "$archive"
  exit 1
fi

mkdir -p "$DEST"
if ! tar -xzf "$archive" -C "$DEST" trivy; then
  echo "trivy : extraction impossible — archive vérifiée mais illisible, échec fermé." >&2
  rm -f "$archive"
  exit 1
fi
rm -f "$archive"
"$DEST/trivy" --version
