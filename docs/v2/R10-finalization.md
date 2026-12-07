# R10.1 — Consolidation du pilote local V2

Base : candidat R10, 613 fichiers, sans les deux fichiers parasites. Aucun
module V1 de production n'a été modifié. PILOT_ONLY, fail-closed, aucun
fournisseur réel, aucune publication, aucun téléchargement automatique.

## Développements

- Le point d'entrée local passe par les fonctions historiques
  `_run_task_guarded` et `_test_with_autocorrect`. Le runner et les alias V1
  sont interceptés par identité pendant ce parcours mono-thread ; les appels
  non autorisés lèvent une erreur. Les tests du dépôt sont isolés. La boucle
  historique complète (issues, publication, ECC) reste explicitement désactivée.
- G3 exécute 20 défis natifs parent/enfant et un canari du bac à sable de tests,
  avec témoin d'effet, ledger, lecture indépendante du store et cache par cas
  sur identité de politique, image et environnement. Toute preuve manquante
  reste bloquante. G2 ajoute un vrai fichier témoin hôte et trois courses de
  renommage/lien dans un helper fixe, sans relâcher le profil de l'agent.
- Les exports synthétiques déjà vérifiés disposent d'un checkpoint durable
  et d'une reprise idempotente avant/après application. Le keeper doit avoir
  le même identifiant et la même date de démarrage ; sinon le run est perdu.
  Sans checkpoint vérifié, la reprise refuse l'application et conserve les
  preuves (ABORTED/LOST). Le nettoyage terminal est explicite et contrôlé.
- Les dépendances Python préparées hors ligne peuvent être vérifiées par le
  hash du lockfile et de l'archive, chargées dans un volume distinct et montées
  en lecture seule exclusivement pour le profil test sans réseau. Aucun
  installateur réseau n'est activé. Tests unittest à commande fixe disponibles.
- Le verrou d'image couvre les modules historiques utilisés par le pilote.
  Le Makefile inclut les tests R10 dans la cible V2.

## Limites restantes et qualification

Cette consolidation n'est pas une implémentation intégrale du contrat réel de
publication V2. Restent hors du périmètre testé : sélection d'un dépôt réel et
admission de ses dépendances, raccordement de toute la boucle issue/MR et du
fournisseur réel, contrôles négatifs B0 dans G2 et inventaire exhaustif des
variantes de permissions, reprise d'une exécution interrompue avant preuve
vérifiée (refus conservateur), code 126 universel, cache fin G2. Le choix du
modèle et du budget et l'autorisation réseau nécessitent une décision humaine.
La provenance npm est limitée au manifeste du binaire existant, non au tarball.

Les tests locaux utilisent des doubles pour Docker. Ni la construction, ni
les probes Docker, ni la campagne G0–G4, ni une exécution réelle du runtime
n'ont été effectuées. Ruff, mypy et la suite exhaustive restent non exécutés.
La disponibilité des bases locales et de Linux cgroup v2 doit être vérifiée.
Aucun verdict de production, aucune promotion automatique.
