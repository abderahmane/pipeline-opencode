# V2.20 — Collecte passive des performances des appels fournisseurs

Candidat isolé, non intégré au dépôt complet. La collecte est désactivée par défaut. Elle instrumente un appel **déjà autorisé** par le pipeline, sans effectuer de requête supplémentaire ni sélectionner de modèle. Aucun client réseau, identifiant, endpoint, mécanisme de retry, de benchmark actif ou de dispatch autonome. Les tests emploient des appels locaux simulés ; aucun fournisseur LIVE ni facturation n'a été vérifié.

## Configuration explicite

Le futur adaptateur charge une configuration JSON ou une structure équivalente puis appelle `Config.from_mapping`. Toutes les clés sont facultatives ; les clés inconnues et valeurs incorrectes sont refusées. Exemple (valeurs par défaut) :

```json
{
  "enabled": false,
  "models": ["groq/openai/gpt-oss-20b", "groq/openai/gpt-oss-120b", "opencode/big-pickle"],
  "max_events": 20000,
  "max_duration_ms": 604800000,
  "source": "synthetic",
  "capture_cost": false
}
```

- `enabled` : booléen strict. Si désactivé, le callable est transmis sans lecture d'horloge, mesure ni extraction du coût.
- `models` : sous-ensemble non vide des trois parcours reconnus par V2.16 ; aucun doublon. Cette liste ne définit pas les modèles actifs et ne modifie ni routage ni autorisations. Un modèle non surveillé s'exécute normalement. Les autres modèles devront être ajoutés au contrat partagé lors de la consolidation.
- `max_events` : 1–20 000 (limite de protocole V2.16) ; après saturation, les nouvelles mesures sont comptées comme perdues. Pas de relance ni éviction cachée.
- `max_duration_ms` : 1–604 800 000 ; au-delà la mesure est écartée, sans modifier la durée de l'appel ni imposer de timeout.
- `source` : `synthetic` par défaut ; `local_observed` uniquement si l'adaptateur de confiance instrumente une véritable tentative fournisseur. Déclaration de provenance, pas preuve indépendante. Un collecteur par provenance, ne pas mélanger simulation et LIVE.
- `capture_cost` : booléen strict, désactivé par défaut. L'adaptateur peut fournir une fonction locale de lecture d'un coût connu (entier en millionièmes d'USD, 0–10^12). Le coût absent, invalide, en erreur ou non disponible sur une tentative échouée reste `null`, jamais estimé à zéro. Ce n'est pas une validation de facture.

## Contrat de raccordement

```python
from scripts.v2_ext_measurement import Collector, Config

# cfg vient de la configuration de l'opérateur, validée au démarrage.
collector = Collector(Config.from_mapping(cfg))
# Le pipeline existant a DÉJÀ autorisé cette tentative ; le callable inclut
# l'évaluation du résultat et lève une exception en cas d'échec/timeout.
result = collector.observe(model, authorized_call)
# Variante asynchrone : await collector.observe_async(model, authorized_async_call)
# Récupérer l'instantané conforme à V2.16, sans aucun contenu de requête/réponse.
metrics = collector.document()
status = collector.status()
```

Le callable doit représenter une tentative entièrement consommée et validée : pas un générateur/stream paresseux, ni un objet HTTP non contrôlé, ni une boucle de retries. Pour un timeout fournisseur d'un autre type, l'adaptateur doit normaliser le type d'exception sans perdre la sémantique du parcours existant. Aucun timeout ni retry n'est ajouté. Les exceptions originales sont propagées ; annulation asyncio comptée séparément. Une défaillance ordinaire de télémétrie ne change pas le résultat de l'appel. Les interruptions système ne sont pas avalées. La durée est mesurée à l'horloge monotone, le timestamp à l'horloge UTC système à la fin de la tentative. Les clocks injectables sont prévues pour tests. L'extracteur de coût est un callable de confiance, synchrone, local, sans effet de bord ; sa durée n'est pas incluse dans la latence. Ne pas lui confier d'appel réseau.

Les instantanés mémoire sont protégés par verrou et copiés pour éviter les modifications externes ; le nombre de mesures abandonnées est disponible via `status()`. Pas de persistance automatique : l'adaptateur doit exporter les instantanés avant arrêt et dédupliquer les IDs si plusieurs instantanés se recouvrent. La persistance et la collecte automatique sont des travaux ultérieurs. Les hash d'événements sont locaux ; celui de preuve est calculé sur les champs JSON canoniques de l'événement sans `evidence_sha256`, pas sur les réponses brutes. Ils ne constituent ni signature ni attestation fournisseur. Aucun prompt, réponse, secret, URL ou texte d'exception conservé par le module. Les rapports ne sont pas des justificatifs de facturation.

## Qualification

Exécuter depuis la racine de l'archive de confiance, avec Python, packaging, Node et un module TypeScript externe de confiance :

```sh
V2_TEST_TYPESCRIPT=/chemin/typescript/lib/typescript.js python -B -m unittest discover -s tests -p 'test_v2_ext_*.py' -v
```

Le préflight V2.19 est volontairement figé à son ancien inventaire de 17 fichiers et 80 tests : **il refusera la présente archive étendue**. Il est conservé octet pour octet ; la qualification actuelle utilise la suite complète isolée et une vérification distincte du manifeste. Lors de la consolidation globale, réviser explicitement le préflight avec des profils d'inventaire qualifiés, jamais désactiver son verrou. Le véritable code V2.8–V2.14 et la référence V2 ne sont pas disponibles ; aucun raccordement à leurs dispatchers n'est revendiqué. Ruff, mypy, Python 3.12, Docker, audit indépendant Claude, CI et régression intégrale non exécutés dans ce lot.
