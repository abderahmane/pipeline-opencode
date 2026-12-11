# R11.4 — configuration des ressources et diagnostic

Base : R11.3. Aucune modification du moteur, des permissions, de la Gateway,
des images ou des tests de qualification. OmniRoute n'est pas requis.

Depuis le dépôt OpenCode, pour le projet de test déjà préparé :

```sh
make pipeline-setup V2_CONFIG="$HOME/Downloads/opencode-test-r113/opencode-v2-test.json"
```

Cette commande renseigne les champs d'exemple pouvant être déterminés sans
inventer une preuve. Elle préserve la tâche, le dépôt, le commit, le périmètre
et le fournisseur déjà configuré. Les champs de ressources explicitement
renseignés ne sont pas remplacés par d'autres identités. Les écritures du
profil sont atomiques, mode 0600. Pour observer sans enregistrer :

```sh
python3 -m scripts.v2_ecc_setup --config "$HOME/Downloads/opencode-test-r113/opencode-v2-test.json"
```

Le dossier `r114-qualified` contient exactement les six fichiers de ressources
qualifiées R10.2-C issus de `R108-WorkBuddy-complement.zip`, vérifiés contre le
rapport R10.2-C. Le verrou est épinglé par SHA256 dans le module de setup.
La clé de politique, la revue, le profil seccomp et les quatre empreintes de
rapports sont contrôlés. Le scanner est recherché dans les emplacements locaux
usuels, dont `Downloads/opencode-r9-tools.*`, et n'est accepté que si son SHA256
et son format exécutable correspondent. Aucun binaire n'est téléchargé.
Les identités Docker sont vérifiées sans démarrer de conteneur. Une autre
référence explicitement configurée doit satisfaire le contrat `load_lock`
existant ; un verrou inconnu ne fournit pas automatiquement un nouveau pin.

Le setup peut modifier les champs vérifiés tout en retournant `BLOCKED` et
un code 1 si d'autres ressources manquent. Il n'appelle pas le fournisseur,
ne crée pas de réseau, ne démarre pas de modèle et ne remplace aucun verrou
par une preuve fabriquée. `RESOURCES_FOUND` n'est pas une autorisation :
`make pipeline-check` reste le contrôle complet obligatoire. Celui-ci affiche
désormais un code de cause public lorsqu'il est connu, jamais les détails
bruts d'une exception ou le contenu des configurations.

## Limite Mac / Linux

Le verrou livré est celui de Linux R10.2-C, avec la Gateway `adf5c002…` et
Gitleaks Linux SHA256 `88f91962…5509`. Un Gitleaks macOS ne peut pas avoir cette
identité, et l'ancienne Gateway Mac `d3a88567…` ne convient pas à ce verrou.
La détection doit signaler ces blocages, non les corriger en changeant les
empreintes. Le parcours réel nécessite un ensemble de ressources compatibles
et un fournisseur local isolé déjà disponible. Aucun fournisseur n'est
choisi automatiquement. Ce patch ne prétend pas rendre le parcours réel
opérationnel sur le Mac avec ces ressources incompatibles. Les essais hors
ligne R11.2 restent valides ; aucune nouvelle campagne générale n'est requise.
