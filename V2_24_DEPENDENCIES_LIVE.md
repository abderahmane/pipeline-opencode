# V2.24 — Consultation externe des vulnérabilités et versions

Candidat isolé, indépendant de V2.18 (inventaire hors ligne conservé). Aucun appel IA, installation, modification de manifeste ou téléchargement de paquet. La consultation réseau n'est jamais effectuée par défaut. Les tests n'interrogent aucun serveur réel.

## Configuration JSON opérateur

```json
{"enabled":false,"allow_network":false,"public_packages":[],"osv_enabled":true,"registry_enabled":true,"timeout_seconds":10,"max_requests":100,"max_pages":5,"max_response_bytes":4194304}
```

Les deux autorisations `enabled` et `allow_network` doivent être vraies. La liste `public_packages` contient exclusivement des identités publiques explicitement approuvées, au format `PyPI:nom` ou `npm:@scope/nom`. Une liste vide n'envoie rien. Ne jamais autoriser un nom privé, même si un homonyme existe sur un registre public. La transmission inclut le nom, l'écosystème et la version exacte pour OSV ; le nom seulement pour PyPI/npm. Aucun contenu de fichier, chemin de dépôt ou identifiant d'accès n'est transmis. Les registres peuvent journaliser ces demandes. Le rapport local reste privé.

Les sources OSV et registre sont commutables séparément. Timeout socket 1–60 s par opération (pas une échéance globale garantie), budget de 1–1000 requêtes par scan, limite 1–50 pages OSV par version, réponse maximale 1 Kio–16 Mio. Les limites de sécurité ne sont pas désactivables. Destinations HTTPS publiques fixes, vérification TLS standard Python, redirections et proxies d'environnement désactivés. Pas de retry automatique ; un échec ou un budget épuisé reste visible. Configurations inconnues, booléens incorrects et listes invalides refusés. L'opérateur doit fournir le fichier de configuration depuis un emplacement de confiance.

```sh
python -m scripts.v2_ext_dependencies_live /chemin/du/depot --config /chemin/prive/config.json > rapport.json
```

## Contrats et limites

- Inventaire V2.18 : dépendances épinglées Python et npm, dédupliquées par identité et version. Les contraintes, déclarations et lockfiles ne prouvent pas l'environnement installé. Les formats non couverts ou versions non résolues rendent le bilan incomplet.
- OSV : POST `https://api.osv.dev/v1/query`, pagination via `next_page_token`. Conserve les identifiants déjà obtenus en cas de réponse partielle. Un résultat sans avis n'est pas une preuve de sécurité. Avis retirés ou réponses invalides = revue requise.
- PyPI : GET `https://pypi.org/pypi/<name>/json`, version `info.version` stable avec au moins un fichier non yanked. npm : GET `https://registry.npmjs.org/<name>/latest`, version stable. Il s'agit de la version signalée par le registre, pas nécessairement de la plus haute version publiée ni de la meilleure mise à niveau compatible. Identité du paquet contrôlée ; métadonnées externes non exécutées. Une même identité est consultée une seule fois sur son registre, même si plusieurs versions figurent dans l'inventaire.
- Les statuts de vulnérabilité et de version sont indépendants. `query_coverage_complete` porte seulement sur les sources activées et l'inventaire supporté. `security_qualification_complete`, `installed_environment_verified`, `upgrade_validated` restent faux. Aucun correctif automatique, aucune résolution du graphe installé, aucune garantie d'exhaustivité de la base OSV.
- Pas de cache persistant ni de planification autonome ; l'orchestrateur doit déclencher une consultation à une fréquence choisie et gérer sa durée. Les appels sont séquentiels et bornés en nombre, pas par un délai global. Le transport injectable est réservé aux tests/intégrations de confiance ; sa provenance est marquée distinctement. Le raccordement réel au runner, les API LIVE, le cumul V2.14, Python 3.12, Ruff, mypy, Docker et l'audit Claude restent non qualifiés.

Références vérifiées : https://google.github.io/osv.dev/post-v1-query/ ; https://docs.pypi.org/api/json/ ; https://github.com/npm/registry/blob/main/docs/REGISTRY-API.md .
