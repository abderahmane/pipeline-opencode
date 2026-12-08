# R12.2 — Corrections ciblées de l'audit R12.1

Base : export Git R12.1 `06f725af84aa7816a8ce1d185d83207653c114ae`.
V2 reste le défaut, V1 reste accessible ; aucune promotion de `PILOT_ONLY`,
aucune modification des politiques d'admission, des IDs qualifiés, du catalogue
ECC scellé, du confinement ou des permissions des agents.

## Corrections

- B1 : les workflows historiques passent `RUNTIME=v1` à Make plutôt que
  d'introduire une variable hors contrat dans l'environnement du pipeline.
  Corrections de lint ciblées sur les fichiers cités dans l'audit. Exécuter
  Ruff et mypy dans l'environnement de qualification avec les versions verrouillées.
- B2 : les entrées V2 principales refusent les options historiques V1
  `ARGS`, `FLUTTER`, `SCANNER`, `OMNIROUTE`, `ECC_SHIELD_BUILD` et
  `PERMISSIONS_PROBE`, même si elles viennent de l'environnement. Utiliser
  `RUNTIME=v1` ou les alias `*-v1` ; les cibles historiques spécialisées
  continuent de transmettre leurs options à V1. Guide complet actualisé.
- B3 : scanner le diagnostic entier avant de ne transmettre que sa fin,
  au maximum 6 Kio UTF-8, avec marqueur d'omission. Le runner borne de
  nouveau la donnée avant l'écriture du spec. Le shim limite la taille de
  la requête JSON à 64 Kio, demande `stream_options.include_usage` et
  refuse l'export si les compteurs sont absents, invalides, hors plafond ou
  si `prompt_tokens + completion_tokens >= 8192` ; SSE et JSON couverts.
  La limite d'octets n'est pas une tokenisation : un fournisseur qui
  tronque l'entrée puis ne rapporte que le contexte conservé peut encore
  masquer une troncature. Il faut vérifier le comportement d'Ollama 0.40.21
  sur un prompt volontairement trop long, sans le confondre avec la sonde
  du plafond de sortie. Aucun appel implicite au modèle ni nouveau tokenizer.
- B4 : `ECC_LOCAL_WAIT_MS` vient de `spec.seconds * 1000` ; accepté de
  1 000 à 7 200 000 ms, jamais au-delà du budget de la tentative. Le
  watchdog du runner et celui de l'hôte sont inchangés ; les 15 s de
  découverte de l'enfant et les 5 s de lecture de contexte sont conservées.
  Le délai HTTP de 900 s est inchangé.
- Profil local JSON et CLI : `seconds` obligatoire, de 1 à 7200 par
  tentative. Une correction éventuelle a son propre budget ; imposer un
  plafond externe total pour une campagne. `qualification.json` est publié
  après fsync par lien atomique sans écraser un rapport existant.

## Installation / pilote

`make build`, `make agent-up`, `make run-agent` sans profil installent et
vérifient le candidat emballé, hors ligne lors de l'exercice. Ne pas
confondre ce résultat avec un pipeline prêt. Un hôte neuf doit disposer
exactement des cinq images admises, du scanner attesté et d'un fournisseur
configuré ; le registre privé par digest décrit dans R120 reste à renseigner
avec les références réelles. Aucune image reconstruite n'est automatiquement
admise. V1 : `make build-v1`, `make agent-up-v1`, `make run-agent-v1`.

Le pilote local ne prend en charge que `python-unittest` pour ses tests
indépendants ; les autres profils ne sont pas admis sur ce parcours.
Ne pas utiliser `provider_mode=openai-compatible` avec Ollama : ce mode
historique direct ne possède pas les contrôles de troncature du shim.

## Contrôles restants sur Linux/Docker

1. `ruff check .`, `mypy`, suite pytest et tests JS ECC : aucune promotion si
   une porte obligatoire échoue.
2. Vrai clone propre, `make build V2_FROM_SOURCE=1`, `make agent-up`,
   `make run-agent` et preuve de `PASS_R105_PACKAGED_OFFLINE`. Vérifier les
   commandes V1 et le refus des options V1 sur les entrées V2.
3. Avec l'image ECC admise exacte, `make ecc-local-check` ; obtenir
   `PASS_R112_NATIVE_OFFLINE` et `shim_caps_verified=true`. Sur le fournisseur
   local existant, sondes ciblées plafond 8, usage SSE et contexte saturé.
4. Un seul cycle autorisé R11.7 avec Planner et Code Reviewer, profil
   explicite (512 tokens de sortie, 8192 de contexte, 4 threads), correction,
   3/3 tests indépendants, commit local et `review.bundle`. Ne pas utiliser
   les permissions élargies du script expérimental WorkBuddy. Respecter le
   budget total de campagne et les ressources existantes.

Pas de supervision mobile, nouveau modèle, appel payant, publication Git
ou modification de RIMSPOTS.
