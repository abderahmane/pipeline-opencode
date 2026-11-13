# OmniRoute dans le pipeline OpenCode

## Architecture et sécurité

- `agent` (10.213.0.30) appelle `http://omniroute:20128/v1` sur le réseau Docker interne.
- `omniroute` (10.213.0.50) ne rejoint que `pipeline-internal` et sort vers les fournisseurs via `egress-proxy:3128`.
- Squid applique `allowlist-omniroute.txt`, séparée de celles du pipeline, de l'agent et du scanner.
- Le Dashboard et l’API `/v1` utilisent le mode mono-port officiel `PORT=20128`. Le port est publié uniquement sur `127.0.0.1` (modifiable via `OMNIROUTE_DASHBOARD_HOST_PORT`).
- Redis est isolé sur `omniroute-private`, réseau interne partagé uniquement avec OmniRoute ; il est non publié et possède son propre volume.
- `.env.omniroute` contient les secrets du serveur OmniRoute ; `.env.agent` contient uniquement la clé API cliente `OMNIROUTE_API_KEY` en plus des clés IA habituelles.

La configuration utilise `PROXY_FAIL_OPEN=false` (valeur par défaut documentée) : OmniRoute doit refuser la requête si le proxy affecté est indisponible, sans basculer en direct. Le réseau Docker `pipeline-internal` est `internal: true`, ce qui constitue la barrière réseau supplémentaire contre une sortie directe.

## Préparation

```bash
cp .env.omniroute.example .env.omniroute
# Remplacer toutes les valeurs factices par des secrets uniques (openssl rand -hex 32).
cp .env.agent.example .env.agent  # si ce fichier n'existe pas déjà
# Dans .env.agent, renseigner OMNIROUTE_API_KEY après sa création dans le dashboard.
```

Ne jamais copier `GITLAB_TOKEN`, `TELEGRAM_BOT_TOKEN` ou `AGENT_RUNNER_TOKEN` dans `.env.omniroute`. Ne pas committer `.env.omniroute` ni `.env.agent`.

## Démarrage

OmniRoute est facultatif : les commandes agent classiques ne chargent pas son overlay. Pour l’utiliser, ajoutez `OMNIROUTE=1` à `make agent-up`, `make run-agent` ou `make check-agent`.

**Image explicite sans telechargement** : definir `OMNIROUTE_IMAGE` dans le `.env`
**racine** ou l'exporter dans le shell (pas dans `.env.omniroute`, qui est
uniquement l'`env_file` du service). `pull_policy: never` interdit le pull.
Privilegier l'image locale `opencode-pipeline/omniroute:3.8.53-fail-closed`
**seulement apres construction et validation** ; en son absence, une image
tierce deja en cache reste utilisable par choix conscient, mais ne prouve
aucun correctif fail-closed. La selection explicite seule ne valide pas
la provenance d'une image.

```bash
# Exemple apres la construction et la validation de l'image corrigee :
export OMNIROUTE_IMAGE=opencode-pipeline/omniroute:3.8.53-fail-closed
docker image inspect "$OMNIROUTE_IMAGE" >/dev/null || exit 1
```

```bash
make egress-up
make omniroute-up  # démarre OmniRoute ET le relais Dashboard
# Puis, pour utiliser la passerelle avec l’agent :
make check-agent OMNIROUTE=1
# Dashboard local : http://127.0.0.1:20128
```

Le relais attend que le healthcheck OmniRoute soit sain. Lors d'une recréation ou
d'un redémarrage d'OmniRoute effectué **avec Docker Compose**, Compose redémarre
aussi le relais (`depends_on.restart: true`, Compose v2.17+) : il re-résout
l'adresse IPv4 d'OmniRoute et réinstalle son filtrage sortant avant Nginx.
Le healthcheck du relais (toutes les 15 secondes) compare l'IP resolue
a l'IP autorisee au demarrage. En cas de changement d'IP ou de panne DNS,
il retire les exceptions de sortie et arrete Nginx. Docker redemarre alors
le relais (`restart: unless-stopped`) qui recalcule son filtrage, y compris
apres les modifications hors Compose. Une interruption reste possible.
La validation dans Docker reel reste necessaire.

