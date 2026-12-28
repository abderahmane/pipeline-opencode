# R12.3.0 — FreeLLMAPI et OmniRoute (pilote de qualification)

Base : R12.2.2, arbre Git `07a7d40c8fc13a9feb346f37fcf74d7f2af5e33e`.
Branche : `opencode-v2-freellmapi`. Aucun changement de V1, de la garde native,
des règles Ruff/mypy, ni de `PILOT_ONLY`.

## 1. Audit ciblé des interfaces et du routage (11 décembre 2026)

Sources publiques consultées, sans installation :

- [FreeLLMAPI](https://github.com/tashfeenahmed/freellmapi) : README, avertissement
  d'usage personnel, catalogue et API compatible OpenAI, licence MIT.
- [API](https://github.com/tashfeenahmed/freellmapi/blob/main/docs/en/api/01-rest-api.md) :
  modèles, `X-Routed-Via`, `X-Fallback-Attempts`, cache, compression et quotas.
- [Routage](https://github.com/tashfeenahmed/freellmapi/blob/main/docs/en/architecture/01-routing-and-bandit-scoring.md),
  [proxy.ts](https://github.com/tashfeenahmed/freellmapi/blob/main/server/src/routes/proxy.ts),
  [fallback-loop.ts](https://github.com/tashfeenahmed/freellmapi/blob/main/server/src/lib/fallback-loop.ts) :
  routage par modèle/groupe, réservations, retries ; `MAX_RETRIES = 20` dans le
  proxy consulté. Une réponse finale ne prouve pas le nombre total de requêtes
  facturables ni leur gratuité. Le cache et le streaming avec en-têtes anticipés
  peuvent faire disparaître l'identité attendue.
- [Compose](https://github.com/tashfeenahmed/freellmapi/blob/main/docker-compose.yml) :
  port local 3001 ; exposition Internet déconseillée, image mutable par défaut.
- [OmniRoute](https://github.com/cheaper-inference/OmniRoute) : port local 20128,
  catalogue incluant aussi des offres payantes ; ne pas utiliser `auto`, combos,
  fusion, ni `auto/thrifty` dans V2. [API](https://github.com/cheaper-inference/OmniRoute/wiki/API-Reference)
  et [routage déterministe](https://github.com/cheaper-inference/OmniRoute/wiki/Deterministic-Routing) :
  pin de fournisseur et liste de candidats ; un pin n'exclut pas les replis
  internes si plusieurs candidats sont admis. La décision de routage n'est pas
  une preuve authentifiée du fournisseur effectivement servi.

Limite : pages de la branche publique courante, non verrouillées par commit.
Le téléchargement des deux dépôts complets n'est pas disponible dans le bac à
sable (DNS). Aucun audit exhaustif de la chaîne d'approvisionnement, de la
cryptographie, des dépendances ou de la configuration réelle n'est revendiqué.
Aucun droit à un quota annoncé, aucune conformité aux conditions de chaque
fournisseur, aucune gratuité effective n'est certifié par cet audit.

## 2. Abstraction commune et intégration expérimentale

`opencode_pipeline/v2_external_gateway.py` possède le contrat `Route`, le
transport HTTP loopback, la sélection exacte de modèle, les adaptateurs
spécifiques aux deux passerelles, le journal et les vérifications de réponse.
Le module est volontairement distinct des sessions natives de production.

`python -m scripts.v2_external_gateway_probe` utilise cette abstraction. Le
mode par défaut ne fait qu'une lecture du catalogue. Le mode `--probe` exige
une confirmation explicite et transmet uniquement une canary publique fixe.
`--tools` vérifie un appel d'outil synthétique sans exécuter l'outil.

Le modèle de l'API doit être copié depuis le catalogue du service effectivement
installé ; le modèle attendu du fournisseur est indépendant. Le service doit
être démarré localement par l'opérateur sur son Mac (ou sur un hôte de
qualification). Aucun serveur supplémentaire, tunnel, port public, clé API
réelle ou appel IA n'est nécessaire pour les tests unitaires. Aucun déploiement
automatique ni téléchargement d'image mutable dans ce patch.

**Avant toute canary :** choisir une seule connexion amont officiellement
gratuite, sans moyen de paiement ni dépassement facturable ; désactiver toutes
les autres connexions, les modèles payants, les combos, le fallback global,
les caches, la compression et les réécritures de contexte. Vérifier les
conditions du fournisseur. Utiliser une instance dédiée, non accessible au
réseau public, une clé de service dédiée, et une version épinglée. Le CLI ne
sait pas vérifier ces réglages via l'API d'administration : l'attestation
opérateur est nécessaire, mais ne constitue pas une preuve de gratuité.

Exemple, si le catalogue local confirme ces identifiants (adapter les IDs
si nécessaire ; `--request-model` est l'identifiant affiché par la passerelle) :

```sh
python3 -m scripts.v2_external_gateway_probe freellmapi \
  --provider groq --model openai/gpt-oss-120b
python3 -m scripts.v2_external_gateway_probe omniroute \
  --provider groq --model openai/gpt-oss-120b
```

Le premier test d'inférence est **facultatif**, après confirmation des
réglages. Ajouter `--probe --confirm-isolated-free-account` à la commande
ci-dessus ; ajouter `--tools` pour la canary d'outil à la place du texte.
La clé de passerelle est demandée sans affichage, pas en argv ni dans le Git.
Une seule tentative HTTP de chat côté client, aucune relance ni redirection.
Les seuls appels sortants du client ciblent `127.0.0.1`, sur le port indiqué.
La passerelle elle-même a évidemment son propre accès réseau. L'usage d'un
service sur le Mac n'est pas une solution de connectivité pour un runner GitHub
hébergé distant : ne pas exposer le Mac. Pour GitHub, une sidecar isolée,
épinglée et préparée sur le runner est encore à qualifier.

## 3. Quotas, traçabilité et routage contrôlé

- Plafond local de trois réservations par fournisseur et par jour UTC, partagé
  entre modèles et les deux passerelles dans le même registre SQLite privé.
- Réservation transactionnelle avant POST ; une tentative incertaine ou refusée
  consomme son créneau. Pas de remboursement automatique après crash.
- Limite de sortie demandée de 256 tokens, réserve comptable de 2 048 unités,
  réponse bornée à 2 Mio, délai socket de 45 s et contrôle du temps pendant la
  lecture. Ce n'est pas un délai absolu garanti contre des en-têtes lents, ni
  une limite financière ou un compteur global chez le fournisseur.
- Journal `~/.opencode-v2-gateway-probes/gateway-quota.sqlite3` : tentative,
  fournisseur, modèle demandé, passerelle, jour, statut, HTTP, tokens déclarés.
  Aucun prompt, clé ni réponse brute conservés. Ne pas supprimer ce registre
  pour réinitialiser un quota, ni multiplier les comptes pour éviter des limites.
- FreeLLMAPI : refuse une identité absente/différente ou un fallback déclaré.
  `SYNTHETIC_PASS` signifie seulement que la canary et l'identité déclarée
  concordent. OmniRoute : exige le pin et vérifie le résultat, mais laisse
  `INCONCLUSIVE` sans preuve du fournisseur réel. Les deux laissent
  `free_proven`, `upstream_attempts_proven`, `live_admission` à faux.
- Les variables du pipeline V2 désignant ces passerelles sont refusées avant
  la sélection des clés ou la préparation Docker. Le transport direct refuse
  les deux identités de passerelle : pas de repli implicite vers le transport
  historique. Le mode DIRECT existant reste inchangé.

## 4. Conditions restantes pour l'intégration LIVE / native ECC

Le pilote HTTP ne constitue pas une intégration native OpenCode/ECC activée.
Ne pas mettre `freellmapi/...` ni `omniroute/...` dans `MODEL_DEV` ou les
variables ECC. Avant d'autoriser des sources privées ou du code de production :

1. Références upstream figées par commit et digests d'images ; audit complet
   des sources et dépendances sur ces références, notamment egress, stockage
   des clés, télémétrie, logs, mise à jour et endpoints administratifs.
2. Sidecar dédiée par run ou configuration vérifiable et verrouillée ; seul
   le contrôleur fournit les clés, aucune API de gestion accessible à l'agent.
3. Contrat pré-envoi vérifiable de gratuité, routes uniques et limites des
   tentatives **amont**, pas seulement des appels au proxy. Ne jamais fabriquer
   un prix nul pour satisfaire la garde native.
4. Preuve fiable de l'identité amont, avant d'exploiter une revue indépendante,
   y compris chaque repli, les appels d'outils natifs et le streaming. Le
   contrat doit tenir en présence des revues parallèles et de la reprise.
5. Qualification native OpenCode/ECC sur un runner isolé, sans lever PILOT_ONLY.

Les cinq thèmes sont couverts à un niveau pilote ; la mise en service complète
et l'audit exhaustif restent ouverts. Aucun appel externe n'est autorisé par la
CI statique de cette branche. Ne pas fusionner dans main sur la seule base des
canaries simulées.
