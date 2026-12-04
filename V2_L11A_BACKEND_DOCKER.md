# V2-L11A — Backend Docker de recette, exclusivement synthétique

**Ne pas activer `ECC_PARALLEL_AUDITS`.** Ce backend candidat implémente `prepare`,
`start`, `collect` et `stop` du superviseur, mais aucun appel de production ne le
sélectionne. La commande est une recette des deux handles, pas un benchmark ni
un test d'intégration du registre de production. Les agents ne voient ni socket
Docker, ni dépôt réel, ni registre, ni secret, ni réseau externe. Un succès reste
`campaign_admissible: false`.

## Recette à effectuer sur une VM de recette jetable

1. Avoir d'abord exécuté la recette V2-L10A du README `benchmarks/parity/README.md`
   sur une VM Linux dédiée. Ne pas réutiliser les cgroups de production.
2. Préparer **deux** parents directs distincts, exclusifs, vides, avec le pilote
   du daemon local : `opencode-bench-<32 hex>` (cgroupfs) ou
   `opencodebench<32 hex>.slice` (systemd). Voir les conditions précises dans le
   README V2-L10A : cgroup2 RW, parent et cgroup.procs délégués UID 1000,
   contrôleurs cpu/memory/pids actifs, `cgroup.kill` présent ; limites root-owned
   non modifiables par UID 1000 : au plus 2 CPU, 4 Gio, 512 PID, swap 0 **par parent**.
   Prévoir la capacité totale des deux parents. Les slices systemd doivent rester
   matérialisées et conserver leur identité pendant toute la recette. Ne pas
   chowner récursivement, monter la racine cgroup, modifier le daemon de production
   ni affaiblir les protections pour contourner un refus.
3. Sur cette VM, utiliser l'image V1 **locale** auditée, sans secret, déjà construite
   avec le code actuel (notamment le worker V2-L11A) et les dépendances OpenCode/ECC
   installées hors ligne. Pas de pull automatique. Vérifier l'image, son HOME,
   ses volumes et sa configuration avant la recette. Le backend vérifie aussi
   les empreintes des modules critiques via `/proc/<pid>/root/app/...`.
4. Exécuter en administrateur **de la VM de recette** (contrairement au lanceur
   V2-L10A UID 1000), car les preuves doivent être lues depuis le namespace hôte
   et le nettoyage doit être commandé par l'hôte. Les workers sont UID 1000.
   Aucun accès root n'est accordé à l'agent. Le daemon est local rootful, socket
   Unix standard, cgroup2 ; pas de contexte Docker distant ou rootless.

```sh
IMAGE=sha256:ID_COMPLET_IMAGE_V1_LOCALE_AUDITEE
SECURITY_DELEGATE=/sys/fs/cgroup/NOM_PARENT_SECURITE
REVIEW_DELEGATE=/sys/fs/cgroup/NOM_PARENT_QUALITE
python -m benchmarks.parity.ecc_docker --out /recette/ecc-smoke-neuf \
  --image "$IMAGE" --security-delegate "$SECURITY_DELEGATE" \
  --review-delegate "$REVIEW_DELEGATE" --timeout 900
```

Le répertoire doit être neuf, absolu, canonique et hors du checkout. Le parent
n'exécute que les commandes Docker bornées, sans environnement du shell, et les
opérations Git via le helper existant. Il crée un vrai dépôt synthétique neuf,
deux copies privées de son arbre et un paquet d'entrée monté RO. Aucun dépôt
arbitraire n'est accepté. Les deux handles sont préparés avant lancement, puis
lancés avant collecte ; les précontrôles se font successivement et le chevauchement
n'est pas garanti. Le rapport n'est donc **pas** une mesure du gain de parallélisme.

## Preuves et conditions d'arrêt

- Le parent inspecte le daemon et le PID hôte : ID image/conteneur, utilisateur,
  rootfs RO, réseau none, PID/net/mount namespaces privés, cgroup parent attendu,
  CapEff/CapPrm/CapBnd à zéro, NoNewPrivs, seccomp actif. Montage du dépôt et du
  code RO, cgroup2 RW uniquement du parent dédié, aucun montage imbriqué dans les
  arbres protégés. Inodes des sources comparés à `/proc/<pid>/root`, statvfs RO
  sur le dépôt et `.git`. Pas de lecture de preuve depuis une sortie IA.
- Avant l'IA, une entrée de confiance attend `PROBE`, exige EROFS à une création
  témoin dans le dépôt et `.git`, et attache un enfant jetable à un sous-groupe.
  L'enfant appelle `setsid`. L'hôte vérifie lui-même le PID, le PPID, le namespace
  PID, le groupe exact, le SID et le temps de démarrage Linux. Il écrit `cgroup.kill`
  dans le sous-groupe exact, attend disparition du PID/identité et groupe vide,
  puis autorise l'audit. L'entrée est non dumpable et le parent exige que son
  répertoire `/proc/<pid>/fd` soit root-owned. Cela reste un contrôle candidat,
  pas une preuve de sécurité contre toutes les techniques d'évasion.
- Le worker appelle `observe_v1_attempt` avec le vrai `run_task`, une tentative,
  pas de fallback, faux fournisseur loopback, prompt/commande ECC historique.
  Son JSON ne contient aucun booléen de preuve. La durée n'est pas un coût ;
  elle est seulement bornée par l'observation du parent.
- Au nettoyage le parent vérifie l'identité du parent dédié, écrit son
  `cgroup.kill`, exige `cgroup.events: populated 0` **récursif** et `cgroup.procs`
  vide, supprime le conteneur identifié, vérifie son absence par un listing
  Docker réussi, puis revérifie le parent. Un simple arrêt du CLI n'est pas une
  preuve. Une création Docker au résultat incertain reste un échec de nettoyage.
  Les deux handles reçoivent une tentative de nettoyage même en cas d'erreur.
- Empreintes indépendantes avant/après du dépôt (y compris `.git`) et du code,
  sortie limitée, refus des champs inattendus. Les données du verdict restent
  non fiables. La recette ne valide pas le routage OmniRoute, les budgets réels,
  les mutations hostiles en production ou la compatibilité du vrai client V1.

Conserver `ecc-smoke.json` même si la commande échoue, le journal de l'opérateur,
les ID d'image et les observations du noyau. Exiger les deux verdicts synthétiques
PASS, les deux preuves host/witness/cleanup et `smoke_passed: true`. Une absence
ou un refus n'est pas un résultat positif. En cas d'arrêt incertain, isoler la VM,
ne pas relancer dans le même parent, inspecter le daemon et les cgroups, ne pas
lancer de production. Une disparition de slice systemd est un refus, pas un succès.

Le backend repose sur une VM administrée et quiescente, un daemon local et une
image de confiance, sans autre acteur privilégié. Le verrou local est coopératif.
La preuve réelle doit être obtenue sur le noyau/daemon effectifs ; les tests de
fixtures ne peuvent pas la remplacer. L'activation dans `run_ecc_checks`, le
raccordement production, la campagne V2-L10A, l'approbation des seuils et la
qualification V2-L11A restent séparés. Retour arrière : revert du patch unique.
