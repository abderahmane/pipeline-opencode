# C14 — pilote GitLab LIVE contrôlé

## Ce qui change

Une voie explicite de qualification d'une issue réelle, basée sur le contrôleur
privé V2 déjà existant. Elle ne passe pas par le refus inconditionnel de la
production V2 monomodèle. Elle exige une exception **locale au pilote** pour les
deux modèles Groq historiques (20b pour développement/orchestration, 120b pour
audit). Aucun changement du modèle V2, aucune publication et aucun push GitLab.
La gratuité est confirmée par l'opérateur sur un compte gratuit dédié ; elle
n'est pas prouvée par notre code. Ne jamais utiliser un compte payant, ne jamais
ouvrir automatiquement un accès payant. Le pilote n'est pas Big Pickle.

## Avant le premier appel

Sur un hôte Linux/amd64 de confiance (pas dans GitHub Actions hébergé ni
directement sur macOS), installer les dépendances Python verrouillées et Docker.
FreeLLMAPI doit déjà être configuré sur 127.0.0.1:3001 avec une clé Groq gratuite
dédiée, les deux modèles historiques activés, les autres routes désactivées,
les garde-fous et limites de scripts.v2_r13_private_transport en place.
Ne pas modifier une passerelle partagée. Vérifier les limites réelles et le plan
Free dans la console Groq. Le quota local maximal est 50 appels par mois
pour la passerelle dédiée ; 12 appels par phase x 4 phases = 48 au maximum.
Le pilote ne promet pas que Groq dispose de ces quotas.

Une qualification synthétique **du commit exact** est nécessaire. Dans un
shell dépourvu des secrets GitLab/IA, depuis le dépôt propre :

```bash
umask 077
QUAL="$HOME/v2-c14-qual-$(date -u +%Y%m%dT%H%M%SZ)"
python3 -m scripts.v2_final_qualification --authorize-synthetic \
  --profile python-unittest --out "$QUAL"
```

Conserver toute la qualification et vérifier PASS_SYNTHETIC. Calculer
`QUAL_SHA=$(sha256sum "$QUAL/summary.json" | cut -d' ' -f1)`.
Ne pas réutiliser un ancien résumé pour un nouvel arbre.

Dans un shell opérateur distinct, préparer les variables de configuration
GitLab déjà existantes (voir .env.example et scripts/v2_actions.py) :
GITLAB_URL, GITLAB_NAMESPACE, GITLAB_TASKS_PROJECT, ALLOWED_AUTHORS, REPOS
ou GITLAB_REPOS, GIT_DEFAULT_BRANCH, V2_ALLOWED_PATHS et V2_NEW_PATHS.
Les secrets GITLAB_TOKEN et V2_FREELLMAPI_ADMIN_PASSWORD doivent être
injectés localement et non placés dans les commandes, les logs ou le dépôt.

Choisir une petite issue ouverte, avec label todo conforme à la configuration,
auteur autorisé, un seul dépôt et une seule branche cible configurée.
Le pilote historique exige un fichier Python modifiable et un nouveau
test unittest absent du commit, sous tests/test_*.py, au chemin explicitement
autorisé. Les tests existants doivent passer avant le TDD initial.
Exemple de scope à adapter au vrai dépôt, pas à copier aveuglément :
V2_ALLOWED_PATHS={"app":["src.py"]}, V2_NEW_PATHS={"app":["tests/test_fix.py"]}.
Les grands dépôts et changements volumineux ne sont pas encore qualifiés.

Utiliser un unique répertoire privé et persistant pour toutes les campagnes
de cette clé ; ne pas recréer le ledger pour effacer le quota. Exemple :

```bash
umask 077
STATE="$HOME/opencode-v2-gitlab-state"
mkdir -p "$STATE"
chmod 700 "$STATE"
cat > "$STATE/policy.json" <<'JSON'
{
  "enabled": true,
  "live_enabled": true,
  "legacy_dual_model": true,
  "account_policy": "operator-confirmed-free",
  "baseline_tests": true
}
JSON
chmod 600 "$STATE/policy.json"
```

Renseigner ISSUE (numéro réel) et RUN (nom unique). Pour une simple vérification
sans permission de lancer, utiliser live_enabled=false. Toutes les nouvelles
exécutions restent désactivées par défaut.

```bash
python3 -m scripts.v2_ext_gitlab_live --policy "$STATE/policy.json" \
  --state-dir "$STATE" --run-name "$RUN" --issue "$ISSUE" \
  --qualification-dir "$QUAL" --qualification-sha256 "$QUAL_SHA" \
  --calls 12 --test-timeout 120 preflight
```

Attendre PREFLIGHT_PASS. Le rapport contient la proposition privée exacte :
relire intégralement issue, projet, commit et scope. L'empreinte
approve_sha256 autorise le texte exact, et couvre l'envoi de l'arbre source
entier au fournisseur. Ne partage pas ce rapport s'il contient des données
privées. Le préflight effectue zéro appel IA, contrôle la qualification,
le quota durable, la configuration de la passerelle, le clone, le scanner,
le test de référence isolé et une relecture de l'issue. Les preuves locales
du préflight restent dans un sous-dossier privé v2-gitlab-preflight-* ;
conserver les dossiers si un volume Docker a été retenu.

Seulement après approbation et confirmation du compte gratuit :

```bash
python3 -m scripts.v2_ext_gitlab_live --policy "$STATE/policy.json" \
  --state-dir "$STATE" --run-name "$RUN" --issue "$ISSUE" \
  --qualification-dir "$QUAL" --qualification-sha256 "$QUAL_SHA" \
  --calls 12 --test-timeout 120 run --approve "$APPROVAL" \
  --confirm-free-only --exclusive-gateway --authorize-external-processing
```

Le préflight est revérifié avant la délégation. Le moteur V2 conserve son
consentement à usage unique, ses limites effectives, ses preuves TDD,
ses tests et sa revue ; aucune publication n'est accessible par cette commande.
Pas de nouvelle campagne automatique si le premier appel échoue.
Les erreurs ont un stage/reason sans sortie brute de secrets. Un résultat
BLOCKED avant le moteur signifie provider_called=false ; si le moteur a
commencé, null signifie incertain, réconcilier avant toute autre tentative.
Les tests avant le moteur réduisent les échecs mais ne garantissent pas
la disponibilité du fournisseur, la qualité du code généré ou le succès des
tests/du TDD. Le compte réel et le gateway n'ont pas été vérifiés ici.

La preuve de facturation à zéro, les appels upstream non observés et l'audit
indépendant Claude ne sont pas déclarés vérifiés. Le mode strict V2 reste intact.
