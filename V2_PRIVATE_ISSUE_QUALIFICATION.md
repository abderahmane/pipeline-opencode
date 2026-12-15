# FreeLLMAPI — qualification privée d'une issue réelle

**Candidat supervisé, pas admission en production automatique.** R13 public
reste la référence du pilote. Ce parcours utilise Groq 20B (orchestrateur et
développeur) et 120B (auditeur) sur un projet explicitement autorisé. Il ne
modifie pas les verrous du service de production générique.

## Prérequis

- Hôte privé Linux amd64, Docker local cgroup v2, dépôt propre au commit candidat,
  dépendances verrouillées et qualification des ressources sur ce même hôte.
- Instance dédiée FreeLLMAPI de la révision épinglée dans
  `scripts/v2_freellmapi_bootstrap.py`, accessible uniquement en boucle locale
  sur le port 3001. Administrateur `pilot@example.invalid` initialisé avec un
  mot de passe privé. Une seule clé Groq, compte gratuit sans accès facturable,
  contrôlé exclusivement par l'opérateur. Aucun autre consommateur de la clé.
- Vérifier la gratuité **sur le compte Groq**, pas seulement dans FreeLLMAPI.
  Aucun relevé de facturation indépendant n'est fourni par le code actuel.
- Projet de qualification GitLab non sensible, Python unittest, issue ouverte
  `status::todo`, auteur autorisé, repo configuré, chemins de code explicites
  et un seul nouveau test `tests/test_*.py`. Pas de modification de configuration
  ni de publication directe sur la branche cible.
- Conserver un unique répertoire privé d'état par instance dédiée ; ne jamais
  réinitialiser son registre de quotas ou ses consentements. La limite du
  candidat est de 50 requêtes mensuelles par clé, 12 par phase par défaut.
  Ce plafond n'est pas une garantie de disponibilité du compte fournisseur.

## Préparer une fois les ressources

Sur l'hôte privé, à partir du candidat déjà commité et propre, sans identifiants
GitLab, fournisseur ou proxy dans l'environnement :

```bash
umask 077
STATE="$HOME/.opencode-v2-private"
mkdir -p "$STATE"
chmod 700 "$STATE"
Q="$STATE/resources-qualification"
python -m scripts.v2_final_qualification --out "$Q" --profile python-unittest --authorize-synthetic
Q_SHA=$(sha256sum "$Q/summary.json" | awk '{print $1}')
```

Le dossier `Q` doit être nouveau. La qualification de ressources est locale et
ne contacte pas le modèle. Ne pas réutiliser des preuves d'un autre arbre ou
supposer que les images du runner GitHub existent sur cet hôte.

Configurer l'instance dédiée séparément si nécessaire, sans inférence : le
point d'entrée `scripts.v2_r13_private_transport.configure` exige l'autorisation
explicite et vérifie la lecture administrative des deux routes. Il ne crée pas
l'instance Docker, son compte ou sa clé. Après configuration, la commande
ci-dessous n'effectue aucune modification administrative implicite. Vérifier
les paramètres (modèles, clé, absence de fallback, plafonds) avant de continuer.

## Qualification supervisée, une issue

Renseigner les variables selon le projet réel, sans enregistrer de secrets dans
le dépôt ni dans les logs. Exemple de variables **à adapter** :

```bash
export GITLAB_NAMESPACE='mon-namespace'
export GITLAB_TASKS_PROJECT='tasks'
export GITLAB_REPOS='app:python:main'
export ALLOWED_AUTHORS='mon-utilisateur'
export ALLOW_INPUT='app.py'
export NEW_INPUT='tests/test_regression.py'
ISSUE=10
RUN_NAME='qualification-issue-10'
read -r -s -p 'Jeton GitLab : ' GITLAB_TOKEN; echo
export GITLAB_TOKEN
BASE=(python -m scripts.v2_r13_private_issue --state-dir "$STATE" --run-name "$RUN_NAME" --issue "$ISSUE" --qualification-dir "$Q" --qualification-sha256 "$Q_SHA")
"${BASE[@]}" preview
```

Vérifier la proposition et son `approve_sha256` (empreinte exacte de l'issue,
du commit, du périmètre d'édition et de la transmission de l'arbre filtré).
Cette sortie est privée. Après approbation humaine, saisir l'empreinte et le
mot de passe de l'instance FreeLLMAPI dédiée :

```bash
read -r -p 'Empreinte de consentement : ' APPROVE
read -r -s -p 'Mot de passe FreeLLMAPI : ' V2_FREELLMAPI_ADMIN_PASSWORD; echo
export V2_FREELLMAPI_ADMIN_PASSWORD
"${BASE[@]}" run --approve "$APPROVE" --authorize-external-processing --exclusive-gateway --confirm-free-only
unset V2_FREELLMAPI_ADMIN_PASSWORD APPROVE
```

Si la commande échoue : **aucune relance automatique**. Examiner les preuves
privées et les quotas ; le consentement est consommé même si le résultat est
incertain. Un nouveau nom de run ne permet pas de réutiliser ce consentement
sur le même état. Aucun effacement de quota ou des fichiers de preuve.

Après succès, examiner les preuves TDD, l'audit et la comptabilité locale :

```bash
"${BASE[@]}" review-evidence
"${BASE[@]}" preview-draft
```

Le rapport de comptabilité relit huit registres de rôle scellés (quatre phases)
et leurs réservations SQLite. Comparer ces données à un relevé indépendant
Groq sur le compte exclusif. Le nombre d'appels locaux et les tokens déclarés
ne prouvent pas l'absence de tentatives supplémentaires ou de coût facturé.
Vérifier également les résultats de tests et le diff du candidat avant toute
publication. Si une vérification manque ou échoue, ne pas publier.

La MR n'est créée que par une deuxième autorisation liée à la proposition
`preview-draft` :

```bash
read -r -p 'Empreinte de publication : ' APPROVE_DRAFT
"${BASE[@]}" publish-draft --approve "$APPROVE_DRAFT" --authorize-draft-publication
unset GITLAB_TOKEN APPROVE_DRAFT
```

La MR est créée en brouillon, vérifiée par relecture GitLab, jamais fusionnée
ni rejouée automatiquement. Un résultat incertain nécessite une inspection
humaine du service distant ; ne pas supprimer les intentions locales.

Le succès de cette qualification supervisée ne constitue pas une admission
pour toutes les issues, toutes les tailles de dépôts, ou d'autres profils de
test. Les indicateurs `production_ready`, `live_admission`, `free_proven` et
`upstream_attempts_proven` restent faux tant qu'une preuve indépendante
et une politique d'admission de production ne sont pas établies.
