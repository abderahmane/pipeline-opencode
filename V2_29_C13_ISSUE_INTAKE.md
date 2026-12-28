# V2.29 C13 — collecte GitHub publique et raccord natif conditionnel

Candidat, désactivé par défaut. Aucun appel IA ni publication ne sont autorisés
par cette version. Le verrou fournisseur existant reste inchangé.
Le parcours privé historique V2 (GitLab, deux modèles) reste intact et
n'est pas compatible avec cette admission V2 monomodèle.

## Configuration et capture sur le poste opérateur

Depuis le dépôt, utiliser le Python de qualification déjà installé.
Créer un répertoire privé hors du dépôt et de l'état runner. Exemple Bash :

```bash
umask 077
Q="$(mktemp -d)"
export Q
printf 'Dépôt GitHub public (owner/repo, minuscules) : '; read -r REPO
printf 'Numéro issue : '; read -r ISSUE
printf 'Commit complet du projet concerné : '; read -r COMMIT
printf 'Chemin de fichier à traiter (relatif) : '; read -r EDIT_PATH
export REPO ISSUE COMMIT EDIT_PATH
python3 - <<'PY'
import json, os
from pathlib import Path
q = Path(os.environ["Q"])
cfg = {"enabled": True, "github_read": True, "native_candidate": False,
       "repo": os.environ["REPO"], "issue": int(os.environ["ISSUE"]),
       "commit": os.environ["COMMIT"], "paths": [os.environ["EDIT_PATH"]],
       "timeout": 20}
(q / "config.json").write_text(json.dumps(cfg))
(q / "central.json").write_text(json.dumps({
    "enabled": True, "models": ["opencode/big-pickle"],
    "active_model": "opencode/big-pickle", "modules": {}}))
PY
python3 -m scripts.v2_ext_issue_intake --config "$Q/config.json" --central "$Q/central.json" \
  capture --packet "$Q/issue.json" --authorize
```

Sans token, seulement les données publiques de GitHub.com ; quota API anonyme.
Le token facultatif V2_GITHUB_READ_TOKEN doit être à privilèges de lecture
minimaux et ne pas être transmis sur la ligne de commande. Aucun proxy
d'environnement ou redirection ne sont acceptés. Le client ne fait que trois
GET bornés : dépôt, issue, commit. Une PR, une issue fermée, un dépôt non public,
une identité incohérente ou une réponse trop grande sont refusés.

Relire localement issue.json (ce contenu reste non fiable, même s'il vient
d'une forge). Après revue explicite du texte, commit et chemins, copier
l'empreinte approval_sha256 affichée par capture :

```bash
printf 'Empreinte approuvée : '; read -r APPROVAL
python3 -m scripts.v2_ext_issue_intake --config "$Q/config.json" --central "$Q/central.json" \
  prepare --packet "$Q/issue.json" --approve "$APPROVAL" \
  --task-out "$Q/task.txt" --authorize
```

Aucun écrasement des sorties. Les fichiers restent privés. Une nouvelle capture
nécessite un nouveau nom et une nouvelle approbation. L'empreinte est une
liaison locale, pas une signature GitHub ni une attestation indépendante.
Le commit est contrôlé sur la forge ; l'identité du dépôt local et les
paramètres d'exécution doivent également être contrôlés par l'opérateur.

## Raccord moteur

- Config entièrement explicite ; enabled, github_read et native_candidate OFF
  par défaut. L'activation du moteur est distincte de la lecture GitHub.
- Le modèle provient de la politique centrale unique ; cet adaptateur ne
  supporte que le modèle déjà reconnu par le moteur natif Big Pickle.
- Le sous-ordre scope calcule le scope compatible v2_ext_direct/v2_ext_routing
  (source, commit, task, chemins, limites, runtime). Les options sont visibles
  avec --help. Le scope n'est pas une autorisation.
- Le sous-ordre run est raccordé au parcours v2_ext_direct.run_routed_candidate,
  qui utilise le moteur V2 confiné, la réservation de campagne persistante
  et le contrôle des résultats non publiés. Il exige également un packet
  d'approbation de routage et un ledger privé ; aucune relance automatique.
- Le verrou réel refuse avant lecture des identifiants IA, réservation ou
  appel fournisseur. Une future implémentation vérifiée du verrou devra
  réévaluer tous les contrôles : relecture de l'issue, validité de la preuve
  zéro dépense et liaison exacte à l'exécution. Les chemins sont des
  suggestions du moteur natif historique, non une preuve de confinement
  au seul fichier ; la revue et qualification restent requises.
- Ce raccord n'est pas un nouveau parcours privé, une intégration durable
  au cycle Telegram, ni une autorisation de commit/push/PR. L'audit Claude
  indépendant et une issue réelle de bout en bout restent à qualifier.
