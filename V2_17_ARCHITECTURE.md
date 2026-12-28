# V2.17 — Analyse architecturale statique (candidat isolé)

Analyse locale en lecture seule d'un checkout stable, fourni par un opérateur de confiance. Aucun import/exécution des sources du dépôt, aucune installation, réseau, IA, push ni modification des fichiers analysés. La sortie JSON est créée exclusivement en mode 0600 ; choisir un répertoire de sortie privé et ne pas partager le rapport sans vérifier les noms de fichiers. Une erreur d'écriture peut laisser une sortie partielle à écarter. Ne pas analyser un checkout modifié simultanément ou contrôlé par un adversaire : ce module n'est pas une sandbox.

## Usage

```sh
python -m scripts.v2_ext_architecture --root /chemin/du/depot --output architecture.json
# Facultatif : compilateur TypeScript installé et approuvé par l'opérateur,
# hors du dépôt analysé (chemin absolu vers le fichier JS du compilateur).
python -m scripts.v2_ext_architecture --root /chemin/du/depot --output architecture-js.json --typescript-module /chemin/fiable/typescript.js
```

Python : AST, imports absolus et relatifs, layout racine/src, graphe de références uniques, composantes fortement connexes (cycles), fan-in et fan-out, 20 premiers points de couplage, anomalies de parsing et résolution. Import conditionnel compris ; import implicite des packages parents omis. La distinction module/attribut dans `from` est une heuristique. Les imports absolus inconnus peuvent être internes, standard ou externes ; aucun classement inventé. Détection non exhaustive des appels d'import dynamique. Un cycle statique n'est pas nécessairement une panne au runtime. `python_parse_complete` porte sur les fichiers inventoriés uniquement ; `python_analysis_complete` est conservateur si des références sont non résolues. `repository_analysis_complete` et `runtime_verified` sont toujours faux.

JavaScript/TypeScript : inventaire par défaut, analyse syntaxique facultative via Node et un compilateur TypeScript externe explicitement choisi. Le compilateur doit être de confiance : Node l'exécute, mais ne charge pas les sources ni la configuration du dépôt analysé. Graphe relatif par chemin exact, extension ou index unique ; imports, réexports, require et import() littéraux, imports de types inclus. Les références non littérales sont comptées ; require masqué, alias, tsconfig, package exports et résolution Node réelle non qualifiés. Aucun accès au réseau par l'outil ; la confiance dans le compilateur fourni est à la charge de l'opérateur. Échec du parseur facultatif : sortie refusée, sans rétrogradation silencieuse. Délai du sous-processus 30 s.

Limites : 20 000 fichiers source, 200 000 entrées de répertoire, 1 Mio par source, 64 Mio de sources lues au total. Liens symboliques et fichiers spéciaux exclus ; répertoires cachés exclus sauf `.opencode`, et répertoires de dépendances/build courants exclus. Les limites de fichiers/entrées provoquent un échec ; sources trop grandes ou illisibles signalées. L'analyse n'est pas une preuve de sécurité. Aucun scan de secrets, CVE, compatibilité de dépendances, qualité métier, validation de l'architecture réelle ou recommandation IA.

## Tests

```sh
python -m unittest discover -s tests -p 'test_v2_ext_*.py' -v
# Pour inclure le test avec le vrai parseur JS/TS :
V2_TEST_TYPESCRIPT=/chemin/fiable/typescript.js python -m unittest discover -s tests -p 'test_v2_ext_*.py' -v
```

Le ZIP reprend les fichiers V2.15 et V2.16 inchangés. Le patch V2.17 est uniquement additif, vérifié sur une extraction de V2.16, pas sur le dépôt complet V2.14. L'intégration de V2.8–V2.14 reste bloquée par l'absence du cumul correspondant. Ruff, mypy, Docker, Python 3.12, qualification GitHub, régression exhaustive V1/V2, audit Claude et validation LIVE restent non exécutés. Ne pas présenter ce paquet comme une livraison finale.
