#!/bin/sh
# --- Installation de gitleaks, résiliente aux pannes réseau du builder (lot 92) ---------------
#
# Constat réel (build de l'image durcie, étape 9/17) : « wget: bad address
# 'github.com' » à ~5 s — le DNS du builder n'a pas résolu github.com et le bloc
# d'origine mourait à la PREMIÈRE tentative de wget, silencieux (-q) et sans
# aucune piste d'action : un build de ~15 min jeté pour un aléa réseau de
# quelques secondes (le build précédent avait franchi cette même étape sans
# encombre, la panne était transitoire).
#
# Ici :
#   - réessais BORNÉS (GITLEAKS_TENTATIVES, défaut 4) espacés d'une attente
#     croissante 3 s, 6 s, 9 s… (GITLEAKS_PAUSE impose une attente fixe :
#     surcharge prévue pour les tests) — une panne qui se résorbe en quelques
#     secondes est absorbée, une panne qui persiste ne fait pas tourner le
#     build en boucle ;
#   - diagnostic complet : chaque tentative est tracée, l'échec final cite la
#     piste DNS (« bad address », « Temporary failure in name resolution ») et
#     rappelle l'échappatoire assumée (--build-arg GITLEAKS_VERSION=) ;
#   - échec FERMÉ : sans archive vérifiée, rien n'est installé et l'étape
#     échoue — le build reste rouge tant que gitleaks n'est pas installable ;
#   - la garde d'intégrité est INCHANGÉE (lot 15) : la somme sha256 de la
#     release officielle (ARG GITLEAKS_SHA256_*) doit correspondre au caractère
#     près, sinon rien n'est extrait (un échec de somme est fatal : refaire un
#     téléchargement corrompu depuis l'URL officielle ne serait pas un aléa
#     transitoire mais une altération).
#
# Échappatoire (déjà possible avant le lot, rappelée dans le diagnostic) :
#   docker build --build-arg GITLEAKS_VERSION= .   → image SANS gitleaks, assumée.
#
# Testable sans docker ni réseau : tests/test_lot92_gitleaks_reseau.py (faux
# wget piloté par compteur) et scripts/repro_lot92_gitleaks_reseau.py.
#
# Paramètres : $1 = destination (défaut /usr/local/bin) ; wget, sha256sum, tar
# et sleep sont ceux du PATH (busybox dans l'image).
set -eu

DEST="${1:-/usr/local/bin}"

if [ -z "${GITLEAKS_VERSION:-}" ]; then
  echo "gitleaks : GITLEAKS_VERSION vide — installation sautée (image sans gitleaks, assumé)." >&2
  exit 0
fi

case "${TARGETARCH:-$(uname -m)}" in
  amd64|x86_64)  a=x64;   s="${GITLEAKS_SHA256_AMD64:-}" ;;
  arm64|aarch64) a=arm64; s="${GITLEAKS_SHA256_ARM64:-}" ;;
  *) echo "gitleaks : architecture non gérée (${TARGETARCH:-$(uname -m)})" >&2; exit 1 ;;
esac
if [ -z "$s" ]; then
  echo "gitleaks : somme sha256 absente pour $a (ARG GITLEAKS_SHA256_* vide) — échec fermé." >&2
  exit 1
fi

f="gitleaks_${GITLEAKS_VERSION}_linux_${a}.tar.gz"
url="https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/${f}"
archive="${TMPDIR:-/tmp}/${f}"
max="${GITLEAKS_TENTATIVES:-4}"

ok=0
n=0
while [ "$n" -lt "$max" ]; do
  n=$((n + 1))
  echo "gitleaks : téléchargement de ${f} (tentative ${n}/${max})…"
  if wget -q -O "$archive" "$url"; then
    ok=1
    break
  fi
  echo "gitleaks : tentative ${n}/${max} en échec." >&2
  if [ "$n" -lt "$max" ]; then
    pause="${GITLEAKS_PAUSE:-$((n * 3))}"
    echo "gitleaks : nouvel essai dans ${pause} s (le DNS/réseau du builder peut être en panne quelques secondes)." >&2
    sleep "$pause"
  fi
done

if [ "$ok" -ne 1 ]; then
  {
    echo "gitleaks : téléchargement impossible après ${max} tentatives — échec fermé, aucune archive vérifiée."
    echo "  « bad address » ou « Temporary failure in name resolution » : le builder ne résout pas"
    echo "  github.com — vérifier le DNS/réseau du builder (en local : docker build --network=host),"
    echo "  ou construire SANS gitleaks en l'assumant : docker build --build-arg GITLEAKS_VERSION= ."
    echo "  (image sans le scan de secrets du diff — le pipeline le réclame avant tout push)."
  } >&2
  rm -f "$archive"
  exit 1
fi

if ! echo "${s}  ${archive}" | sha256sum -c - >/dev/null; then
  echo "gitleaks : somme sha256 invalide pour ${f} — archive corrompue ou altérée, échec fermé (rien n'est installé)." >&2
  rm -f "$archive"
  exit 1
fi

mkdir -p "$DEST"
if ! tar -xzf "$archive" -C "$DEST" gitleaks; then
  echo "gitleaks : extraction impossible — archive vérifiée mais illisible, échec fermé." >&2
  rm -f "$archive"
  exit 1
fi
rm -f "$archive"
"$DEST/gitleaks" version
