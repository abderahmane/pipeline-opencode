# R11.1 — parcours local candidat OpenCode 2.3.0 / ECC 2.2.3

Base : export Git R11.0 `5932466e2e188b9e94d974eae0446b5c958453ef` (709 fichiers).
Ce nouveau parcours est **distinct du pilote Gateway R10.2-C**, qui reste intact.
Il ne change ni `docker build .`, ni `make build`, ni le Compose historique V1.
Le producteur natif utilise l'image ECC R10.5 exacte testée par R11.0, et le
contrôleur hôte réutilise l'admission, l'analyse des exports, le sandbox de test,
l'autocorrection bornée et le commit conditionné existants. Pas de promotion.

## Périmètre

- Dépôt Git local de confiance et commit explicite ; seuls les fichiers existants
  spécifiés par `--allow` peuvent être retenus dans le résultat. Tests protégés.
- Huit outils ECC, coffre mémoire explicite, hooks et cinq spécialistes read-only
  (plan, tdd, build-fix, code-review, security). Le producteur n'autorise pas le
  shell, write ou patch. Les suggestions de commandes ECC ne sont pas exécutées
  par le plugin. L'autorisation native d'edit est limitée aux chemins choisis ;
  le garde hôte vérifie indépendamment tous les fichiers et modes exportés.
- La délégation observe le lancement et l'attente du vrai enfant via l'API V2 ;
  son contexte constitue un conseil non fiable, pas une approbation. Plan et
  code-review doivent être observés pour retenir l'export. Les 25 agents du
  catalogue ne sont pas tous ouverts dans ce profil. Un échec natif reste FAIL.
- Un seul modèle compatible OpenAI, déjà hébergé par l'opérateur sur un réseau
  Docker **interne dédié**, seul conteneur présent avant le lancement. Aucune
  clé réelle, aucune URL externe, aucun appel automatique à OmniRoute. Le serveur
  doit être de confiance, accepter le jeton factice `local-no-secret` et exposer
  `/v1/models` et `/v1/chat/completions`. Aucun serveur n'est installé par ce patch.
  La vérification du réseau ne prouve pas que le serveur n'a aucun canal externe.
- Le producteur n'est pas un agent G1 qualifié : ne pas utiliser sur dépôts ou
  données non approuvés. Le lock des quatre rôles qualifiés est requis pour les
  tests indépendants. Le profil de test existant accepte actuellement uniquement
  les projets Python `unittest` sans dépendances externes ; pas de nouveau support
  npm en production. Le commit est local, dans une copie, suivi d'un bundle de
  revue. Aucun push/MR, aucune publication, aucune promotion.
- La mémoire est disponible pendant un processus mais le home du producteur est
  temporaire ; pas de conservation entre tâches. R11.0 demeure le test séparé
  de persistance. Les hooks automatiques complets et autres plugins restent hors
  périmètre.

## Prérequis

Python 3.11+, Git, daemon Docker local, image exacte
`sha256:3ca79a5f5ef0f1f1226bb24ebcb6a7b4b0d33dfb28ce123394ec57001a02bea3`,
lock R10.2-C `r10-image-lock/1` et ses quatre rapports voisins, profil seccomp,
scanner Gitleaks Linux/Mac adapté avec SHA vérifié, images qualifiées présentes.
L'image ECC est déjà sur le Mac qui a exécuté R11.0. Elle n'est pas incluse ni
reconstruite par R11.1. Sur VPS elle doit être disponible avec cette identité.
Utiliser un répertoire de sortie neuf sur un FS compatible (tmpfs si nécessaire).
Le daemon et ses réseaux existants ne sont pas reconfigurés par le patch.

## Lancement (exemple à adapter, pas d'appel implicite)

```bash
python3 -m scripts.v2_ecc_local run --help
```

Variables suivantes à fournir par l'opérateur : `PROJECT`, `COMMIT` (40 hex),
`TASK`, `OUT` et `MONITOR` (deux chemins neufs séparés hors projet), `LOCK`,
`SECCOMP`, `SCANNER`, `SCANNER_SHA`, `NETWORK`, `PROVIDER`, `PORT`, `MODEL`.
Le fichier `TASK` contient la consigne, sans secret. Remplacer `app.py` par les
fichiers autorisés ; répéter `--allow` si besoin. Ce lancement envoie le code
admis au serveur choisi et requiert donc une autorisation explicite.

```bash
python3 -m scripts.v2_ecc_local run \
  --source "$PROJECT" --commit "$COMMIT" --task-file "$TASK" --allow app.py \
  --out "$OUT" --monitor-directory "$MONITOR" \
  --lock "$LOCK" --seccomp "$SECCOMP" --scanner "$SCANNER" \
  --scanner-sha256 "$SCANNER_SHA" \
  --network "$NETWORK" --provider "$PROVIDER" --provider-port "$PORT" \
  --model "$MODEL" --authorize-local-provider
```

Le résultat `ecc-local.json` et `qualification.json` se trouvent dans `OUT`.
Le succès ne signifie ni `qualified=true` ni `production_ready=true`. Le bundle
`review.bundle` n'est créé qu'après le contrôle indépendant et le commit local.
Le dossier d'origine n'est jamais monté ni modifié. Aucun réessai fournisseur sur
une erreur d'infrastructure ; une seule correction sur échec de test normal.

## Supervision privée depuis le téléphone

Après création du dossier de suivi, sur l'hôte :

```bash
python3 -m scripts.v2_ecc_local monitor --directory "$MONITOR" --port 8787
```

Le serveur est **loopback uniquement**. Via un tunnel SSH privé depuis un client
qui supporte la redirection locale : `ssh -N -L 8787:127.0.0.1:8787 utilisateur@vps`.
Ouvrir `http://127.0.0.1:8787` dans le navigateur du client. Ne pas exposer le port
sur Internet. La page montre les étapes réelles du contrôleur et les observations
`WAITING`, `REQUEST_OBSERVED`, `WAIT_RETURNED` des cinq spécialistes pour la
phase actuelle. `WAIT_RETURNED` n'est pas une preuve de succès du contenu de la
revue. Aucun texte de modèle, chemin de source, identifiant de session ou secret
n'est exposé. L'heure indique la dernière phase enregistrée, pas un heartbeat.

## Limites de vérification

Tests locaux de contrat, flux de preuves, isolation de réseau (doubles), règles
natives, API de délégation (doubles) et raccordement au contrôleur existant.
Docker et le vrai serveur de modèles ne sont pas exécutés dans la livraison.
L'appel natif `session.context`, le chargement sous le seccomp qualifié, la
réponse du serveur local et le parcours intégré sur un vrai dépôt restent à
vérifier. V1 reste le lancement historique tant que ce candidat n'est pas prouvé.
