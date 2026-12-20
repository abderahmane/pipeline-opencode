# V3.29-C1 — Paramétrage historique

Correctif du candidat isolé V3.15–V3.29. Pas de changement des valeurs par défaut ni de déclenchement automatique. Les outils locaux de lecture V3.16–V3.18 ne s'exécutent que sur invocation explicite; le CLI Telegram exige toujours --enable-telegram. Son objet Config est désactivé par défaut; les anciens appels explicites de BotAPI/Controller restent compatibles.

## Réglages API et CLI
- Telegram V3.15: `--confirmation-seconds` 120, `--max-message-age` 120, `--future-skew` 5, `--poll-timeout` 25, `--poll-limit` 25, `--network-timeout` 35, `--max-response-bytes` 1048576. Même objet Config pour transport et contrôleur. Le timeout réseau doit dépasser le polling. Identité, confirmation unique et checkpoint synthétique restent obligatoires.
- Performance V3.16: `--model` répétable (défaut: les trois modèles historiques), `--min-sample` 20, `--max-events` 20000, `--max-bytes` 8388608; `--days` 7 conservé. Les noms configurés sont validés et les labels HTML reflètent le seuil. Le tableau V3.23 accepte également `models` et `min_sample` via sa configuration. La mesure et le routage V3.20/V3.21/V3.26 restent limités aux modèles historiques autorisés; aucun nouveau modèle routable n'est ajouté par ce correctif.
- Architecture V3.17: `--max-files` 20000, `--max-source-bytes` 1048576, `--max-entries` 200000, `--max-total-bytes` 67108864, `--timeout-seconds` 30, `--hotspot-limit` 20. V3.25 transmet son budget total et son timeout à l'analyse de base. Les répertoires exclus et autres invariants de sécurité ne sont pas modifiés.
- Dépendances V3.18: `--max-file-bytes` 16777216, `--max-entries` 100000, `--max-files` 2000, `--max-total-bytes` 67108864, `--max-rows` 100000. Le budget individuel s'applique aussi au snapshot. Les plafonds historiques restent des bornes de sécurité. Le connecteur LIVE V3.24 conserve ses réglages existants.
- V3.19 reste un préflight historique à inventaire figé; utiliser V3.29 et le nouveau manifeste externe pour le candidat courant. Le rapport V3.29 actualise les constats mais ne certifie pas le paramétrage exhaustif.

## Réserves
Le dépôt V2 et les sources V3.8–V3.14 ne sont pas disponibles ici. Aucun raccordement réel du runner, aucune qualification LIVE, aucun audit Claude ni admission production. Les contrôles Ruff, mypy, Docker et Python 3.12 sont à exécuter sur l'environnement cible. Les configurations restent locales par module; leur centralisation et l'unification de la liste des modèles autorisés nécessitent les contrats du vrai orchestrateur.
