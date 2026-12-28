# V2.29-C3 — Orchestrateur central isolé

Point d'intégration facultatif pour 13 modules de la configuration C2. Le contrôleur Telegram historique V2.15 reste disponible hors de cette façade; V2.22 est le seul consommateur raccordé. Le runner V1/V2.14 réel n'est pas disponible.

## Configuration et démarrage

La configuration centrale C2 garde son schéma et ses valeurs par défaut. `v2-orchestrator.example.json` est la politique supplémentaire de la façade : `enabled=false`, `operations=[]` par défaut. Pour activer une opération, activer la configuration centrale, le module natif et l'orchestrateur, puis inscrire le nom du module dans `operations`. Toute opération inconnue ou dupliquée est refusée. Les seuils, fenêtres, listes de modèles et autres réglages métier restent dans C2. Aucun chemin, identifiant ou secret d'opérateur n'est ajouté à l'exemple.

```python
import json
from pathlib import Path
from scripts.v2_ext_central_config import load
from scripts.v2_ext_orchestrator import Config, Orchestrator
cfg = load(Path('v2-central-config.example.json'))
policy = Config.from_mapping(json.loads(Path('v2-orchestrator.example.json').read_text()))
facade = Orchestrator(cfg, policy)
assert facade.status()['production_ready'] is False
```

## Contrats

- `observe_existing` / `observe_existing_async` : un appel déjà autorisé par le runner, aucun retry ni deuxième appel; un seul modèle configuré. La façade désactivée refuse son propre usage; elle ne remplace pas le parcours historique.
- `performance`, `refresh_dashboard` : rapport et actualisation sur tick explicite, pas de service ni de thread supplémentaire. Le tableau exige le collecteur et un répertoire privé. La couverture complète n'est pas déduite du collecteur.
- `selection_preview`, `health_preview` : recommandations seulement, aucun changement effectif. La couverture externe est une déclaration du runner. La confirmation et l'activation atomique du modèle réel restent à intégrer.
- `architecture`, `architecture_advanced`, `dependencies`, `dependencies_live` : réutilisation des analyses; le scan LIVE exige un transport injecté et l'autorisation explicite du runner, en plus de l'autorisation réseau et de la liste publique V2.24. Pas d'appel réseau implicite.
- `telegram_update`, `telegram_notification` : backend explicite et horloge de démarrage; appels sérialisés dans une instance. Le transport authentifié et le backend transactionnel réel restent à fournir; aucun polling automatique.
- `backup_tick`, `restore` : répertoires explicites, autorisation du runner et règles V2.28. Aucune reprise automatique.
- `audit_prepare`, `audit_dispatch`, `audit_accept` : protocole V2.27; adaptateur et approbation explicites pour l'envoi, signature vérifiée à la réception. Pas de preuve d'une exécution réelle par Claude.
- `qualify` : préflight V2.29 sur candidat et manifeste de confiance; nécessite une autorisation explicite, car les tests exécutent du code.

`authorized=True` est une assertion du **runner de confiance** après ses propres contrôles, jamais une authentification ni un jeton à accepter depuis un client non fiable. Les adaptateurs injectés sont du code de confiance, pas du code envoyé par Telegram. Le changement de configuration exige une nouvelle instance et une nouvelle validation; pas de rechargement à chaud. L'état configuré n'est pas une preuve de l'état réel. La façade ne dispense pas le runner d'authentification, de contrôle de coûts, de comparaison atomique des révisions, ni de persistance anti-rejeu. Aucune autorisation de production ou publication.

## Limites

C3 relie les modules dans le candidat isolé, pas au dépôt OpenCode complet. Les transports réels, la persistance transactionnelle et la reprise du runner restent ouverts. Les contrôles Ruff, mypy, Docker, Python 3.12, LIVE, V1/V2.0–V2.14 et audit Claude indépendant restent à exécuter. Le préflight historique n'inventorie pas spécifiquement C3 dans son rapport de configuration, mais vérifie ses fichiers et ses tests via le manifeste.
