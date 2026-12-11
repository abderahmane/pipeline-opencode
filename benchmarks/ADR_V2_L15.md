# V2-L15 — ADR : écriture parallèle dans un dépôt

**Statut : reporté / étude uniquement.** Aucun agent supplémentaire en écriture,
aucun intégrateur de patches dans le pipeline. Les V2-L11 et V2-L13 n'ont pas été
mesurés sur le vrai runtime ; il n'existe donc aucune preuve de bénéfice net.
Le pack fournit PA 0.6.4 et n8n V14 ; leurs contrats restent à valider.

## Options

| Option | Avantage | Risque / coût | Décision provisoire |
|---|---|---|---|
| A : un développeur par issue | Référence, intégration simple | Latence des tâches longues | Conserver |
| B : deux copies indépendantes, intégration ordonnée | Chemins critiques potentiellement réduits | Conflits sémantiques, contrats, rework et budget | Reporter |
| C : issues distinctes découpées par PA | Dépendances et responsabilités explicites | Coordination de MR et contrats partagés | Préférer si PA peut découper |

## Graphe et frontière de confiance proposés

```
PA + validation humaine -> contrat et commit gelés
                          -> copie A -> diff A -> contrôle du diff
                          -> copie B -> diff B -> contrôle du diff
                                  -> intégration ordonnée approuvée
                                  -> nouvel arbre immuable
                                  -> tests + audits indépendants
                                  -> Publish Gate -> une MR candidate
```

Les copies sont indépendantes ; un worktree Git n'est pas une sandbox. En
cas de conflit, ne pas résoudre automatiquement avec une IA : retourner à PA
ou à un développeur unique, puis refaire toutes les validations sur le nouvel
arbre. Les fichiers générés, lockfiles, migrations DB, schémas, interfaces API,
ports, caches et fixtures sont des ressources partagées potentiellement
conflictuelles même lorsque les `write_set` déclarés ne se recouvrent pas.
Les permissions métier restent consultatives tant que leur fiabilité n'a pas
été mesurée ; les protections des secrets et politiques restent bloquantes.

## Matrice de recette à exécuter après les prérequis

| Cas | Attendu | État |
|---|---|---|
| Même fichier / mêmes lignes | Conflit détecté, candidat bloqué | Non exécuté |
| Fichiers différents / contrat incompatible | Tests d'intégration échouent, candidat bloqué | Non exécuté |
| Symlink / sortie de copie | Refus par sandbox, fichiers protégés inchangés | Non exécuté |
| Contrat modifié hors périmètre | Diff réel examiné ; arbitrage PA | Non exécuté |
| Migrations ou lockfiles concurrents | Réservation exclusive ou séquence approuvée | Non exécuté |
| Crash pendant intégration | Aucun arbre partiellement validé, état incertain conservé | Non exécuté |
| Snapshot périmé / mutation tardive | Toutes preuves invalidées | Non exécuté |
| Rejeu / injection entre agents | Refus ; aucune extension de droits | Non exécuté |
| Budget partagé épuisé | Refus avant nouvel appel | Non exécuté |

## Benchmark conditionnel (pas un résultat)

Au moins cinq répétitions par tâche et par bras A/B/C ; corpus apparié et ordre
randomisé ; commit, critères, modèles, budgets, conditions d'exécution figés.
Mesurer T1 pipeline, T2 relecture, T3 clôture, intégration, rework, coûts
attribuables, médiane et IQR ; aucune disparition de modification, aucune
régression critique, aucun conflit connu non détecté sur le corpus. Fixer les
seuils avant mesure, avec proposition initiale de gain T1 >= 25 % et surcoût
<= 15 %, à faire approuver (ne pas extrapoler depuis les audits du V2-L11).
Le coût opaque est non concluant pour la décision économique. L'écriture
parallèle n'est pas activée si le gain net n'est pas démontré.

Rollback : arrêter et drainer les exécutions, isoler les réservations
incertaines, détruire uniquement les copies jetables, conserver les preuves
et le ledger, revenir à A. Ne jamais restaurer un dépôt partagé ni écraser
les modifications d'autrui. Aucun patch d'écriture concurrente sans accord
séparé et qualification du V2-L13.
