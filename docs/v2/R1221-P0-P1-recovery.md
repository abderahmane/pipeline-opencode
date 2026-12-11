# R12.2.1 V2 — reprise de publication et routage ECC par agent

Base obligatoire : `opencode-R12.2.1-v2-P0-P1-followup.patch` appliqué.
Mode PILOT_ONLY : maintenu. Aucune qualification Docker ou IA réelle n'est revendiquée.

## Reprise d'une publication locale interrompue avant le push

Le contrôleur écrit `publication-checkpoint.json` (0600, fsync) dans le répertoire privé de la production avant son intention de push, après vérification de la qualification et du bundle. Ce fichier contient les identités Git, le profil de test et le SHA-256 du snapshot de l'issue, pas le texte de l'issue ni les secrets. Conserver le répertoire privé complet, y compris `candidate`, `qualification.json` et `review.bundle`. Il ne s'agit pas d'une sauvegarde des appels IA ni de leurs credentials.

Exemple de récupération avec les chemins réels de l'opérateur :

```sh
python -m scripts.v2_operator recover-publication \
  --previous-out "$PREVIOUS_OUT" --out "$NEW_OUT" \
  --gitlab-url "$GITLAB_URL" --gitlab-key-file "$GITLAB_KEY_FILE" \
  --allowed-author "$ALLOWED_AUTHOR" \
  --lock "$LOCK" --seccomp "$SECCOMP" \
  --scanner "$SCANNER" --scanner-sha256 "$SCANNER_SHA256" \
  --authorize-draft-publication
```

Ajouter `--runtime-unqualified` seulement pour l'exploitation opérationnelle non qualifiée explicitement autorisée, avec les ressources correspondantes. Un nouveau dossier de sortie est obligatoire. Le contrôleur vérifie le candidat, le snapshot de l'issue, l'URL de forge, la cible et l'absence d'autre publication active, puis reteste le commit exact dans le sandbox. Il revérifie la forge avant un push create-only et la création de la MR brouillon. Pas de nouvelle inférence ni de clé IA. Si la branche est déjà distante, utiliser la reprise distante existante, et non ce mode. Si le snapshot de l'issue ou la cible a changé, arrêter et examiner le cas. Une interruption avant le checkpoint ou la suppression du répertoire privé n'est pas récupérable par ce mécanisme. GitHub Actions hébergé reste éphémère : aucune nouvelle sauvegarde des sources privées dans les artifacts ou le cache n'a été autorisée ni ajoutée.

## Divergence et conflits Git

La fusion ordinaire continue d'être automatique. En cas de conflit de contenu, aucune sélection silencieuse entre les deux versions. Pour une reprise explicite, un opérateur peut produire un commit de résolution de deux parents, dans cet ordre : tête courante de la branche de travail, tête courante de la cible. Le publier dans le même projet GitLab sur `opencode-v2-resolution/issue-<numéro>` et renseigner la variable GitHub `V2_RESOLUTION_COMMIT` avec son SHA complet. Déclencher le pipeline pour le numéro d'issue explicite, en mode reprise, pas en mode batch ni retravail. Retirer la variable après l'opération. Le contrôleur épingle le SHA distant et le récupère sans re-développement, contrôle les deux parents, les modes et marqueurs de conflit, et refuse toute différence hors des vrais chemins en conflit par rapport à l'arbre de fusion Git. Les fichiers protégés et conflits structurels ne sont pas auto-résolus. Le résultat passe par le retest et les contrôles habituels de publication. Un push de reprise doit conserver la tête distante dans son ascendance, en plus du lease exact.

## Fournisseurs et modèles par agent ECC

Variable GitHub optionnelle `ECC_AGENT_MODELS`, objet JSON associant un nom exact du catalogue ECC 2.2.3 à un modèle natif complet, par exemple :

```json
{"planner":"opencode/big-pickle","security-reviewer":"openrouter/example/free:free"}
```

Le second identifiant est un exemple de syntaxe, pas une recommandation de modèle disponible ou gratuit. Les 25 noms du catalogue sont acceptés ; les noms inconnus, modèles mal formés, fournisseurs non pris en charge et doublons JSON sont refusés. Priorité : association agent > configuration de la phase > modèle par défaut. Le développeur et le correcteur ordinaires conservent `MODEL_DEV` et `MODEL_FIX`. Les commandes de modification gardent le profil contrôlé `pipeline-edit`; le modèle est sélectionné selon le rôle de la recette ECC. L'opération est limitée aux transports natifs OpenCode et OpenRouter ; l'autre fournisseur doit avoir son propre secret configuré. Les appels gardent les limites et politiques existantes. Une clé secondaire absente rend son service indisponible : aucune substitution silencieuse de fournisseur.

## Limites de qualification

Les tests locaux emploient des dépôts Git réels, mais les transports forge/Docker/IA sont simulés. Les anciennes preuves Docker/ECC R11.4 sont liées à un autre contenu de construction. Ne pas modifier leurs SHA ou les contrôles d'admission pour les faire accepter : une nouvelle campagne réelle est nécessaire. Le test de la CLI sur une preuve invalide vérifie désormais son contrat de sortie expurgée FAIL et l'absence d'exécution, plutôt qu'une exception non interceptée. Les 26 commandes du catalogue sont toujours enregistrables ; l'exécution des effets de bord complets de V1 ne constitue pas une fonctionnalité qualifiée par ce patch. Les profils ECC et les audits parallèles précédents restent inchangés.
