#!/bin/sh
# Enveloppe de la commande `flutter` du service agent : `flutter test` y reçoit --concurrency=N
# (FLUTTER_TEST_CONCURRENCY, défaut 1) quand l'appelant n'en précise pas.
#
# Pourquoi : avec la concurrence par défaut, `flutter test` reste figé dans le conteneur agent (l'outil Dart et
# frontend_server en attente, aucun flutter_tester lancé) ; avec --concurrency=1 la suite passe en environ une
# minute. L'IA lance elle-même `flutter test` : sans cette enveloppe, le pipeline ne contrôlerait que SES appels.
# Le mécanisme exact du blocage n'est pas établi ; ceci contourne le symptôme observé.
real=/opt/flutter/bin/flutter
if [ "$1" = "test" ]; then
  for arg in "$@"; do
    case "$arg" in --concurrency*|-j*) exec "$real" "$@";; esac
  done
  shift
  exec "$real" test "--concurrency=${FLUTTER_TEST_CONCURRENCY:-1}" "$@"
fi
exec "$real" "$@"
