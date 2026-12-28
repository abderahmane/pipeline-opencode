# V2.18 — Inventaire et vulnérabilités hors ligne (candidat isolé)

## Exécution

Depuis la racine du candidat (Python >= 3.11 et `packaging`, version testée 25.0) :

```sh
python -m scripts.v2_ext_dependencies /chemin/du/depot
python -m scripts.v2_ext_dependencies /chemin/du/depot --snapshot /chemin/osv-local.json > rapport.json
```

Le module n'installe rien, n'exécute aucun code du dépôt, ne lance aucune commande réseau et ne modifie pas les manifestes. Ne pas analyser un dépôt modifié simultanément par un acteur hostile. Les limites de volume évitent les inventaires sans borne. Les chemins des manifestes et noms de paquets figurent dans le rapport : traiter celui-ci comme privé.

## Couverture

- Python : fichiers `requirements*.txt`, `constraints*.txt`, sections PEP 621 de `pyproject.toml`, groupes de dépendances et exigences de build. Les marqueurs sont signalés mais non évalués pour un environnement particulier. Les directives d'inclusion ne sont pas suivies, les références URL ne sont pas résolues. Les contraintes ne prouvent pas l'installation.
- npm : `package.json`, `package-lock.json` et `npm-shrinkwrap.json` versions 2/3, y compris entrées imbriquées. Les déclarations et lockfiles constituent des preuves distinctes, pas une déduplication du graphe installé. Versions stables strictes X.Y.Z uniquement ; préversions, métadonnées de build, dépendances locales et registres non standards explicitement renseignés restent non résolus.
- Formats non pris en charge signalés : uv, Poetry, Pipenv, PDM, Yarn, pnpm, Bun, setup.py/setup.cfg. Les répertoires cachés et répertoires de dépendances sont exclus, les liens symboliques vers des manifestes refusés. Le champ `inventory_complete_for_supported_formats` signifie absence d'erreur de parsing ou de format signalée dans ce périmètre, pas exhaustivité du dépôt.

## Instantané local

Enveloppe du candidat, contenant des enregistrements OSV :

```json
{"source":"fixture", "retrieved_at":"2026-12-15T00:00:00Z", "records":[{"id":"TEST-001","affected":[{"package":{"ecosystem":"PyPI","name":"demo"},"ranges":[{"type":"ECOSYSTEM","events":[{"introduced":"0"},{"fixed":"2.0"}]}]}]}]}
```

La date et la provenance sont déclarées par l'opérateur. Le SHA-256 identifie les octets utilisés, ne prouve ni leur authenticité, ni leur exhaustivité, ni leur fraîcheur. Les enregistrements ci-dessus sont fictifs. Le modèle suit un sous-ensemble explicite du [schéma OSV](https://ossf.github.io/osv-schema/) : listes de versions, intervalles ordonnés `introduced` / `fixed` ou `last_affected` pour PyPI (ECOSYSTEM, PEP 440) et npm (SEMVER stable). Les événements `limit`, plages GIT, plages non prises en charge et versions non interprétables sont inconclusifs. Les avis retirés sont exclus. Aucun score CVSS ni niveau de gravité n'est inventé.

## Statuts

- `affected_in_snapshot` : correspondance avec un avis fourni, non authentifié indépendamment.
- `inconclusive` : avis pertinent non interprétable dans le sous-ensemble pris en charge.
- `no_match_in_snapshot` : aucun résultat dans l'instantané fourni, **pas** une preuve d'absence de vulnérabilité.
- `not_evaluated` : pas d'instantané.
- `unresolved_version` : version exacte non établie dans le manifeste.

Les bornes `fixed_boundaries_to_review` sont des pistes de correction provenant de plages concordantes ; elles peuvent contenir plusieurs versions et ne prouvent ni la disponibilité de la version, ni sa compatibilité, ni l'absence d'autres vulnérabilités. Aucune mise à jour automatique. Une version déclarée n'est pas nécessairement installée. `security_qualification_complete` et `installed_environment_verified` restent faux.

## Intégration

Module indépendant, sans import des parcours V1/V2. L'intégration avec le cumul V2.14 réel, la vérification de `packaging` dans les dépendances de l'environnement cible et le raccord au tableau de bord/qualification finale sont à réaliser. L'analyse de vulnérabilités réelle exige un instantané de confiance ou un scanner LIVE qualifié séparément. Aucun appel IA ni push.
