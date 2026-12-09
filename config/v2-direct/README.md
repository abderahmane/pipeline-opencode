# V2 : fournisseur HTTPS explicite, sans OmniRoute (pilote non qualifié)

Ce correctif ajoute un transport HTTPS indépendant à `scripts.v2_real_git run`
et `issue-run`. Il ne modifie pas V1, ni le mode OmniRoute existant. L'ancien
appel sans `--provider-config` conserve exactement son transport historique ;
il ne constitue pas un choix implicite de fournisseur OpenCode. Pour un
fournisseur indépendant, sélectionner explicitement le fichier opérateur.

Le fournisseur et le modèle sont des données : `--model fournisseur/modèle`
doit correspondre au champ `provider` du fichier. Le préfixe sert uniquement
à sélectionner/valider le fournisseur ; l'identifiant du modèle sans ce
préfixe est envoyé à l'amont. Le modèle choisi n'est pas fixé dans Python.
Le fichier de configuration ne contient aucun secret. Le fichier clé privé
`--key-file` existant est utilisé, et la clé n'est jamais transmise à l'agent.

## Après qualification seulement

1. Conserver le contexte de build de référence R12.2.1. Reconstruire la
   cible gateway avec `scripts.v2_build_r10 --reuse-build` si le contexte
   de build original et les bases locales vérifiées sont disponibles.
   Le changement de sources invalide volontairement le verrou ancien.
   Requalifier les images avec `scripts.v2_validate` et les preuves ECC
   correspondantes. Ne pas éditer le verrou pour simuler une qualification.
2. Vérifier la disponibilité et l'identité de l'image Squid existante
   `opencode-egress-proxy`. Si absente, sa construction et sa qualification
   sont nécessaires (elles ne sont pas réalisées par ce patch).
3. Vérifier l'absence de conflit avec le sous-réseau dédié 10.214.0.0/24.
   Le proxy n'écoute que sur les réseaux Docker, sans port publié.
   Vérifier et valider le fichier `allowlist.txt` : hôtes exacts autorisés
   par l'opérateur. Aucun domaine choisi par le dépôt cible n'est accepté.
4. Copier `provider.example.json` vers un fichier privé hors des dépôts
   cibles et répertoires de résultats. Remplacer `proxy_image` par l'ID
   SHA256 vérifié de l'image locale du proxy (pas un digest de manifeste).
   Adapter `provider`, `base_url` et l'allowlist si un autre fournisseur est
   autorisé. L'URL est la racine HTTPS de l'API compatible OpenAI, sans `/`
   terminal. La configuration est lue par l'hôte puis transmise à la
   passerelle par le canal privé existant, jamais à l'agent.
5. Démarrer le proxy uniquement via
   `docker compose -f docker-compose.v2-direct.yml up -d --no-build`.
   Utiliser les paramètres existants de `run` ou `issue-run`, en remplaçant
   uniquement les paramètres de sélection suivants :

   ```text
   --model opencode/big-pickle
   --provider-config /chemin/absolu/prive/provider.json
   --egress-network opencode-v2-direct-internal
   ```

   Il faut également les paramètres existants : source, commit, allow,
   lock qualifié, seccomp, scanner, key-file, autorisation et, le cas
   échéant, projet/issue GitLab. Ne pas lancer sur un dépôt sans fichier
   admissible à modifier. Un seul run direct à la fois (IP .60 réservée).

## Protections et limites

Le réseau du run reste interne. Le nouveau réseau d'amont doit aussi être
interne, sans IPv6, et ne contenir que le proxy identifié par son image
locale puis la passerelle du run. Le réseau externe du proxy doit être
exclusif au proxy. Le client HTTP utilise explicitement le proxy ; pas de
redirection ni de proxy ambiant. Les limites de l'agent, l'attestation de la
passerelle, le budget, le contrôle des outils, le ledger et les routes à une
seule entrée du pilote réel restent en place. La politique proxy est une
configuration de confiance de l'opérateur, à qualifier dans Docker.

En mode direct, une requête authentifiée `GET /models` doit fournir pour
le modèle exact un champ `cost` comportant exactement `input`, `output`,
`cache_read`, `cache_write`, tous numériquement nuls. Si le prix manque, est
ambigu, non nul ou si le catalogue est indisponible, aucune inférence n'est
envoyée. Ce contrat est une exigence conservatrice du patch, pas une
affirmation sur le format réellement exposé par OpenCode. Si le fournisseur
ne fournit pas ces informations, le mode direct reste bloqué. Les prix
fournis par l'amont ne constituent pas une garantie indépendante de facture.

**Limite importante :** ceci est un raccordement HTTPS compatible OpenAI,
pas un remplacement de la passerelle par le CLI natif d'OpenCode. Les essais
R12.2.1 ont rapporté HTTP 429 FreeUsageLimitError sur l'API directe alors que
le CLI fonctionne. Le patch ne contourne pas cette restriction et ne promet
pas que Big Pickle fonctionnera par HTTP. Le CLI natif confiné devra faire
l'objet d'une autre décision si ce blocage subsiste. Aucun essai fournisseur
réel ni qualification Docker n'a été réalisé avec ce patch.
