#!/bin/sh
# Installe le SDK Flutter dans l'image agent DEBIAN (Dockerfile.agent-flutter).
# Usage : install_flutter.sh <dossier d'installation, ex. /opt/flutter>
# Variables : FLUTTER_VERSION, FLUTTER_SHA256_AMD64 (empreinte de l'archive officielle), TARGETARCH.
# Échec FERMÉ : version/empreinte absentes, architecture non gérée, empreinte différente, SDK
# inutilisable (preuve réelle : un widget test avec MaterialApp + Scaffold).
# Empreinte : releases_linux.json (https://storage.googleapis.com/flutter_infra_release/releases/releases_linux.json),
# champ "sha256" de la release du canal stable voulu.
# Pourquoi pas Alpine : le SDK Linux est glibc ; sous musl (gcompat) les threads n'ont que 128 Ko de pile
# et l'arbre de widgets d'un MaterialApp déborde (StackOverflow dans flutter test).
set -eu

DEST="${1:?dossier d'installation requis}"
[ -n "${FLUTTER_VERSION:-}" ] || { echo "[flutter] ERREUR : FLUTTER_VERSION vide" >&2; exit 1; }
if command -v apk >/dev/null 2>&1; then
  echo "[flutter] ERREUR : base Alpine (musl) non supportée — utiliser Dockerfile.agent-flutter (Debian)" >&2; exit 1
fi
case "${TARGETARCH:-amd64}" in
  amd64) SHA="${FLUTTER_SHA256_AMD64:-}" ;;
  *) echo "[flutter] ERREUR : architecture ${TARGETARCH} non gérée (amd64 seulement)" >&2; exit 1 ;;
esac
[ -n "$SHA" ] || { echo "[flutter] ERREUR : FLUTTER_VERSION=$FLUTTER_VERSION sans FLUTTER_SHA256_AMD64" >&2; exit 1; }

URL="https://storage.googleapis.com/flutter_infra_release/releases/stable/linux/flutter_linux_${FLUTTER_VERSION}-stable.tar.xz"
ARCHIVE=/tmp/flutter.tar.xz
ok=""
for attempt in 1 2 3; do
  if curl -fsSL --retry 2 -o "$ARCHIVE" "$URL"; then ok=1; break; fi
  echo "[flutter] téléchargement en échec (essai $attempt/3)" >&2; sleep $((attempt * 5))
done
[ -n "$ok" ] || { echo "[flutter] ERREUR : $URL injoignable" >&2; exit 1; }
echo "$SHA  $ARCHIVE" | sha256sum -c - || { echo "[flutter] ERREUR : empreinte sha256 différente" >&2; exit 1; }

mkdir -p "$DEST" && tar -xJf "$ARCHIVE" -C "$DEST" --strip-components=1 && rm -f "$ARCHIVE"
# L'archive du SDK est un dépôt git (.git) appartenant à root ; le flutter lancé à l'exécution par l'utilisateur node
# l'interroge (version, canal) et git refuse sinon : « fatal: detected dubious ownership in repository at
# '/opt/flutter' » (constat réel, `flutter pub get` en échec). Exception au niveau système, pour ce seul dossier.
git config --system --add safe.directory "$DEST"
export FLUTTER_ROOT="$DEST" PATH="$DEST/bin:$PATH" PUB_CACHE=/tmp/pub-proof
export FLUTTER_SUPPRESS_ANALYTICS=true DART_SUPPRESS_ANALYTICS=true CI=true HOME=/tmp/flutter-home
mkdir -p "$HOME"
flutter --version && dart --version

# Preuve réelle (échec fermé) : un widget test avec MaterialApp + Scaffold (le cas qui débordait la pile).
PROOF=/tmp/flutter-proof
mkdir -p "$PROOF/test" && cd "$PROOF"
cat > pubspec.yaml <<'YAML'
name: proof
publish_to: none
environment:
  sdk: ">=3.0.0 <4.0.0"
dependencies:
  flutter:
    sdk: flutter
dev_dependencies:
  flutter_test:
    sdk: flutter
YAML
cat > test/proof_test.dart <<'DART'
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  testWidgets('MaterialApp et Scaffold se construisent', (tester) async {
    await tester.pumpWidget(const MaterialApp(
      home: Scaffold(body: Center(child: Text('ok'))),
    ));
    expect(find.text('ok'), findsOneWidget);
  });
}
DART
flutter pub get && flutter test --no-pub
cd / && rm -rf "$PROOF" /tmp/pub-proof /tmp/flutter-home

# Le SDK est ÉCRIT au runtime par flutter (bin/cache, mais aussi packages/flutter_tools/.dart_tool et les
# package_config des paquets du SDK : « Cannot open file ... /opt/flutter/packages/flutter_tools/.dart_tool/
# package_config.json (Read-only file system) », constat réel). Le conteneur étant en lecture seule, tout le SDK
# vit sur un volume nommé (docker-compose.flutter.yml) que Docker remplit depuis l'image au premier montage ;
# propriétaire node, dans la MÊME couche que l'extraction (pas de copie de 2,5 Go de plus dans l'image).
chown -R node:node "$DEST"
echo "[flutter] SDK $FLUTTER_VERSION installé et prouvé dans $DEST"
