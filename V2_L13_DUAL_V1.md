# V2-L13 — Candidat de lancement de deux pipelines V1 (recette synthétique)

**NO-GO production.** Ce lanceur est un banc de recette sur VM jetable. Il crée
uniquement les deux dépôts `fixture-backend` et `fixture-frontend`, de type
`docs`, à partir d'un fichier `result.txt` synthétique. Il n'accepte ni dépôt,
issue, token, modèle distant, script de test arbitraire, ni option `--publish`.
Il ne mesure pas le débit réel, n'autorise pas `MAX_PARALLEL_REPOS=2` dans le
pipeline normal, et ne change ni Compose, ni n8n, ni les workflows GitHub.

## Parcours concret proposé

Le contrôleur hôte conserve le registre privé, le verrou de recette et les
réservations persistantes. Deux superviseurs Docker V1 (image immuable locale
et code contrôlé) exécutent la vraie CLI `main.main()` en livraison locale.
Leurs volumes de données, état, entrée et IPC sont distincts. Le contexte
`Gate` est installé explicitement par l'entrypoint de recette. Aucun réglage
d'environnement n'active ce chemin dans un lancement normal.

Docker ne transmet pas les descripteurs arbitraires à un conteneur. Le lanceur
utilise donc un socket Unix SEQPACKET de bootstrap éphémère, accessible
uniquement dans le volume privé du superviseur. Après contrôle de SO_PEERCRED,
du namespace PID, des montages, du cgroup et du code, l'hôte remet l'endpoint
anonyme déjà associé au run par SCM_RIGHTS, ferme le bootstrap et supprime son
nom. Ce n'est pas un service réseau et aucun endpoint n'est monté chez l'agent.
Les petites commandes de contrôle utilisent le protocole IPC précédent. Une
opération `execute` additionnelle, disponible seulement dans RecipeSession,
autorise une seule invocation pour un jeton actif. Les requêtes volumineuses
passent par une boîte aux lettres privée, bornée à 1 Mio, avec refus des liens,
FIFO et créations répétées. Le contrôleur lit et valide la commande : uniquement
`opencode run` avec les modèles synthétiques connus, cwd exact, options fermées.

Avant l'autorisation, l'hôte crée un sous-cgroup d'invocation exclusif. Pour
chaque tentative, il crée un **nouveau conteneur agent**, sans réseau, sans
socket Docker ni IPC, sans volume d'état ni registre, racine RO, UID 1000, toutes
capacités retirées et no-new-privileges. Le dépôt de travail est RW (la recette
inclut une écriture), les entrées sont RO. Le fournisseur synthétique démarre
sur loopback dans l'agent ; les permissions OpenCode restent injectées. Le
lanceur vérifie `docker inspect` et `/proc` côté hôte, notamment les namespaces,
les inodes de montages, la résidence cgroup, les capacités, le descripteur IPC
absent avant release et l'absence de montage cgroup agent RW. Il ne publie GO
qu'après ces contrôles. Aucune réponse de l'agent ne vaut preuve de terminaison.

Après chaque tentative, la preuve de fin exige `cgroup.kill`, `populated 0`,
la suppression du conteneur identifié et du sous-cgroup. Si création, exécution,
cleanup ou session est incertaine, la réservation peut rester active : aucun
remboursement automatique. L'hôte arrête aussi le parent dédié de chaque
superviseur en fin de run. Le résultat de recette ne peut être positif qu'avec
deux livraisons locales, rejeu indépendant du contenu, observations du faux
fournisseur, nettoyage confirmé et registre vide. L'observation fournisseur
est un diagnostic du même domaine agent ; ce n'est pas une attestation externe.

## Recette sur une machine adaptée

Utiliser exclusivement une VM Linux jetable avec un daemon Docker **local,
rootful, cgroupfs, cgroup v2**, pas de rootless ou userns-remap. Le candidat ne
prend pas encore en charge le pilote systemd. Préparer deux parents directs
exclusifs selon `V2_L10A_CGROUPS_RECETTE.md` (si présent) et le README du harnais :
nom `opencode-bench-<32 hex>`, vides, limites CPU/mémoire/PID au parent,
contrôleurs activés, délégation UID 1000, cgroup.kill et montage RW réel.
Ne pas réutiliser les parents ni les volumes de production. Image V1 locale
revue, construite depuis les sources après ce patch ; aucun pull dans la recette.
L'opérateur hôte est root ; l'agent n'a aucun accès à ce privilège. Les commandes
réelles requièrent une revue de cette topologie et de la sécurité du daemon.

```sh
python -m benchmarks.parity.dual_v1 \
  --out /recette/dual-neuf \
  --image "$IMAGE" \
  --backend-delegate "$BACKEND_DELEGATE" \
  --frontend-delegate "$FRONTEND_DELEGATE" \
  --timeout 900 --execute-synthetic
```

`$IMAGE` doit être un ID `sha256:` local, et les deux variables de délégation
sont des chemins absolus distincts. Répertoire de sortie neuf et chemin court
(limite Unix socket). Garder `dual-v1.json`, les rapports des deux livraisons et
le registre hôte ; si l'exécution échoue, ne jamais recycler les parents avant
réconciliation manuelle. `campaign_admissible` est toujours false. Même un
smoke positif ne suffit pas pour production ni pour V2-L13.3. La validation
fonctionnelle dans un second conteneur et la recette OpenCode/Docker réelle,
les cas hostiles `/proc`/ptrace/SCM_RIGHTS, les mesures de débit, le vrai corpus,
les budgets racine réels et le workflow n8n de déclenchement restent à qualifier.

## Limites explicites

Le pipeline superviseur et l'agent sont dans des namespaces séparés ; ils
partagent UID 1000 mais pas namespace PID, IPC, réseau, ou volume IPC. La
sécurité contre un agent hostile n'est pas démontrée par les tests locaux.
L'adaptateur ne transporte pas toutes les variables d'environnement d'un vrai
projet, et les dépôts docs n'exécutent pas de scripts applicatifs arbitraires.
Le fournisseur et les commandes sont réservés à la recette ; le transport de
production et le profil de tests Maven/Flutter restent hors périmètre. Le
registre de concurrence est configuré à deux runs et un seul jeton dans ce
banc ; `ORIGIN_BUDGET=off` et `ADMISSION_GUARD=off` s'appliquent à la CLI locale
comme dans le harnais précédent, l'admission synthétique restant côté hôte.
Aucun budget réel ou comportement GitLab/n8n n'est ainsi validé. Les limites de
sortie agent sont 128 Kio par flux. Rollback : revert du commit ; préserver les
registres et preuves pour réconciliation. Ne jamais activer les modes de
production à partir de ce dossier.
