# Outils de recette hors ligne — feuille de route V2-L

Ces outils sont autonomes, hors ligne et sans raccordement au runner de production.
Ils ne déclenchent aucun modèle, aucune publication ni migration. Les inventaires
peuvent lire des fichiers locaux et interroger Git en lecture seule, de manière
bornée. Ils ne vérifient ni la provenance distante ni les contrats d'exécution.
Les identifiants V2-Lnn désignent la nouvelle feuille de route, pas `LOTS.md`.

| Outil | Ce que c'est | Ce que ce n'est pas | Lot restant / distinction |
|---|---|---|---|
| `parity_dry_run` | Répétition du protocole sur données synthétiques ; `report()` rejette toute vraie mesure. | Ce n'est pas le harnais réel de parité. | V2-L10A (V1), puis V2-L10B (parité après recette V2-L09). |
| `audit_parallel_dry_run` | Prototype de fonctions pures sur fixture figée, aucun lien avec `ecc.py` ; `RootLedger` expérimental. | Ce n'est pas une exécution d'agents ni le registre autoritatif. | V2-L11A/B ; ne pas réutiliser ce registre pour V2-L14A. |
| `integration_readiness` | Inventaire d'empreintes et d'ancres PA/n8n ; `contract_verified: False`. | Ce n'est pas une preuve de contrat, d'admission ou d'isolation. | V2-L12 et V2-L13 ; aucun déverrouillage. |
| `cost_readiness` | Rapprochement d'un export normalisé de recette ; le fournisseur du pipeline n'expose aucun compteur de tokens. | Ce n'est pas un registre de budget cumulé par issue d'origine ni une facture. | V2-L14A (budget), puis V2-L14B (mesures et routage). |
| `qualification_readiness` | Inventaire d'empreintes, `decision: no-go` par construction. | Ce n'est pas une qualification validée ni une autorisation de promotion. | V2-L16 ; décision humaine et preuves indépendantes nécessaires. |

Les sources PA 0.6.4 et l'export n8n V14 sont fournis dans le pack de
spécifications. Leur présence ne valide aucun contrat ; le workflow de
déclenchement mentionné dans l'historique reste à obtenir. V15 n'est pas une
référence de production. Voir [V2-L11 à V2-L13](README_V2_L11_L13.md),
[V2-L14 à V2-L16](README_V2_L14_L16.md) et [étude V2-L15](ADR_V2_L15.md).

## V2-L10 — répétition du protocole

```sh
python benchmarks/parity_dry_run.py --corpus benchmarks/synthetic_corpus.json --out /tmp/parity-dry-run.json
python -m pytest -q tests/test_parity_dry_run.py
```

Le manifeste fixe les tâches, leurs références déclaratives, les répétitions et
l'ordre randomisé apparié. Les empreintes détectent les modifications par rapport
au corpus fourni ; elles ne sont ni signatures ni preuves de provenance. Les
références synthétiques ne désignent aucun commit réel. La reprise est testée au
niveau de la fonction `rehearsal` sur des résultats synthétiques partiels ; aucun
journal durable de runs réels n'est encore implémenté. Les résultats incomplets,
modifiés ou dupliqués sont refusés lors du calcul du rapport.

Le [socle V2-L10A](parity/README.md) est livré partiellement : collecte et
rapport sur doubles synthétiques, reprise durable ; adaptateur V1 réel et
validation indépendante en conteneur restent à construire.
V2-L10B (parité V1/V2) reste bloqué par la recette V2-L09 ; les mesures réelles
exigent un corpus vérifié et l'approbation du protocole et des limites de coût.
Les mesures de qualité, sécurité, reprise, tokens, coûts et T2/T3 restent à brancher
sur des preuves réelles. Aucun rapport synthétique ne permet une décision V1/V2.
