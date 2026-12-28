# V2.22 — Contrôleur Telegram extensible (candidat isolé)

Non qualifié pour production. V2.15 reste inchangé. Le nouveau contrôleur est
une alternative opt-in, pas un deuxième consommateur du même bot. Il n'appelle
aucun fournisseur, ne lance aucune commande shell, ne publie rien. Les tests
utilisent un backend et un transport simulés, pas le runner réel ni Telegram.

## Paramétrage

Le point d'intégration charge un objet JSON avec `config_from_mapping`, par
exemple (à adapter localement, ne pas versionner l'identifiant réel) :

```json
{
  "enabled": false,
  "operator_id": null,
  "allowed_actions": [],
  "confirmation_seconds": 120,
  "max_message_age": 120,
  "future_tolerance": 5,
  "notifications": false,
  "poll_timeout": 25,
  "batch_size": 25
}
```

Par défaut toutes les actions sont désactivées. Pour autoriser des commandes,
indiquer explicitement `enabled: true`, l'identifiant numérique privé exact,
et une liste parmi `start`, `pause`, `resume`, `stop`. Les notifications sont
indépendantes, filtrables par `notification_states` (par défaut tous les états
connus). Confirmation et âge des messages : 1–3600 s ; tolérance future : 0–60 s ;
long polling : 0–30 s ; lot : 1–100. Clés inconnues ou valeurs invalides refusées.
Les limites de sécurité, format du jeton et transitions ne sont pas des réglages
permettant de désactiver les garde-fous.

## Commandes et contrat d'intégration

`/statut`, `/aide`, `/annuler`, `/lancer`, `/pause`, `/reprendre`, `/arreter`.
Les quatre dernières commandes créent un challenge à usage unique ;
`/confirmer CODE` demande l'action si la révision et l'état correspondent.
Une demande acceptée n'est pas une exécution attestée. Les messages ne
contiennent que des états prédéfinis, pas de logs, secrets, chemins ou IDs de run.
Un seul opérateur en chat privé ; pas de commande arbitraire ni d'argument.

L'adaptateur réel doit implémenter `Backend.snapshot` et `Backend.request` :
révision monotone durable y compris entre runs et redémarrages ; comparaison
atomique de révision, autorisation locale et vérification des budgets,
idempotence durable de request_id, état effectif et états transitoires, maintien
V1/V2, enregistrement atomique de la demande. Ne jamais interpréter une demande
comme une autorisation de coût, de publication ou de push. Aucune reprise
à l'aveugle après résultat incertain. Le backend n'est pas fourni dans ce lot
(car véritable V2.14 indisponible) ; le module ne propose pas de CLI autonome.

Transport réutilisable : `scripts.v2_ext_telegram.BotAPI`. L'hôte charge le token
privé hors du dépôt, conserve un seul consommateur sérialisé, appelle
`poll_once`, protège les secrets et gère les erreurs/redémarrages. Les challenges
et offsets sont en mémoire ; les anciennes confirmations sont perdues au
redémarrage. Les notifications signalent les changements observés entre deux
sondages, sans garantie de livraison exactement une fois ni historique durable.
Les transitions intermédiaires entre sondages peuvent être manquées. L'API
réelle, la persistance et le raccordement au runner restent à qualifier.

## Qualification

`python -m unittest discover -s tests -p test_v2_ext_telegram_control.py -v`

Le préflight V2.19, figé sur son inventaire historique, n'est pas modifié :
il devra être étendu au lot final avec preuves et contrôles de non-régression.
Pas de validation globale ni d'appel IA réel dans cette livraison.
