# Lot 9 — consolidation des trois blocs (candidat)

## Base et périmètre
ZIP (5) SHA-256 `53de46a38bdddfdbbb008af071d751259571ff4e67f02205be51cb0609a5dde2`,
complété dans cet ordre par `opencode-V2-L09-WP1-contract-capture.patch` et
`opencode-V2-L09-consolidation-socle.patch`. Patch incrémental à appliquer après ces deux.
L'image `opencode-recette-v2-fixed` existante n'a pas été reconstruite.

### Bloc 1 — admission / preflight
Le nouveau preflight appelle le contrat structurel unique via `v2_admission` sur huit cas.
L'attestation de build contient le lanceur, le lock et les binaires plateforme trouvés.
Le Dockerfile V2 prépare cette attestation pour une future construction autorisée.
L'ancien `_probe` reste disponible pour les tests historiques, mais n'est plus utilisé
par le preflight V2. Aucun fichier V1 ni verrou de promotion modifié.
`admission_ok` est volontairement faux, et le preflight retourne 1 : la preuve de build,
les modèles auxiliaires et l'isolation comportementale ne sont pas encore qualifiés.
La liste des paquets n'est pas une preuve indépendante de l'intégrité de toute la chaîne npm.

### Bloc 2 — gateway / audit
`v2_ledger` enregistre les tentatives, alias, modèles, empreintes des corps,
empreintes des textes et appels d'outils ; assemblage des fragments SSE.
`phase_gateways` refuse la réutilisation du jeton entre phases. En mode ledger,
le gateway n'accepte que les six clés de corps observées au WP1.
Le contrôle pur `reconcile` rapproche les textes et arguments des messages du registre,
refuse les réponses non attribuées et les sessions actives. Les tests utilisant
un registre construit à partir des pages capturées sont des tests synthétiques,
pas une preuve indépendante. Les réponses de titre/compaction ne sont pas
identifiées automatiquement par simple différence de comptes.

### Bloc 3 — recette et canaris
`v2_permission_probe` passe de 8 à 16 cas par variante : secrets synthétiques,
chemins externes, lien symbolique, `..`, lien dur. Les permissions de production
ne sont pas modifiées. Ces canaris peuvent révéler une violation ; ne pas
modifier l'attendu pour masquer un échec.
`v2_security_recipe` teste le gateway Python avec le vrai CLI et un amont
synthétique dans le même conteneur (boucle locale seulement).
`v2_isolated_recipe` crée des conteneurs distincts sur des réseaux Docker internes,
sans pull ni build ; tripwire joignable pour le test de détournement, puis déplacé
sur un autre réseau pour le test TCP avec contrôle positif. Les conteneurs sont
arrêtés avant copie ; l'auditeur reçoit les instantanés en lecture seule, copie
les données dans son espace isolé et relit les pages. Le registre est conservé
hors du conteneur agent. L'arrêt Docker n'est PAS une attestation cgroup.
Le test TCP ne démontre pas l'interdiction exhaustive de l'egress ou du DNS.
Les snapshots contiennent uniquement des données synthétiques ; vérifier avant partage.
Les liens/spéciaux et tailles excessives sont refusés par le collecteur.

## Recette proposée
Depuis le checkout appliqué, Python 3.11+ sur l'hôte :
```
python3 scripts/v2_isolated_recipe.py --repeat 1 --out "$HOME/Downloads/lot9-isolated-r1"
```
Ensuite, si les résultats le permettent, répéter avec `--repeat 3` dans un dossier neuf.
Aucune exécution Docker n'a été effectuée par le développeur dans cet environnement.
Le statut `PASS` ne vaut que pour le cas testé, `qualified` reste faux.

## Restant / critères non atteints
- Rejouer le preflight sur le runtime réel et qualifier l'identité de build ; pas de reconstruction sans accord.
- Qualifier l'inventaire des fournisseurs/modèles et les agents auxiliaires, notamment le titre.
- Rejouer les nouveaux canaris et l'audit paginé à services séparés sur Docker ; confirmer la pagination terminale réelle.
- Compléter la matrice de Claude : Git, confinement shell, configuration globale/JSONC/plugins/skills, substitutions,
  annulation, quiescence cgroup, chemins d'échec, DNS/egress, provenance par run et variantes supplémentaires.
- Le contrôle des worktrees est un socle non raccordé à l'exécution du pipeline. Le preflight reste fermé.
- Les scripts de recette, l'image future et la topologie n'ont pas été qualifiés en intégration.
- Suite globale, Ruff et mypy non rejoués (outils Ruff/mypy/Docker absents).

Verdict : GO développement/recette isolée, NO-GO clôture et production.
