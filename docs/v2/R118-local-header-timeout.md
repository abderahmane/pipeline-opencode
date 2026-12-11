# R11.8 — délai HTTP du fournisseur local

Base : R11.7 (R11.6 export 46ca677d6627903c19e5ea595d31c4052a64dc54
+ opencode-V2-R11.7-simple-issue-budget.patch).

R11.7 : zéro OOM observé, mais des délais d'attente des en-têtes HTTP
ont empêché la progression après le retour du plan. Le budget global de
3600 s n'a pas été épuisé : le run a été arrêté après environ 31 minutes.

Le générateur de configuration du runner local définit explicitement
`providers.local-ecc.settings.headerTimeout = 900000` (millisecondes,
15 minutes) conformément au format OpenCode V2. Seul ce délai change.
Le runner est copié depuis les sources dans le contexte en lecture seule :
pas de reconstruction Docker. La durée globale reste bornée par `seconds`
(maximum 3600 par tentative) et le watchdog hôte par `seconds + 30`.
Les délais de flux, les retries OpenCode, les délais des outils et des
sous-agents, les permissions, le réseau, les images et V1 restent inchangés.
Le délai de wait ECC de 90 s n'est pas modifié faute de preuve de blocage.

Avant un nouveau run réel, confirmer sur le binaire épinglé 2.3.0 que le
paramètre est accepté et effectif (sonde A/B avec réponse SSE locale, sans
appel payant), puis vérifier `pipeline-check`. Une sonde ne qualifie pas le
cycle complet. Réutiliser le fixture externe opencode-test-r117.zip et
son prepare.py, avec sorties fraîches, le fournisseur existant, Qwen3 4B,
6 Gio si disponibles, 4 CPU, 8192 de contexte, Flash Attention/q8_0 actifs,
une requête simultanée. Surveiller les OOM et l'avancement réel. En cas
échec de transport ou stagnation prolongée, conserver les preuves et ne
pas multiplier les retries. Exiger les cinq retours distincts, les 3 tests
indépendants réussis, le commit local et review.bundle. Aucune publication,
aucune promotion production, aucun OmniRoute ni modification de RIMSPOTS.
