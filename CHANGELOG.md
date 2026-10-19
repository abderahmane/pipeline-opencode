# Changelog

Toutes les évolutions notables du pipeline sont listées ici, de la plus récente
à la plus ancienne. Le format suit [Keep a Changelog](https://keepachangelog.com/fr/1.1.0/)
et le versionnement suit [SemVer 2.0.0](https://semver.org/lang/fr/).

La source unique du numéro de version est `pyproject.toml` (lue par
`make version`) ; chaque version est portée par un tag git annoté `v<version>`
posé sur le commit de publication. Le détail lot par lot (86 lignes, verdicts
et preuves) vit dans `LOTS.md` ; cet historique n'est pas répété ici.

## [1.0.0-rc.1] - 2026-10-19

Première version candidate à la publication. Les 86 lots d'améliorations
successifs sont livrés et la suite de validation est verte : pytest, ruff,
mypy sur les sources, node --test, sync-args, compare-lock et cohérence
Docker (six familles). L'audit externe réalisé sur l'état lot 84 ne relevait
aucun défaut bloquant dans le code ; les trois points de mise en publication
qu'il listait sont traités par le lot 85, et les trois contournements du scan
de secrets et de la barrière de publication qu'il a ensuite reproduits sur
l'état lot 85 sont fermés par le lot 86 (le tag `v1.0.0-rc.1` porte l'état
après ces correctifs).

### Ajouté
- Publication : source unique de version (`pyproject.toml`), `CHANGELOG.md`
  (ce fichier), recette `make version` et `GUIDE_EXPLOITATION.md` — guide
  d'exploitation court (installation, variables obligatoires, profil de
  production) séparé du README, qui reste l'historique thématique complet.
- Fichiers de release (lot 87) : `LICENSE` (MIT, texte canonique) et fichier
  `VERSION` dérivé — régénéré par `make version`, jamais édité à la main ;
  `make version-check` vérifie pyproject ↔ CHANGELOG ↔ VERSION en lecture
  seule (il ne régénère plus le fichier qu'il contrôle : une VERSION périmée,
  divergente ou absente est refusée, pas corrigée en silence).
- Reproduction opérateur commitée dans le dépôt : `scripts/repro_lot81_fumee_outils.py`,
  `scripts/repro_lot82_reliqats_audit.py`, `scripts/repro_lot82_viewer.cjs` et
  `scripts/repro_lot84_bloquants_securite.py` (cités par la documentation mais
  restés hors dépôt jusqu'ici). Une garde testée garantit désormais que tout
  `scripts/<fichier>` cité par README.md, LOTS.md, AGENTS.md,
  GUIDE_EXPLOITATION.md et SECURITE_ADVERSARIALE.md existe réellement.

### Corrigé
- `git_ops.run` renvoie un `CmdResult` avec exit_code 126 (convention Unix :
  trouvé mais non exécutable) quand le lancement échoue avec PermissionError ;
  avant ce lot, seule FileNotFoundError (127) était traitée et une
  PermissionError remontait en traceback, interrompant le pipeline.
- Sécurité (lot 86) : `GIT_NO_REPLACE_OBJECTS=1` imposé à toutes les commandes
  git du pipeline et aux passages gitleaks, et publication refusée si un
  mécanisme de substitution existe dans `.git/` (refs `refs/replace/*`,
  `info/grafts`, `info/attributes`) — les contrôles ne peuvent plus lire le
  faux pendant que le push transmet le vrai ; l'extraction du scan écrit des
  noms neutres sans extension (la allowlist d'extensions de gitleaks ne peut
  plus faire taire un scan) ; un fichier publié non scanné (> 8 Mo, gitlink)
  refuse la publication, sauf exception explicite de l'opérateur
  (`STATE_DIR/.pipeline-scan-exceptions`).

## [0.x] — lots 1 à 84

Le pipeline s'est construit par 84 lots successifs, chacun livré avec sa
preuve (reproduction du défaut avant correction, suite de validation verte,
packaging vérifié par les deux chemins opérateur). Les grandes familles :
orchestration GitLab et MR testées (lots 1-30), durcissement conteneur et
réseau (14-16, 50, 73, 84), agent opencode et outils (41-49), viewer de logs
sécurisé (27, 76, 80, 82, 83), barrières de publication et anti-évasion
(56-62, 74, 84), observabilité et tests (63-72, 77-83). Le détail complet,
avec les verdicts de l'audit externe, est dans `LOTS.md` et le README
(rubriques thématiques).
