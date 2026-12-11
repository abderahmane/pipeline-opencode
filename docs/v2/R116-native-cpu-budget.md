# R11.6 — budget candidat local CPU

Base : R11.5, commit Git exporté `d3a0cfdcc0dbc3e3f078d2dd5ad4b31a93f88a06`.
Le run Qwen3 4B à 5 Gio / 4 CPU a atteint `child-request plan` sans OOM,
mais a expiré au budget natif de 300 s. Ce n'est pas une validation complète.

Seul le plafond explicite `seconds` du parcours candidat local passe de
300 à 1800 s par tentative. Le défaut reste 180 s ; `test_timeout` reste
borné à 300 s. Le délai interne reste `seconds`, le watchdog hôte
`seconds + 30`, la correction indépendante reste limitée à une tentative.
Les limites de sortie, d'événements, de mémoire et de confinement restent
inchangées. La durée de confinement autorisée augmente ; aucun délai illimité.
Le runner reçoit déjà `seconds` par le spec monté en lecture seule : aucune
reconstruction d'image, changement de pin, ni modification de V1 nécessaire.

Pour le prochain essai autorisé : conserver le modèle et sa configuration
5 Gio / 4 CPU / contexte 8192 / une requête ; définir `seconds: 1800` dans
le profil existant, avec out/monitor frais. Vérifier `pipeline-check`, puis
lancer `make pipeline V2_CONFIG=... V2_AUTHORIZE=1` avec le chemin absolu
réel du profil. Budget par tentative, non durée garantie du cycle complet.
Surveiller la pression mémoire globale (pic précédent 7,497/8 Gio) et les
retours des sous-agents. Ne pas assimiler une requête à un retour ou un
retour à un verdict. Le contrat natif actuel exige plan et code-review,
pas nécessairement les cinq ; pour l'essai des cinq, demander explicitement
leur invocation dans la tâche, et relever chaque retour réel séparément.
Le résultat doit inclure les tests indépendants et le commit s'ils sont
atteints ; aucun PASS fabriqué ni autorisation de production.
