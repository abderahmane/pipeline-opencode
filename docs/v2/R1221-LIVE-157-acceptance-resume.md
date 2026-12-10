# R12.2.1 V2 — Reprise d'un candidat bloqué avant publication

Base obligatoire : `opencode-R12.2.1-v2-LIVE-157-acceptance-delta.patch` appliqué.

## Contrat et sécurité

Un candidat natif non publié et bloqué sur l'acceptation peut être conservé
uniquement après suite verte et cycle TDD strict déjà observé. Le contrôleur
conserve l'export effectivement testé, jamais un correctif refusé. La reprise
ne constitue ni une dispense d'acceptation ni une reprise de publication d'une
branche distante. Elle ne rappelle pas le développeur, le planificateur, les
générateurs RED/REFACTOR ni les agents de correction. Elle relance sur un
nouveau checkout le baseline, le RED avec les mêmes tests figés, les tests
antérieurs et la suite complète. Le REFACTOR antérieur est lié au checkpoint ;
il n'est pas réexécuté ni présenté comme une nouvelle génération.

Les audits ECC code/sécurité, AgentShield et les critères d'acceptation sont
rejoués avec les protections existantes et l'acceptation stricte. Si une
correction de code est nécessaire, le candidat reste bloqué. La reprise refuse
un changement du projet/issue/auteur/titre/description/commit cible/profil/périmètre,
une branche/MR préexistante, une trace incomplète, un test modifié, un changement
de contenu ou de permissions, et les gates désactivés. Les changements de label
ou de commentaire ne changent pas l'identité du contenu ; les vérifications
GitLab habituelles sur le snapshot courant sont toujours appliquées avant push.
Le mode de reprise refuse un nouveau contrôle de conception obligatoire
(`DESIGN_REVIEW_ENABLED` effectif) : il ne peut pas le remplacer par une ancienne preuve.
Le mode qualifié avec preuve jointe n'est pas couvert par cette reprise native pilote.

Le répertoire privé de l'ancien run peut être utilisé avec le même appel
`python -m scripts.v2_operator issue-run ... --resume-candidate /chemin/prive/ancien/out`,
avec un nouveau `--out` et le même commit cible. Les fichiers doivent appartenir
à l'opérateur, être privés et réguliers. Le checkpoint local n'est pas signé ;
seul un dossier hôte effectivement conservé par l'opérateur est une entrée de
confiance. Ne pas importer manuellement un checkpoint non authentifié.

## GitHub Actions (runner éphémère)

La conservation est désactivée par défaut. Elle transfère le candidat entier,
chiffré, dans un artefact GitHub ; ne l'activer que si l'opérateur autorise ce
stockage. Créer un secret GitHub Actions **V2_CHECKPOINT_KEY** avec une valeur
aléatoire de 256 bits, générée localement (`openssl rand -hex 32`). Ne jamais
placer cette clé dans le dépôt, les variables publiques, les logs ou une issue.
Garder la même clé pendant la durée de conservation. Le secret est retiré de
l'environnement avant les sous-processus ; les agents ne le reçoivent pas.
Le transport emploie GPG AES-256 (clé dérivée), MAC HMAC-SHA256 indépendant,
authentification avant déchiffrement, tailles bornées, et aucun upload en clair.
Seul l'artefact chiffré est conservé pendant 7 jours. La clé est sous contrôle de
l'opérateur ; une clé perdue ou renouvelée rend les anciens artefacts inutilisables.

1. Lancer `pipeline-v2` sur la branche revue avec `issue=157`, `dry_run=false`,
   `publish=true`, `checkpoint=true`, `resume_run_id` vide. Si le run passe,
   aucune sauvegarde de candidat bloqué n'est nécessaire.
2. Si l'acceptation bloque avec `acceptance_checkpoint_saved=true`, noter l'ID
   du run et son numéro de tentative, puis vérifier l'artefact
   `v2-checkpoint-<run_id>-<attempt>` (fichier `v2-acceptance-checkpoint.gpg`).
3. Relancer la même issue, avec `dry_run=false`, `publish=true`, `checkpoint=true`
   (pour conserver le nouveau blocage éventuel), `resume_run_id=<run_id>`,
   `resume_run_attempt=<attempt>`. Aucun fallback automatique vers le développement
   si l'artefact ou les preuves sont indisponibles. Les nouveaux audits peuvent
   consommer des appels IA ; la génération de code est interdite.
4. Une publication réussie passe par la voie MR brouillon existante, sans merge.
   `PILOT_ONLY` et `production_ready=false` sont maintenus.

Le run du 10 décembre antérieur à ce patch ne possède pas ce checkpoint ;
il ne peut pas être reconstruit de son seul journal. Il faut un premier essai
avec le mécanisme activé. Ne pas fabriquer un blocage pour obtenir un résultat LIVE.

## Qualification et identité Git

La régression CI `qualification-v2-final` couvre `tests/test_v2*.py`,
`tests/test_ecc*.py` et `scripts/ecc_v2_port/test_*.py`. La qualification
Docker/ECC synthétique reste distincte (profils Python et Node, preuves liées au
commit, zéro appel IA et zéro publication). Les trois tests dépendants des sources
ECC nécessitent l'archive originale validée, fournie par la qualification Docker.
Ne jamais modifier les digests ou remplacer ces preuves par des mocks.

Le résumé Actions inclut l'identité Git contrôlée `engine_commit`, `engine_tree`,
les empreintes du candidat et des tests figés et les résultats des gates. Pour
vérifier deux véritables rapports Actions téléchargés depuis les runs autorisés :

```bash
python -m scripts.v2_verify_acceptance_resume \
  --blocked ../Downloads/blocked-summary.json \
  --resumed ../Downloads/resumed-summary.json \
  --engine-tree "$(git rev-parse 'HEAD^{tree}')" \
  --require-multifournisseur
```

Omettre `--require-multifournisseur` pour qualifier uniquement la reprise et le
parallélisme. Pour l'exiger, configurer deux fournisseurs autorisés dans les
modèles review/security, avec les clés privées correspondantes. Le script
vérifie la cohérence des rapports de confiance ; il n'authentifie pas un JSON
arbitraire et ne valide pas seul l'environnement Docker ni la production.

Exporter les sources réellement appliquées depuis le Git de l'opérateur :

```bash
git status --short
git rev-parse HEAD
git rev-parse 'HEAD^{tree}'
git archive --format=zip --output=../Downloads/opencode-R1221-current-live-resume.zip HEAD
```

Ne pas assimiler une reconstruction locale du moteur au dépôt réel de l'opérateur.
La preuve de qualification LIVE et l'export Git réel doivent être contrôlés après
exécution sur le dépôt/runner autorisé.
