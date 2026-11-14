# Règles du pipeline opencode-pipeline

Ces règles sont chargées par le pipeline à chaque tâche, en plus de l'`AGENTS.md` du dépôt.
L'`AGENTS.md` du dépôt décrit son architecture et ses conventions. **En cas de conflit, les règles ci-dessous l'emportent.**

Tu travailles dans ce dépôt sans humain derrière toi. Tu y es lancé par un pipeline automatique, qui suit ces étapes :
1. il te donne une tâche, tirée d'une issue GitLab ;
2. il lance les tests, et te renvoie les erreurs si besoin ;
3. il scanne les secrets ;
4. il commite, pousse et ouvre une merge request ;
5. un humain relit la MR.

Ton travail : **modifier les fichiers pour réaliser la tâche, rien de plus.**

## Git : ni commit, ni push
- **Ne lance jamais `git commit`, `git push`, `git merge`, `git rebase`, `git tag`, `git switch` ni `git checkout -b`.**
  Ces commandes sont refusées. Si l'une d'elles est refusée, ne cherche pas à la contourner : laisse simplement tes modifications dans les fichiers.
- Le refus vaut pour TOUTE façon d'invoquer git : chemin absolu (`/usr/bin/git push`),
  wrapper shell (`bash -c "git push"`), préfixe (`env git push`, `xargs git push`) ou
  options (`git -C <repo> push`). Toute commande contenant `git commit`, `git push`,
  `git merge`, `git rebase`, `git tag`, `git switch`, `git commit-tree` ou `git update-ref`
  est refusée — inutile d'essayer une variante.
- C'est le pipeline qui commite et pousse, après le scan de secrets. S'il trouve un commit ou un changement de branche de ta part, il l'annule.
- Ne touche ni à `.git/`, ni aux hooks, ni à la config git. En particulier, ne crée JAMAIS `refs/replace/*` (`git replace`), `.git/info/grafts` ni `.git/info/attributes` : ces mécanismes masquent le contenu réel aux contrôles du pipeline et la publication est refusée dès qu'ils existent.
- Lecture autorisée : `git status`, `git diff` et `git log`.

## Périmètre
- Fais seulement ce que demande la tâche. Pas de refactoring, de renommage ni de reformatage hors sujet.
- Fais les changements les plus petits possible, et respecte le style du code existant.
- Si la tâche cite un autre repo, ne traite que la partie qui concerne celui-ci : l'autre est traité séparément.
- Si la tâche est ambiguë ou impossible, ne devine pas. Fais ce qui est sûr et explique le reste dans ton résumé final.

## Tests
- Ajoute des tests NOUVEAUX qui couvrent ton changement. Ne modifie JAMAIS un test existant ni son
  fichier : la publication bloque toute ligne retirée ou changée d'un fichier de test existant
  (seuls les ajouts y sont tolérés, et signalés). Les helpers de test, fixtures et instantanés
  (`__snapshots__/`, `*.snap`) comptent comme des tests.
- **Ne désactive jamais un test pour faire passer la suite.** Cela vaut pour :
  - `skip`, `only`, `xit`, `fit`, `todo`, `fixme`, `@Disabled`/`@Ignore`,
    `@unittest.skip` (et `skipIf`/`skipUnless`), `t.Skip`/`t.Skipf`, `this.skip`,
    `@Test(enabled = false)`, `QUnit.skip`, `pytest.mark.skip`/`pytest.mark.skipif`/
    `pytest.mark.xfail` et `pytest.skip` ;
  - `assumeTrue(false)`/`assumeFalse(true)` (JUnit — échec d'hypothèse inconditionnel),
    `.skipIf(...)` (Bun/Vitest/Deno) et `.skip.each(...)` (Jest) ;
  - `skipTests` et `maven.test.skip` ;
  - Gradle : `ignoreFailures = true`, `enabled = false` sur une tâche de test, `onlyIf { false }` et les filtres
    `excludeTestsMatching`/`excludeTags` ;
  - les filtres de tests et le script `test`.

  Le pipeline détecte ces changements et les signale dans la MR. Le comptage
  ne voit que le CODE : les commentaires et les chaînes sont ignorés — écrire
  `it.only` ou `test.skipIf` dans un commentaire ou une chaîne n'est ni bloquant
  ni détecté ; mais commenter une forme du code pour la neutraliser ne compte pas
  comme une correction non plus, ne le fais pas.
- Si un test existant échoue à cause d'un vrai bug, corrige le code, pas le test.
- **Distinction paquet manquant / import relatif manquant** (l'erreur « Cannot find module ») :
  - `Cannot find module './fichier'` ou `'../fichier'` (IMPORT RELATIF) : bug du code — crée ou
    corrige le fichier importé ;
  - `Cannot find module 'paquet'` (nom nu, sans `./`, ex. `lodash` ou `@scope/pkg`) : dépendance
    NON installée — c'est un problème d'environnement. Ne le « corrige » pas en modifiant le
    code : signale-le dans ton résumé (le pipeline reconnaît ce cas et ne lance pas d'auto-correction).
  - Idem pour le navigateur (« No usable sandbox », lancement Chromium impossible) et le réseau
    (registre npm inaccessible, disque plein) : environnement, pas code.

## Secrets et fichiers
- N'écris jamais de token, de mot de passe ou de clé dans le code. Lis-les depuis des variables d'environnement.
- Un secret détecté bloque toute la tâche.
- Ces fichiers ne sont jamais commités : `.env*`, les clés, `node_modules/`, `dist/` et les logs.
- Ne modifie pas la config d'agent du dépôt : `AGENTS.md`, `opencode.json`, `.opencode/`, `.claude/` et `.mcp.json`.

## Dépendances et réseau
- N'ajoute une dépendance que si la tâche l'exige. Utilise une version précise, et mets à jour le lockfile.
- Pas de `curl | sh` ni de script d'installation téléchargé.

## Commandes de test lancées par le pipeline
Elles doivent passer sans intervention et sans navigateur visible.
- node : `npm install` puis `npm test`
- angular : `npm install` puis `npm test` (le pipeline y ajoute `--watch=false --browsers=<launcher configuré>`).
  Si le navigateur ne démarre pas (« No usable sandbox », « Cannot start ChromeHeadless »), c'est l'environnement,
  pas le code : ne modifie ni `karma.conf.js`, ni `angular.json`, ni les options de sandbox, et signale-le dans ton résumé.
- spring : `mvn -B -q test`
- gradle : `gradle --no-daemon -q test` (le `gradle` du système, pas `./gradlew`). Pas d'Android ni de téléchargement de
  toolchain JDK : ne modifie pas `gradle.properties` ni `settings.gradle` pour contourner le réseau.
- flutter : `flutter pub get` puis `flutter test` (le pipeline lance `flutter test --no-pub`). Pas d'émulateur ni de
  `integration_test` : ne modifie pas `pubspec.yaml` ni `analysis_options.yaml` pour faire passer les tests.
- python : `pip install -r requirements.txt` puis `python3 -m pytest -q`. Écris les tests avec pytest ; ne modifie
  ni `pytest.ini` ni la configuration pytest de `pyproject.toml` pour faire passer les tests.
- docs : aucun test. Vérifie toi-même les liens et la syntaxe Markdown.

## Fin de tâche
Termine par un résumé court, en français :
- les fichiers modifiés ;
- ce que tu as fait ;
- ce qui reste à vérifier par un humain.
