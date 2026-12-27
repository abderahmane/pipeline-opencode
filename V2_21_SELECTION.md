# V2.21 — Sélection paramétrable d'un seul modèle IA

Candidat isolé, sans réseau ni dispatch. Il exploite le contrat d'événements V2.16/V2.20, mais ne remplace pas le sélecteur historique V2.14, dont les sources ne sont pas disponibles. Le modèle actif est fourni par l'orchestrateur existant ; aucune modification de celui-ci n'est effectuée. Désactivé par défaut, le module ne lit pas les mesures ni les quotas. Il ne produit qu'une recommandation unique et, après confirmation, une intention de sélection, jamais une autorisation de lancement.

## Configuration

Les paramètres suivants sont validés par `Config.from_mapping` (clés inconnues refusées). Exemple des valeurs par défaut :

```json
{
  "enabled": false,
  "models": ["groq/openai/gpt-oss-20b", "groq/openai/gpt-oss-120b", "opencode/big-pickle"],
  "source": "local_observed",
  "days": 7,
  "min_evaluated": 20,
  "min_successes_for_latency": 20,
  "min_success_bps": 9000,
  "max_p95_ms": null,
  "max_mean_cost_usd_micros": null,
  "priorities": ["success", "latency"],
  "require_quota": true,
  "min_remaining_requests": 1,
  "quota_max_age_seconds": 300,
  "approval_ttl_seconds": 120
}
```

- `models` : liste ordonnée non vide des parcours reconnus par V2.16, sans doublons. Les autres parcours exigent une évolution du contrat commun lors de l'intégration.
- `source` : mesures `local_observed` (observées par un adaptateur de confiance, non attestées indépendamment), ou `synthetic` pour simulation exclusivement. Données déclarées exclues ; aucun mélange des provenances. Le module ne prouve pas l'authenticité de la source.
- `days` : fenêtre courante de 1 à 90 jours ; minimum d'échantillons de 1 à 20 000. Les annulations ne sont pas comptées dans le taux de réussite ; P95 calculé sur succès, avec un minimum distinct.
- `min_success_bps` : seuil exact, en points de base (9000 = 90 %). `max_p95_ms` et `max_mean_cost_usd_micros` : seuils facultatifs, `null` = pas de plafond. Les coûts sont en millionièmes d'USD par tentative, sur l'ensemble des tentatives de la fenêtre, sans arrondi pour le classement. Si une seule tentative a un coût inconnu, la moyenne est inconnue ; si le coût est exigé, le modèle est exclu. Un plafond sur le coût historique ne garantit pas un plafond de facturation futur.
- `priorities` : classement lexicographique configurable parmi `success` (descendant), `latency` (P95 ascendant), `cost` (coût moyen ascendant), `quota` (requêtes restantes descendant). Pas de pondération cachée. Par défaut le coût n'est pas une priorité (V2.20 ne le collecte pas par défaut). À égalité exacte, maintien du modèle actif s'il est admissible, puis ordre de la liste configurée.
- Quotas : instantané par modèle `{ "as_of": <secondes UTC>, "remaining_requests": <entier> }`, fourni localement par un adaptateur de confiance. Il doit tenir compte des quotas partagés au niveau fournisseur et des consommations concurrentes. Pas de réservation ni de vérification indépendante ; le pipeline doit revérifier avant toute tentative. Un quota absent est bloquant par défaut, et toujours si le quota est un critère de classement. Un quota fourni mais périmé, futur ou inférieur au seuil exclut le modèle, même si `require_quota=false`.
- Confirmation : durée configurable (1–86 400 s), liée à l'état des entrées et de la configuration. Aucune option ne permet de sauter le contrôle de confirmation, qui est un invariant de sécurité. Les limites de protocole et les contrôles de sécurité ne sont pas des paramètres métier contournables.

## Contrat d'intégration

```python
from scripts.v2_ext_selection import Config, preview, confirm

config = Config.from_mapping(settings)
proposal = preview(config, active_model=current_model,
                   document=collector.document(), quotas=quota_snapshot, now=utc_seconds)
# Présenter les raisons et la recommandation à l'opérateur authentifié.
# Seulement après son approbation explicite :
intent = confirm(config, proposal, operator_approved_digest,
                 active_model=current_model, document=collector.document(),
                 quotas=quota_snapshot, now=fresh_utc_seconds)
```

Le hash lie la configuration, l'état du modèle actif, les mesures, les quotas et l'expiration à la proposition. Un changement des entrées ou de leur admissibilité invalide la confirmation. Le hash public n'est ni une signature ni un secret d'authentification ; l'adaptateur externe doit authentifier l'opérateur, consommer l'approbation une seule fois, vérifier le quota et le budget réels et appliquer le changement atomiquement par comparaison du modèle actif. La méthode `confirm` est volontairement sans état et ne peut pas empêcher seule la réutilisation de l'intention. Elle renvoie `launch_authorized=false`. Aucun candidat admissible ne déclenche de fallback implicite et le modèle actif reste inchangé ; cela ne constitue pas une autorisation de l'utiliser. La simulation ne peut jamais être confirmée. Le classement est déterministe et ne constitue pas une preuve de qualité des réponses IA, ni de performance sur une tâche spécifique.

## Qualification et limites

Les tests utilisent des mesures de fixture et un callable local V2.20. Aucun fournisseur, quota LIVE, facturation, authentification réelle ni activation effective n'est testé. Le préflight V2.19 demeure figé sur son inventaire de 17 fichiers et refusera cette archive étendue : ne pas le contourner lors de la consolidation. L'intégration V2.14, les contrôles Python 3.12, Ruff, mypy, Docker, Claude, CI et la régression V1/V2 complète restent distincts de cette qualification isolée.
