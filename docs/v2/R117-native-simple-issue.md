# R11.7 — candidat local CPU, issue minimale

Base : R11.6, export Git `46ca677d6627903c19e5ea595d31c4052a64dc54`.
L'essai R11.6 a observé les retours de plan et tdd, la demande build-fix,
mais aucun export qualifié, aucun commit final. Des OOM ont fortement
ralenti l'inférence. Un délai plus long ne corrige pas les OOM.

Le plafond natif explicite passe de 1800 à 3600 s **par tentative**.
Le défaut reste 180 s, le watchdog hôte reste `seconds + 30`, le délai
indépendant des tests reste borné à 300 s. Une correction au plus après
un véritable échec de test ; aucun réessai après une erreur infrastructure.
Un cycle avec correction peut dépasser une heure. Le temps autorisé de
confinement augmente ; tous les autres gardes, pins, images et V1 restent
inchangés. Aucun changement du runner embarqué ni reconstruction requis.

Utiliser le fixture externe `opencode-test-r117.zip` : une fonction add(a,b)
qui soustrait au lieu d'additionner, une seule ligne modifiable, trois tests
indépendants (deux initialement en échec). Ne pas modifier le fixture original
ni les tests. Préparer un nouveau dépôt Git et un profil via son prepare.py,
en réutilisant les ressources et le fournisseur du profil R11.6 existant.
Utiliser un filesystem à st_dev cohérent (dans le sandbox, /dev/shm), avec
sorties et suivi frais. `seconds: 3600` ; `test_timeout: 120`.

Conserver Qwen3 4B Instruct, 4 CPU, contexte 8192, une requête. Envisager
6 Gio seulement si la marge globale vérifiée le permet. Cache KV q8_0 et
Flash Attention seulement si réellement compatibles et actifs sur CPU.
Surveiller les OOM du fournisseur et du cgroup global ; interrompre en cas
d'OOM répétés ou risque pour les autres services. Ne pas prétendre qu'une
configuration a résolu le problème avant preuve réelle.

Après `make pipeline-check V2_CONFIG=...`, lancer explicitement
`make pipeline V2_CONFIG=... V2_AUTHORIZE=1` sur le profil créé. Demander les
cinq spécialistes ; observer chaque retour réel (pas seulement une demande).
Le contrat natif impose toujours plan et code-review, pas les cinq. Distinguer
PASS du pipeline et validation des cinq spécialistes. Exiger les trois tests
indépendants réussis, l'export contrôlé, le commit local et le review.bundle.
Aucun push ni production_ready, aucun appel payant, aucun OmniRoute.
