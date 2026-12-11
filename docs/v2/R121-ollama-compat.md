# R12.1 — Compatibilité du fournisseur Ollama local

Base exacte : export Git R12.0 `89ddc0d175eabedc356bae21212eaf2e7beedeab`.
Correctif incrémental, hors du catalogue ECC scellé. Aucun changement des
images admises, de la recette V1, des permissions, de seccomp ou du contrôle
indépendant des tests/commits. Pas de promotion en production.

## Cause observée et périmètre

Dans la campagne WorkBuddy (OpenCode 2.3.0, Ollama 0.40.21), la requête
`max_completion_tokens: 8` a produit 1960 tokens ; `max_tokens: 8` en a
produit 8. Le cycle direct de diagnostic avec Planner et Code Reviewer a
corrigé `app.py` et obtenu 3/3 tests et un commit. Cette preuve ne qualifie
pas le pipeline officiel : elle utilisait une configuration expérimentale,
et le contenu de la revue du modèle 4B était de faible valeur.

Le runner local démarre désormais un transport HTTP éphémère sur
`127.0.0.1` **dans le conteneur candidat**, avec le port privé attribué par
le noyau. Le fournisseur amont reste celui, et uniquement celui, validé
par le contrôleur sur le réseau bridge interne dédié. Aucun conteneur
shim externe, aucune publication de port, aucun montage supplémentaire,
aucune modification de l'image candidate admise : le module est monté
avec les autres sources du contrôleur, en lecture seule. Ne pas utiliser
le script de déploiement externe WorkBuddy ni son fichier de permissions.
Le contrôle d'identité du fournisseur seul sur son réseau est conservé.

Le transport accepte uniquement `/v1/models` et `/v1/chat/completions`,
avec le modèle attendu et l'authentification locale existante. Il remplace
`max_completion_tokens` par `max_tokens`, conserve le minimum entre les
plafonds demandés et configurés, force `frequency_penalty`, interdit les
options natives susceptibles de contourner le plafond et sérialise les
appels amont. Aucun retry interne au shim, aucune trace du contenu des
requêtes ou des réponses. Réponses JSON/SSE bornées ; une génération sans
terminaison normale, tronquée (`length`), invalide ou en erreur empêche
l'export, même si le CLI retourne zéro. Depuis R12.2, les compteurs d'usage sont exigés et vérifiés (voir R122-audit-fixes.md). Le shim ne peut pas mesurer des tokens que le fournisseur
ne rapporte pas et n'est pas une garantie contre un fournisseur malveillant.

## Utilisation

Les commandes R12.0 ne changent pas. Après application et commit :

```sh
make build
make agent-up
make run-agent
```

Sans profil, ces commandes ne démarrent aucun modèle. Elles installent ou
réutilisent OpenCode 2.3.0/ECC 2.2.3 et exécutent la vérification emballée.
V1 : `make build RUNTIME=v1`, `make agent-up RUNTIME=v1`,
`make run-agent RUNTIME=v1`. Les options historiques demeurent disponibles.

Pour le vrai runner local, reprendre un profil R11.3 (schéma inchangé).
Les trois nouveaux champs sont facultatifs et ont les valeurs suivantes :

```json
{
  "provider_mode": "ollama",
  "output_tokens": 512,
  "frequency_penalty": 0.8
}
```

- `provider_mode=ollama` : mode par défaut, y compris pour les anciens
  profils. `limit.context=8192`, `limit.output=output_tokens` ; la vraie
  fenêtre Ollama doit rester configurée à 8192 côté fournisseur.
- `output_tokens` : entier 64–4096. Plafond par requête commun au parent,
  aux spécialistes et aux agents auxiliaires qui partagent le modèle,
  pas un plafond par agent ni un budget total. Choisir 512 pour l'issue
  simple ; augmenter explicitement pour les tâches complexes, selon le
  contexte réellement disponible. Aucun réglage implicite de `num_thread`.
- `frequency_penalty` : nombre 0–2, défaut 0.8 (0 désactive la pénalité).
- Pour un fournisseur local compatible OpenAI **autre qu'Ollama**,
  `provider_mode=openai-compatible` restaure explicitement le chemin direct
  historique ; les limites du shim ne s'y appliquent pas. Aucun basculement
  automatique si le shim échoue. Les verrous réseau restent applicables.

Le délai HTTP reste 900 secondes et le budget natif par tentative 7200 s
maximum (R12.2 : `seconds` explicite obligatoire, voir R122-audit-fixes.md). Le réglage Ollama 4 threads, Flash Attention,
cache q8_0 et modèle chargé est une responsabilité du fournisseur existant.

```sh
make agent-up V2_CONFIG=/chemin/absolu/profil.json
make run-agent V2_CONFIG=/chemin/absolu/profil.json V2_AUTHORIZE=1
```

L'autorisation explicite et `READY_FOR_CANDIDATE_RUN` restent nécessaires.
Les IDs des images de sécurité admises et le scanner doivent être présents
(voir R120-installation.md). Aucun téléchargement de modèle ou appel IA
implicite et aucune admission automatique d'une reconstruction.

## Qualification ciblée

1. Lancer les tests Python ciblés : `python3 -m pytest -q
   tests/test_v2_ollama_compat.py tests/test_v2_ecc_local.py
   tests/test_v2_ecc_local_check.py tests/test_v2_ecc_launch.py
   tests/test_v2_ecc_setup.py tests/test_v2_install.py` (sur une ligne).
2. Sur Linux avec Docker et l'image candidate exacte déjà présente,
   `make ecc-local-check` (le dossier `~/Downloads` doit exister). Le
   fournisseur est une fixture loopback, le conteneur `--network none`.
   Le test exige le plafond réécrit, la pénalité, les cinq délégations
   corrélées, le résultat exporté exact et les tests indépendants.
   Verdict `PASS_R112_NATIVE_OFFLINE` et `shim_caps_verified: true`.
3. Sur un clone propre, `make build V2_FROM_SOURCE=1`, `make agent-up`,
   `make run-agent`. Vérifier les versions, les IDs, le résultat
   `PASS_R105_PACKAGED_OFFLINE` et la disponibilité de V1. Cette vérification
   emballée n'utilise pas Ollama et est distincte du test du shim.
4. Si les ressources admises existent : une seule sonde Ollama ciblée
   (plafond 8 via la traduction testée, `finish_reason: length` refusé),
   puis un seul cycle officiel autorisé sur l'issue simple R11.7 avec le
   profil à 512. Les deux délégations obligatoires, la correction effective,
   les trois tests indépendants et le commit/bundle restent les critères.
   Ne pas relancer les qualifications générales ni imposer cinq délégations
   à ce cycle minimal. Arrêter à la première anomalie, sans modifier la RAM.

Limites : le test unitaire HTTP local simule le fournisseur ; la prise en
compte des champs, la disponibilité du transport sous le seccomp qualifié
et le vrai cycle du pipeline doivent être confirmés sur Linux/Docker.
