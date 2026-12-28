# V2.15 — Candidat isolé de supervision Telegram

**Non qualifié pour production.** Module opt-in sans fournisseur IA, shell,
push, publication ou reprise distante. Ce candidat dépend du contrat
`scripts.v2_ext_mobile` retrouvé dans le patch historique V2.7. Il ne remplace
pas V2.14. Comparer ce contrat avec le véritable cumul V2.14 avant fusion.

## Contrat

Conversation privée uniquement, avec identifiant numérique exact de l'opérateur
et du chat. Les messages transférés, automatisés, anciens ou dupliqués sont
écartés. Le bot transmet seulement des compteurs synthétiques et des états
prédéfinis, jamais des logs, empreintes, chemins ou secrets.

- `/aide` : commandes disponibles.
- `/statut` : état du checkpoint synthétique authentifié et demande de pause.
- `/pause` : crée un code aléatoire à usage unique, valable 120 secondes,
  lié à l'empreinte du checkpoint.
- `/confirmer CODE` : demande la pause au prochain contrôle du runner,
  uniquement si l'état est resté identique. Ce n'est pas un arrêt immédiat.
- `/annuler` : annule la confirmation en attente, pas une pause déjà enregistrée.

La reprise demeure locale sur l'hôte. Aucun accès aux commandes arbitraires,
aux agents, aux issues privées ou à la publication. Pas de fallback V1/V2.

## Mise en service (à qualifier, non exécutée)

Créer un bot Telegram dédié, sans webhook ni autre consommateur de sa file.
Conserver les fichiers privés hors du dépôt, accessibles uniquement au compte
opérateur. Le token n'est pas un argument CLI ni une variable de log. Le
checkpoint doit être fourni par le runner V2 existant, jamais fabriqué.

```bash
python -m scripts.v2_ext_telegram --enable-telegram \
  --checkpoint-dir /chemin/prive/run \
  --checkpoint-key-file /chemin/prive/checkpoint.key \
  --bot-token-file /chemin/prive/telegram.token \
  --operator-id IDENTIFIANT_NUMERIQUE
```

L'opérateur doit accepter que les états synthétiques soient transmis au service
Telegram. Long polling HTTPS sortant (pas de serveur entrant), sans proxy ni
redirection HTTP. Une erreur réseau termine le processus sans journaliser la
réponse distante ; relance manuelle après vérification du statut. Les challenges
et offsets sont en mémoire ; au redémarrage les anciens messages et codes sont
rejetés, mais la livraison des réponses n'est pas garantie exactement une fois.
Une demande de pause persistée demeure à vérifier via le checkpoint.
Ne lancer qu'une instance par bot. Aucun démarrage automatique configuré.

## Validation et limites

```bash
python -m unittest discover -s tests -p test_v2_ext_telegram.py -v
```

Tests de contrat avec doublures du checkpoint et du transport ; aucun réseau.
L'intégration au véritable V2.14, le runner Docker, Python 3.12, Ruff, mypy,
la régression exhaustive, l'API Telegram réelle et l'audit indépendant restent
à vérifier. La qualification GitHub et LIVE ne sont pas déclenchées.
