# R11.9 — contexte compact des délégations ECC locales

Base : R11.8 (export Git R11.6 46ca677d6627903c19e5ea595d31c4052a64dc54,
patches incrémentaux R11.7 puis R11.8). Aucun changement d'image.

Dans le journal réel R11.7, le retour `ecc-delegate` du Planner faisait
5183 octets UTF-8 : consigne utilisateur, texte assistant, identifiants,
modèle, snapshot, compteurs et état idle. Le nouveau format contient
uniquement le texte visible final de l'assistant et un avertissement que
ce retour est un conseil non fiable, jamais une approbation ou un test.
Rejoué sur ce même enregistrement : 3165 octets (-38,9 %), dont 3025
pour le texte du spécialiste. Ce n'est ni un comptage de tokens ni une
mesure d'inférence R11.9.

`compactAdvice` conserve le garde de 65536 octets sur le contexte natif,
exige un message assistant final `finish=stop` contenant du texte visible,
refuse un état idle explicitement non réussi et refuse les conclusions
vides ou dépassant 4096 octets. Aucun texte final n'est tronqué. Les
messages antérieurs, raisonnements, sorties brutes d'outils et métadonnées
ne sont pas recopiés dans le résultat. Les résultats restent non fiables;
les cinq délégations et la qualification indépendante ne changent pas.
`child-waited` n'est émis qu'après extraction valide. Le test fixe R11.2
vérifie que le texte reçu correspond exactement au marqueur réel du
spécialiste attendu, et non à un placeholder.

Les templates locaux conservent les instructions scellées ECC et leurs
règles d'approbation; un suffixe demande de ne pas répéter la consigne et
de rendre les conclusions actionnables, environ 120 mots au plus pour
une issue simple, sans omettre risques ni incertitudes. Le parent reçoit
une consigne de délégation concise. Ce sont des consignes, pas une garantie
de longueur en tokens. Le plafond en octets peut refuser une réponse
longue; on ne masque pas ce cas. Aucune modification du catalogue de
l'image, des permissions, des agents, des outils, du réseau, des limites
Docker, du délai de délégation, du watchdog, de la qualification ou de V1.
Le budget 3600 s, headerTimeout=900000 ms et le profil restent inchangés.
Pas de changement de stratégie de compaction OpenCode ni réduction du
prompt système initial ou des schémas d'outils dans ce patch.

Validation réelle requise : vérifier l'export Git de l'opérateur, réutiliser
le fixture externe R11.7 et le fournisseur local existant (6 Gio si marge
suffisante, 4 CPU, 8192 tokens, q8_0/Flash Attention, une requête). Mesurer
les tokens d'entrée et de sortie par requête, ainsi que les retours de
chaque spécialiste (sans enregistrer de secrets). Comparer au précédent
run. Vérifier les cinq retours, la modification de app.py, 3/3 tests
indépendants, commit local et review.bundle. Si le contexte reste trop
long, conserver les preuves et identifier les contributeurs restants
avant tout autre patch. Aucune qualification G0–G4, reconstruction,
publication, promotion production, OmniRoute ou appel payant.
