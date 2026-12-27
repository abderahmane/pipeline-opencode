# V2.25 — Analyse architecturale avancée (candidat isolé)

Extension additive de V2.17, désactivée par défaut. Analyse statique d'un checkout stable et de confiance ; jamais d'exécution des sources, installation, réseau, IA ou modification du dépôt. Le graphe de base est conservé (même si un enrichissement est désactivé), puis complété par les références potentielles supplémentaires. Les preuves contiennent chemin relatif, ligne, type, statut et cible interne éventuelle, jamais le texte des imports non résolus. `runtime_verified` et `repository_analysis_complete` restent faux.

## Configuration JSON

Exemple à adapter au compilateur local approuvé (chemin absolu hors du dépôt, exécutable par Node) :

```json
{
  "enabled": true,
  "typescript_module": "/opt/typescript/lib/typescript.js",
  "aliases": {"@lib/*": ["src/lib/*", "legacy/*"]},
  "base_dir": "."
}
```

Autre mode : remplacer `aliases` et `base_dir` par `"tsconfig": "app/tsconfig.json"`. Un seul tsconfig JSON/JSONC lu, `compilerOptions.paths` et `baseUrl` (pour les cibles des alias) ; `extends` et `references` refusés. Pas de résolution `baseUrl` seule ni de résolution Node/TypeScript exhaustive. Aucun fichier de configuration importé, aucun plugin chargé. Les alias exacts priment, puis le motif dont le préfixe est le plus long ; égalités ambiguës refusées, chemins de repli dans l'ordre, ambiguïté de fichiers non tranchée. Les cibles hors racine et les liens symboliques ne sont pas suivis. Les limites de sécurité ne sont pas désactivables.

| Champ | Défaut | Effet |
|---|---|---|
| enabled | false | Aucun accès au dépôt si désactivé |
| python_dynamic | true | Enrichissement des imports Python littéraux |
| js_dynamic | true | Enrichissement import() et require() |
| resolve_aliases | true | Enrichissement des alias |
| concat | true | Concaténations JS de littéraux bornées |
| extension_substitution | false | Substitution conservatrice .js/.jsx/.mjs/.cjs vers TS |
| typescript_module | null | Compilateur explicitement choisi ; sans lui, Python uniquement |
| tsconfig | null | Chemin relatif d'une configuration locale |
| aliases | null | Table explicite alternative |
| base_dir | . | Base des cibles explicites |
| max_files | 20000 | Limite d'inventaire |
| max_source_bytes | 1048576 | Limite par source/config |
| max_total_bytes | 67108864 | Budget des sources par passe |
| max_refs | 100000 | Limite de références de l'enrichissement |
| timeout_seconds | 30 | Délai du parseur avancé (1–120) ; V2.17 garde son délai fixe |

Les limites héritées de V2.17 demeurent applicables. Une source illisible ou un dépassement du budget provoque un refus ; les erreurs syntaxiques sont rapportées. Les imports calculés à l'exécution, l'analyse des liaisons et de leur masquage, `sys.path`, les alias multi-projets, le chargement de paquets externes et la résolution exacte selon le mode du compilateur ne sont pas couverts. Un appel `require`/`importlib` peut être masqué par une autre liaison ; les arêtes sont des indices statiques, pas des preuves de dépendance à l'exécution.

```sh
python -m scripts.v2_ext_architecture_advanced --root /depot --config /config-privee.json --output architecture-advanced.json
```

La sortie est créée exclusivement (0600). Écarter une sortie incomplète ; conserver les rapports dans un répertoire privé. Le compilateur choisi est du code de confiance. Ce module n'est pas une sandbox contre un checkout modifié simultanément ou malveillant.

## Qualification

`V2_TEST_TYPESCRIPT=/chemin/fiable/typescript.js PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests -p 'test_v2_ext_*.py' -v`

Le lot est isolé : aucun raccordement au runner ni qualification du dépôt complet V2.14/V2/V1. Ruff, mypy, Docker, Python 3.12, CI et Claude restent à vérifier. Aucun appel IA/push. La suite peut être divisée en groupes en environnement à durée d'exécution limitée.