Connecter les fournisseurs IA dans le dashboard. Créer ensuite une clé dans **Dashboard → API Keys** puisque `REQUIRE_API_KEY=true`. Reporter cette clé dans `.env.agent` sous `OMNIROUTE_API_KEY`.

## Configuration OpenCode

Le service agent monte `OPENCODE_CONFIG_HOME` (défaut `${HOME}/.opencode-config`) en lecture seule sur `/home/node/.config/opencode`. Ajouter à ce répertoire un `opencode.json` généré par l'intégration OmniRoute. Le champ `baseURL` doit être `http://omniroute:20128/v1` et la clé doit être référencée par variable d'environnement, jamais écrite en clair : `{env:OMNIROUTE_API_KEY}`.

Pour générer le catalogue depuis le poste hôte, installer le CLI OmniRoute puis exécuter `omniroute setup-opencode` contre le dashboard local. Exemple :

```bash
npm install -g omniroute
export OMNIROUTE_API_KEY='oma_live_...'  # même clé que dans .env.agent
omniroute setup-opencode --remote http://127.0.0.1:20128 --api-key "$OMNIROUTE_API_KEY"

CONFIG_DIR="${OPENCODE_CONFIG_HOME:-$HOME/.opencode-config}"
mkdir -p "$CONFIG_DIR"
cp "$HOME/.config/opencode/opencode.json" "$CONFIG_DIR/opencode.json"
python3 - "$CONFIG_DIR/opencode.json" <<'PYCONFIG'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
s = p.read_text()
s = s.replace("http://127.0.0.1:20128/v1", "http://omniroute:20128/v1")
s = s.replace("http://localhost:20128/v1", "http://omniroute:20128/v1")
p.write_text(s)
PYCONFIG
```

Vérifier dans le fichier final que `baseURL` vaut `http://omniroute:20128/v1` et que `apiKey` référence `{env:OMNIROUTE_API_KEY}`. Le montage agent est en lecture seule. Ne pas remplacer un `opencode.json` existant sans fusionner ses autres providers.

Le conteneur agent reçoit `OMNIROUTE_API_KEY` depuis `.env.agent`. `PIPELINE_AGENT_ENV_ALLOW_EXTRA=OMNIROUTE_API_KEY` autorise explicitement cette seule variable dans l’environnement assaini des sous-processus ; le préfixe global `OMNIROUTE_` n’est pas autorisé. Le montage OpenCode est en lecture seule.

## Vérifications

```bash
docker compose -f docker-compose.egress.yml -f docker-compose.agent.yml -f docker-compose.omniroute.yml -f docker-compose.omniroute-dashboard.yml config
docker compose -f docker-compose.egress.yml -f docker-compose.agent.yml -f docker-compose.omniroute.yml -f docker-compose.omniroute-dashboard.yml ps
docker compose -f docker-compose.egress.yml -f docker-compose.agent.yml -f docker-compose.omniroute.yml -f docker-compose.omniroute-dashboard.yml logs --tail=100 egress-proxy omniroute omniroute-dashboard-relay
make check-agent OMNIROUTE=1
```

Depuis le conteneur agent, vérifier la résolution et l'API :

```bash
docker compose -f docker-compose.egress.yml -f docker-compose.agent.yml -f docker-compose.omniroute.yml -f docker-compose.omniroute-dashboard.yml exec agent node -e '
fetch("http://omniroute:20128/v1/models", {headers:{Authorization:"Bearer "+process.env.OMNIROUTE_API_KEY}}).then(async r => { console.log("HTTP", r.status); console.log(await r.text()); }).catch(e => { console.error(e); process.exit(1); });'
```

Après un appel réel à un modèle, contrôler les refus Squid :

```bash
docker compose -f docker-compose.egress.yml -f docker-compose.agent.yml -f docker-compose.omniroute.yml -f docker-compose.omniroute-dashboard.yml logs egress-proxy 2>&1 | grep TCP_DENIED
```

Ajouter uniquement le domaine exact du fournisseur activé dans `docker/egress-proxy/allowlist-omniroute.txt`, puis reconstruire/redémarrer le proxy :

