# Lot 10 — répétition hors ligne du protocole

Ce répertoire est un outil autonome de dry-run, pas un benchmark OpenCode. Il ne
lance ni commande externe, ni fournisseur, ni runtime, ni publication. Aucun
runner de production n'est raccordé. Les durées et résultats sont synthétiques.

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

Le lot 10 réel reste bloqué par le lot 9, l'absence de corpus NotesCLI vérifié,
l'absence d'adaptateurs de runtime validés et l'approbation du protocole et du coût.
Les mesures de qualité, sécurité, reprise, tokens, coûts et T2/T3 restent à brancher
sur des preuves réelles. Aucun rapport synthétique ne permet une décision V1/V2.
