# V3.26 — Surveillance passive et intention de basculement

Candidat isolé. Aucun appel réseau, retry, activation ou lancement n'est effectué.
Utilise les événements V3.20 compatibles V3.16 et le classement V3.21. La santé
est celle d'un parcours modèle observé localement, pas une preuve indépendante
que le fournisseur entier est en panne.

## Configuration JSON (Config.from_mapping)

| Clé | Défaut | Effet |
|---|---|---|
| enabled | false | Activation explicite |
| source | local_observed | synthetic pour simulation sans approbation |
| window_seconds | 900 | Fenêtre d'observations, borne basse exclue |
| max_age_seconds | 300 | Âge maximal du dernier résultat évalué |
| min_evaluated | 20 | Taille minimale, hors annulations |
| failure_threshold_bps | 5000 | Taux d'échecs/timeouts déclenchant l'état unhealthy |
| healthy_max_failure_bps | 1000 | Taux maximal sain |
| cooldown_seconds | 600 | Délai minimal après dernier basculement, 0 désactive |
| approval_ttl_seconds | 120 | Durée de validité de confirmation |

Les seuils sont exprimés en points de base (10000 = 100%). Le sélecteur V3.21
est fourni séparément, avec modèles, coûts, latences et quotas configurables.
Pour un basculement, le sélecteur doit être activé, utiliser la même provenance
et exiger les quotas. Les candidats doivent être sains dans la fenêtre récente.
Les données opérateur et les annulations ne constituent pas des preuves de panne.
Une couverture incomplète, des données trop anciennes ou insuffisantes empêchent
le basculement. Un modèle dégradé mais pas unhealthy est conservé.

## Contrat d'intégration

`preview(config, selector, active_model=..., revision=..., last_switch_at=...,
coverage_complete=..., document=..., quotas=..., now=...)` ne modifie rien.
Le runner doit fournir la vraie révision atomique et la date du dernier changement
(`None` seulement si aucun basculement n'a eu lieu), et établir la couverture
sans pertes des mesures. Le booléen de couverture n'est pas une attestation
indépendante. Aucun appel supplémentaire n'est généré.

`Controller.request` crée au plus une confirmation en mémoire. `confirm` consomme
le jeton unique, vérifie sa durée, la révision, les données exactes et la santé
actualisée. `cancel` invalide la demande. Une nouvelle demande remplace l'ancienne.
Le jeton est confidentiel, à ne pas journaliser. Le contrôleur doit être détenu
par le backend de confiance; authentification de l'opérateur externe obligatoire.
Une confirmation valide renvoie seulement une intention avec révision attendue.
Le runner doit effectuer une comparaison atomique et garantir un seul modèle
actif, sans contourner les budgets, autorisations, quotas ou politiques de retry.
Une confirmation n'autorise ni dépense ni lancement. Les confirmations disparaissent
au redémarrage; la persistance de l'état réel reste responsabilité du runner.

## Limites

Pas de sondes actives, de vérification indépendante des fournisseurs, de connexion
Telegram ou de déclenchement automatique. Pas de basculement sans mesures récentes
sur un autre modèle; les modèles de secours inobservés restent inconnus. Pas de
raccordement au cumul V3.14 indisponible. Les tests utilisent des données de fixture.
