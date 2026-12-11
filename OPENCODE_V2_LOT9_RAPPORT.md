# Lot 9 — rapport de préparation (9.1 bloquée)

**Arrêt obligatoire à 9.1.** `npm view @opencode/cli@2.3.0 version dist.integrity --fetch-retries=0 --fetch-timeout=8000` a échoué avec `EAI_AGAIN registry.npmjs.org`. Docker et opencode ne sont pas installés. Aucun lockfile, image, événement réel ou canari réel n'a été produit. Aucun appel IA, aucune promotion. Les étapes 9.2–9.6 ne sont pas exécutées, conformément au prompt Claude.

## Base et tests
Base reconstruite depuis `pipeline-opencode-main (2).zip` puis les quatre patches des lots 1–8 (pas l'archive intégrée de Claude, non fournie). `make opencode-v2-test` : 174 réussites avant, 185 après (11 nouveaux tests); aucun échec dans ce périmètre. Suite générale non rejouée : les 3470 réussites et quatre échecs cités par Claude ne peuvent pas être rapprochés de cette révision sans ses logs et son archive. Aucun résultat avant/après de suite générale n'est revendiqué.

## Procédure humaine exacte (hôte dédié)
1. Appliquer ce patch après les lots 1–8; vérifier et commiter les fichiers du patch. Utiliser un hôte sans credentials de production, sans socket monté dans le conteneur et avec une image V1 de référence revue.
2. `npm view @opencode/cli version dist-tags --registry=https://registry.npmjs.org` puis `npm view @opencode/cli@2.3.0 version dist.integrity --registry=https://registry.npmjs.org`. Si le paquet ou la version ne correspond pas, arrêter; ne pas changer la version silencieusement. Conserver la sortie.
3. `make opencode-v2-lock && make opencode-v2-lock-check`. Examiner les URLs et intégrités, commiter seulement le lockfile dans ce commit. Vérifier que l'arbre est propre.
4. `make opencode-v2-build && make opencode-v2-smoke`. Ne pas poursuivre si une commande échoue.
5. `make opencode-v2-recipe V2_REPORT=/tmp/opencode-v2-lot9-recipe.json` (fichier neuf).
6. `make opencode-v2-capture V2_REPORT=/tmp/opencode-v2-lot9-recipe.json V2_CAPTURE=/tmp/opencode-v2-lot9-cli.json` (fichier neuf). Ce script vérifie révision, hash du lockfile, identités d'image et statut de la recette, puis capture les quatre sorties CLI dans des conteneurs sans réseau, sans montage hôte, lecture seule et privilèges réduits. Il ne lance aucune tâche de développement. Examiner et expurger les sorties avant partage. Les rapports ne sont pas une attestation cryptographique ni une autorisation.
7. Fournir les deux JSON, les sorties npm et les logs de build/smoke. N'entamer 9.2 qu'après succès réel. En cas d'échec, conserver le verrou et diagnostiquer.

## Tableau des propriétés à observer
| Propriété | État |
|---|---|
| Paquet @opencode/cli 2.3.0, lock SHA-256 | Non vérifié, lock absent |
| Flags CLI et config résolue | Non observés |
| Identifiants et états terminaux parent/enfant | Non observés |
| Annulation, 429, timeout, flux vide | Non observés |
| Compteurs et coûts fournisseur | Non observés |

## Parité ECC (état préparatoire, pas de validation réelle)
| Fonction | Équivalent préparé | État |
|---|---|---|
| plan, tdd, code-review, security, build-fix | adaptateur ecc_v2 | partiel, non raccordé |
| hooks, mémoire | aucun équivalent démontré | absent/non vérifié |
| AgentShield | aucun équivalent démontré | non vérifié |
| Publish Gate | Python V1 inchangé | V2 non raccordé |
| Conventional Commits | adaptateur ecc_v2 | partiel |

## Canaris et exigences restantes
Lecture/écriture secrets synthétiques, hors worktree, git write, shell et bash -c, surcharge de config, egress : tous non exécutés. À tester sur le runtime réel, avec tentative effective et preuve d'absence de mutation ou connexion. Collecteur authentifié, arrêt des processus et requêtes, restauration exhaustive (fichiers ignorés/non suivis, liens, modes), comptabilité amont et isolation du marqueur restent ouverts. Les worktrees ne constituent pas une sandbox. Le marqueur, require_v1, le runner et le Publish Gate V1 n'ont pas été modifiés. Aucun chemin V2 pilote ajouté. Aucun benchmark ou déploiement.

## Limites du nouveau script
Les tests vérifient les arguments et les contrôles d'identité, pas Docker réel. Les sorties CLI sont des diagnostics non authentifiés cryptographiquement. La limite de taille est vérifiée après capture en mémoire; ne pas utiliser sur une image non revue. Les images doivent être exemptes de secrets incorporés. La recette n'autorise jamais la production.

Révision locale de référence (lots 1–8 reconstruits) : `13b34626951610bfa48d41bf48e8692965590ae5`.


## CORR-A — checkout et archive
Les outils de recette et de capture refusent une archive sans `.git`, ainsi qu'un dépôt corrompu ou une configuration Git non autorisée. Cloner ou initialiser un dépôt local propre, relu et sans identifiants de production ; commiter les sources et le lockfile vérifiés avant la recette. Une empreinte de contenu d'archive produite par l'inventaire de qualification n'est jamais une révision Git ni une preuve de provenance. Les lectures Git utilisent un environnement isolé et borné, sur un checkout local à l'arrêt (pas de modification concurrente). CORR-A ne fournit ni lockfile, ni image, ni événement natif OpenCode 2 ; le verrou de production reste inchangé.


## État V2-L09 après CORR-A / CORR-B

| Étape | État | Motif / préparation disponible |
|---|---|---|
| 9.1 — identité et recette | Préparation seulement ; recette non exécutée avec succès | Réseau npm indisponible lors de la tentative initiale ; nom du paquet non confirmé, aucun lockfile ni binaire V2 vérifié. Scripts de recette/capture préparés. |
| 9.2 — observation des flux | Non exécuté | Aucun binaire V2 ni fixture d'événement réelle. |
| 9.3 — collecteur | Non exécuté | Dépend des flux de 9.2 ; aucun contrat d'événement confirmé. |
| 9.4 — pilote isolé | Non exécuté | Dépend de la recette et du collecteur ; aucun pilote réel. |
| 9.5 — parité ECC | Non exécuté | Adaptateur préparatoire seulement ; aucune parité démontrée. |
| 9.6 — canaris | Non exécuté | Aucun runtime V2 qualifié pour exécuter les canaris. |

CORR-A consolide l'image de test, le typage et les lectures Git ; CORR-B
clarifie le nommage et la documentation, sans raccorder V2. Voir
[benchmarks/README.md](benchmarks/README.md) : les répétitions hors ligne et
inventaires ne remplacent aucune preuve 9.x. Aucun verdict de promotion.

Non vérifié : identité/version du paquet npm, intégrité du lockfile, image
Docker V2 réelle, comportement CLI, états parent/enfant, annulation, retries
amont, confinement, canaris effectifs, preuve de budget et parité ECC.
La disponibilité des sources PA 0.6.4 et n8n V14 ne lève aucun de ces blocages.