```bash
docker compose -f docker-compose.egress.yml build egress-proxy
docker compose -f docker-compose.egress.yml -f docker-compose.agent.yml -f docker-compose.omniroute.yml -f docker-compose.omniroute-dashboard.yml up -d egress-proxy omniroute omniroute-dashboard-relay
```

## Images reproductibles, sans téléchargement implicite

Par défaut, certains tags de base (`redis:7-alpine`, `nginx:1.27-alpine` et
`python:3.13-slim` pour le scanner) restent flottants **pour préserver les
installations déjà en cache**. En production, configurez des références de
registre `nom@sha256:<64 chiffres hexadécimaux>` vérifiées par l'opérateur :

- `OMNIROUTE_IMAGE` : image serveur OmniRoute ;
- `OMNIROUTE_REDIS_IMAGE` : base Redis ;
- `OMNIROUTE_RELAY_NGINX_IMAGE` : base Nginx du relais (argument de build) ;
- `SCANNER_BASE_IMAGE` : base Python du scanner, uniquement si ce service est utilisé.

Ces variables de substitution Docker Compose doivent se trouver dans le `.env`
**racine** ou dans le shell (pas seulement dans `.env.omniroute`).
Le script `scripts/check_image_pins.py` vérifie la **syntaxe** des digests
avant déploiement, sans réseau ni téléchargement (il échoue tant que les
variables ont leurs valeurs flottantes par défaut) :

```bash
python3 scripts/check_image_pins.py
# Ajouter --scanner si le scanner est déployé.
```

Cette validation syntaxique **ne prouve pas** qu'un digest est authentique,
à jour ou présent localement : contrôler sa provenance puis la présence en
cache avec `docker image inspect` avant tout changement. Le relais peut
nécessiter une reconstruction locale (sans `--pull`) pour prendre en compte
`OMNIROUTE_RELAY_NGINX_IMAGE`. **Ne pas inventer des digests.**

## Tests d'intégration réels du relais (facultatifs)

Les tests habituels restent 100 % hors Docker. Le test réseau peut être
exécuté **uniquement à la demande**, si l'image du relais est déjà présente
localement (sans pull), avec un Docker Engine disponible :

```bash
OPENCODE_RELAY_DOCKER_TEST=1 OMNIROUTE_RELAY_TEST_IMAGE=relay-local:tag \
  python3 -m pytest -q tests/test_omniroute_relay_runtime.py
```

Le test crée des réseaux et conteneurs éphémères au nom aléatoire, puis les
supprime sans toucher aux services de production. Il vérifie le dashboard
HTTP, le filtrage de sortie IPv4/IPv6, le UID Nginx et la réaction à la
disparition d'OmniRoute. Ne pas l'activer dans une CI sans démon Docker
isolé. Il ne remplace pas une revue complète des règles de pare-feu.

## Limites à valider avant production

- L'image OmniRoute n'a plus de `latest` implicite : `OMNIROUTE_IMAGE` est exigee par Compose (dans `.env` racine ou le shell), avec `pull_policy: never`. Le correctif source n'est PAS actif tant que l'image locale n'a pas ete construite et validee.
- `npm`, `node`, `mvn` et autres tests ne recoivent plus les secrets API IA par leur environnement. L'agent refuse de demarrer si la protection `/proc` n'est pas disponible. **Limite critique** : le stockage OAuth OpenCode est encore monte dans le meme conteneur que les tests ; il reste potentiellement lisible sous le meme UID. Pour des depots non fiables, isoler OpenCode et les tests dans des conteneurs distincts avant d'utiliser un compte ChatGPT.
- La liste des domaines est une base initiale, pas une liste exhaustive de tous les providers/flux OAuth. Compléter par observation des refus Squid.
- Le healthcheck `node healthcheck.mjs` suit le guide Docker OmniRoute ; la prise en charge effective du proxy par chaque flux/provider et le parcours OpenCode doivent être validés sur un run réel. Le `docker compose config` seul ne prouve pas l'accès aux modèles.
- OmniRoute peut nécessiter davantage de mémoire pour les requêtes de très grand contexte ; ajuster `OMNIROUTE_MEM_LIMIT` après mesure, sans dépasser la mémoire disponible sur l'hôte.
