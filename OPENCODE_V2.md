# Pilote OpenCode V2 — migration progressive (v17)

**État : expérimental, pas de bascule en production.** La V1 (`make build`, `make test`, `make run-agent`) reste inchangée.

## Objectif et limites

- OpenCode V1 reste figé sur `opencode-ai@1.18.34`, ECC `2.2.3`, via le lockfile existant.
- Une **image distincte**, `opencode-pipeline-v2-experimental`, utilise `@opencode/cli@2.3.0` et un `OPENCODE_CONFIG_DIR` différent, sans aucun plugin ECC V1.
- Les permissions V2 sont représentées par `permissions` (`shell`, `external_directory`) et renforcées par les `policies` hard-deny. Deux sondes résolvent la vraie configuration, avec et sans `opencode.json` hostile.
- **Pas d'exécution des tâches du pipeline en V2** : les hooks/commandes ECC V1 ne sont pas portés. La V2 sert à tester le binaire et les protections uniquement.
- Les configurations OAuth ne sont pas montées dans la commande de smoke. Aucune requête de modèle n'est faite.
- Aucune preuve de fonctionnement réel sans lancer le binaire 2 dans l'image. Les tests pytest de ce patch ne le remplacent pas.

## Commandes (lorsque l'image V1 est déjà disponible)

```sh
make opencode-v2-test   # tests statiques de la migration, aucun Docker
make opencode-v2-build  # opt-in, ne pull pas l'image de base ; npm peut utiliser le réseau
make opencode-v2-smoke  # conteneur isolé, sans réseau, ni secrets, aucune tâche exécutée
```

La version est fixée par `OPENCODE_V2_VERSION` (défaut `2.3.0`). **Le pilote npm ne possède pas encore de lockfile V2 à empreintes vérifiées** : ne pas déployer l'image à ce stade.

## Retour V1

Ne rien faire : tous les targets historiques et leurs images sont inchangés. Le pilote V2 ne remplace jamais `opencode-pipeline`.

## Pour réellement migrer ensuite

1. Porter ECC 2.2.3 vers la nouvelle API des plugins V2, vérifier les hooks et les commandes `plan`, `tdd`, `code-review`, `security`, `build-fix`.
2. Verrouiller et auditer les dépendances V2, et adapter les contrôles de build/Flutter.
3. Exécuter le smoke V2 avec le vrai binaire, les tests CLI, des refus shell/external_directory réels, puis `make test`.
4. Tester OpenCode+OmniRoute sur des tâches isolées `DRY_RUN=true`, avant une activation explicite de V2 dans le service agent.

Documentation : [migration officielle](https://opencode.ai/docs/migrate-v1), [permissions V2](https://opencode.ai/docs/permissions/), [migration plugins](https://opencode.ai/docs/build/plugins/migrate-v1).
