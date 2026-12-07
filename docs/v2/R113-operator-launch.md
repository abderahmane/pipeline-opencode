# R11.3 — lancement opérateur V2 avec ECC

Base R11.2, essai natif hors ligne `PASS_R112_NATIVE_OFFLINE`. Le point d'entrée
par défaut de **make** est désormais V2 (`pipeline`), sans appel implicite.
Le Dockerfile historique et `make build`, `make agent-up`, `make run-agent`
restent V1 ; `make build-v1` est son alias explicite. Ne pas remplacer leur image
par le candidat : le contrat d'exécution V1 est différent.

## Utilisation

Copier `docs/v2/r113-profile.example.json` hors du dépôt, puis renseigner les
chemins absolus, le commit réel, la liste de fichiers existants modifiables,
le réseau Docker interne et le modèle local déjà disponible. Le fournisseur
reste facultatif pour les essais hors ligne, mais indispensable pour un vrai
travail IA. OmniRoute n'est pas requis. Aucun secret dans le profil.

```sh
PROFILE="$HOME/opencode-v2-task.json"
make pipeline-check V2_CONFIG="$PROFILE"
# Dans un autre terminal, avant ou pendant le lancement :
make pipeline-monitor V2_CONFIG="$PROFILE"
# Seulement si le précontrôle passe et l'opérateur autorise le fournisseur :
make pipeline V2_CONFIG="$PROFILE" V2_AUTHORIZE=1
```

Le précontrôle vérifie localement l'admission du commit, les fichiers autorisés,
le verrou des images et les rapports, le scanner et le seccomp, les images
exactes disponibles, le réseau et le scan de la consigne. Il ne contacte pas le
modèle. `READY_FOR_CANDIDATE_RUN` n'est ni un test natif ni un résultat de tâche.
Le pipeline refait ces contrôles à chaque lancement. Les dossiers de sortie et
de supervision doivent être neufs, distincts, hors du dépôt, avec parents déjà
créés. Utiliser un autre profil (ou d'autres chemins) pour chaque tâche.

Le moniteur affiche l'attente avant lancement, puis les étapes et les cinq
spécialistes. Il reste limité à 127.0.0.1:8787. Depuis un client SSH sur iPhone :
`ssh -N -L 8787:127.0.0.1:8787 utilisateur@vps` ; ouvrir Safari sur
`http://127.0.0.1:8787`. Ne pas publier le port ; pas de socket Docker dans le
moniteur. Il ne permet ni commandes ni modification du code. L'heure avant
lancement n'est pas une preuve d'activité. Les états sont des observations,
non un verdict de revue. Si le fichier apparaît partiellement, l'interface
signale temporairement l'indisponibilité.

## Installation Docker et limites

R11.3 réutilise l'image ECC R10.5 exacte et les images R10.2-C qualifiées. Pas de
pull, pas de build, pas de remplacement d'image par tag. Sur un autre hôte Linux,
importer ces images et le verrou avec ses rapports et scanner correspondant ;
les identités doivent rester exactes. Un Mac avec l'ancienne Gateway ne satisfait
pas ce verrou Linux. Le modèle local doit déjà exister (voir R11.1). Aucun
fournisseur, image ou serveur n'est installé automatiquement. Pas de promotion
production, pas de publication GitLab, pas de prise en charge ajoutée des autres
plugins. La mémoire entre tâches reste non persistante dans ce parcours. Le
profil de tests indépendant reste Python unittest. Ce patch ne modifie ni les
permissions, ni le moteur, ni les images, ni la qualification R10.2-C.
