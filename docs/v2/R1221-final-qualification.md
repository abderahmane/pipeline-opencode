# R12.2.1 V2 — qualification finale : procédure et limites

Base obligatoire : dernier patch `opencode-R12.2.1-v2-P0-P1-recovery.patch` appliqué.
PILOT_ONLY est maintenu. La qualification des ressources et la qualification réelle
native de tous les parcours ne sont pas équivalentes.

## Exécution sur un checkout Git réel

Utiliser Linux amd64, Python >= 3.11, Node 22 et Docker local cgroup v2. Installer
les dépendances verrouillées. Ne pas exporter de secrets IA, GitLab, notification,
proxy ou Docker distant dans le shell de qualification. Le téléchargement des
images et des paquets publics est autorisé ; aucun appel à un modèle externe.
Le répertoire de sortie doit être neuf, absolu, privé et hors du dépôt.

```sh
python -m pip install --require-hashes --only-binary=:all: -r requirements-dev.lock
python -m pytest tests/test_v2*.py scripts/ecc_v2_port/test_*.py --tb=short -rs
OUT=$(mktemp -d)
python -m scripts.v2_final_qualification --authorize-synthetic \
  --profile python-unittest --out "$OUT/python"
python -m scripts.v2_final_qualification --authorize-synthetic \
  --profile node --out "$OUT/node"
```

Les ressources sont restaurées par références immuables, les images dérivées
sont construites, scannées et testées, le verrou est lié à la politique courante,
la preuve ECC synthétique est générée puis réimportée. Les 53 définitions ECC
2.2.3 exportées du paquet épinglé sont vérifiées et les cinq tests de catalogue
et de recettes sont exécutés sans skip (dont trois normalement ignorés si les
sources ECC ne sont pas disponibles). Le smoke natif empaqueté est exécuté
indépendamment. Le statut `PASS_SYNTHETIC` n'autorise pas le LIVE et ne prouve
pas l'exécution native d'une issue de bout en bout. Codes de sortie : 0 pour
PASS_SYNTHETIC, 1 pour échec après préflight, 2 pour préflight bloqué.
Conserver les dossiers et `summary.json`, les preuves et les empreintes.

GitHub Actions : workflow manuel `qualification-v2-final` sur la branche
revue après enregistrement du workflow dans GitHub. Aucune autorisation de
publication ni aucun secret n'y est injecté. Deux jobs Docker par profil
suivent la régression V2/ECC. Si le workflow n'est pas visible dans Actions
(par exemple pas encore présent sur la branche par défaut), utiliser WorkBuddy
avec les commandes précédentes, sans modifier la branche par défaut à cet effet.

## Verrou d'admission

Les fichiers historiques R11.4 restent inchangés. La restauration hors ligne
et la copie d'un scanner à empreinte exacte utilisent les identités historiques
vérifiées. Le verrou ancien demeure refusé pour l'admission courante ; si la
politique a changé, `pipeline_resources_present=false` et
`image_admitted_for_pipeline=false`, même avec tous les binaires présents.
La preuve fraîche doit être produite sur le vrai hôte Docker.

## Qualification LIVE distincte

Après PASS_SYNTHETIC pour les deux profils, une campagne dédiée doit encore
établir, sur une issue de test isolée, l'exécution native réelle, la reprise
avant/après push, la divergence et la résolution contrôlée, le TDD RED/GREEN/
REFACTOR, la conformité des commandes et hooks ECC à V1, la concurrence des
revues et l'identité réelle des fournisseurs par agent. Utiliser les chemins
opérationnels existants avec des modèles explicitement autorisés ; ne pas
supposer une gratuité ni utiliser de secrets dans la campagne synthétique.
Les cas non implémentés (résolution autonome de conflits de contenu, reprise
avant checkpoint sur runner éphémère, effets de bord ECC V1 non portés) restent
ouverts et ne peuvent pas être déclarés PASS par une campagne de tests simulés.
Aucune promotion automatique ni changement de V1.
