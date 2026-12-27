# V2.23 — Actualisation locale du tableau de bord

Candidat isolé, sans intégration au runner réel ni connexion réseau. V2.16 (rapports) et V2.20 (collecteur passif) conservés à l'identique. Aucun appel IA supplémentaire. L'activation est facultative.

## Configuration

`Config.from_mapping` accepte un objet avec les clés facultatives suivantes :

```json
{"enabled":false,"interval_seconds":60,"days":7,"retention_days":30,"max_events":20000,"format":"json","sources":["local_observed","operator_declared","synthetic"]}
```

- Fréquence 1–86400 secondes ; premier appel immédiat après démarrage, horloge monotone ; aucun thread de planification autonome.
- Fenêtres de comparaison 1–90 jours ; rétention de deux fois la fenêtre à 365 jours ; expiration à la limite inclusive.
- Capacité de 1 à 20 000 événements conservés (protocole V2.16), plus plafond de 8 Mio pour le JSON historique. Saturation = erreur explicite, pas de suppression silencieuse des événements non expirés.
- Format JSON ou HTML statique ; sélection de provenances pour l'affichage, sans effacer les autres sources dans l'historique. Les groupes restent distincts. Coûts inconnus = null.
- Le chemin du dossier privé est un paramètre de construction distinct, à fournir par l'opérateur. Dossier parent existant et de confiance, permissions 0700 et fichiers 0600, sans symlinks ni liens multiples ; POSIX (Linux/macOS) seulement. Verrou de fichier coopératif pour les instances concurrentes.

## Contrat de raccordement

```python
from scripts.v2_ext_dashboard_auto import Config, Dashboard
# collector : instance V2.20 existante ; cfg : configuration opérateur
service = Dashboard(Config.from_mapping(cfg), private_directory)
# À chaque tick du runner existant, et non lors d'un nouvel appel fournisseur :
result = service.refresh(collector.document)
```

Désactivé : aucun accès au disque, aucune horloge, aucune lecture de mesures. Activé : le runner doit appeler `refresh` périodiquement. Les instantanés recouvrants sont dédupliqués par ID et comparés champ par champ ; une divergence sur un ID retenu provoque un refus. Un document dupliqué ou invalide est refusé selon V2.16. `history.json` est relu au redémarrage ; `latest.json` ou `latest.html` est remplacé atomiquement. Chaque fichier est atomique mais la paire ne constitue pas une transaction : l'historique est écrit en premier ; en cas d'échec de publication, le rapport précédent peut être périmé et une nouvelle tentative est nécessaire. En cas de changement de format, l'ancien export demeure et ne doit pas être traité comme actuel. La date `as_of` est celle du dernier rapport réussi. Le dossier ne doit pas être exposé sur le web.

Le backend réel doit traiter les erreurs de rafraîchissement séparément des résultats fournisseurs. Le collecteur V2.20 peut saturer et ne dispose pas encore d'un mécanisme d'acquittement/purge : le tableau ne revendique pas une couverture exhaustive. Il ne contrôle pas les pertes ni l'authenticité des mesures, n'effectue aucune facturation ou sélection automatique. Les événements expirés ne constituent pas un registre d'identités permanent. Le mécanisme de sauvegarde/restauration général reste V2.28. L'intervalle est propre à chaque instance et réinitialisé au démarrage. L'intégration avec V2.14, le runner, le préflight global, Ruff, mypy, Docker, Python 3.12, Claude, CI et la régression complète restent à qualifier.
