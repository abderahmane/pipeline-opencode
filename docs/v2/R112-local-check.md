# R11.2 — vérification native du nouveau pipeline ECC

Base R11.1. Le raccourci opérateur `make pipeline` sélectionne le parcours
V2 R11.1 (affiche l'aide sans arguments). Le build/Compose historique V1
reste intact : ce patch ne promeut pas une image candidate non prouvée.
Le lancement réel reste explicite, voir `R111-native-ecc-local.md`.

Sur le Mac qui possède déjà l'image R10.5 :

```sh
make ecc-local-check
```

Un seul essai ciblé, pas de campagne G0–G4, pas d'OmniRoute, pas de
reconstruction ni de téléchargement. L'essai exécute le **runner et le
plugin natifs R11.1**, pas le banc R11.0, avec un fournisseur fixe sur
loopback, dans un conteneur sans réseau. Les cinq spécialistes doivent être
observés et attendus avec l'identité du vrai enfant, et les résultats de
neuf appels doivent être corrélés au journal natif. Le contrôleur hôte
vérifie le contenu exporté, les modes et l'intégrité du test protégé.
Deux conteneurs séparés exécutent le petit test unittest témoin sur les
octets de départ et les octets finaux. Codes attendus [1,0].

Le résultat est conservé sous `~/Downloads/R112-ECC-*.zip`.
`PASS_R112_NATIVE_OFFLINE` ne qualifie ni le producteur ni les images :
le seccomp verrouillé et le sandbox qualifié ne sont pas utilisés par cet
essai sur données fictives. Il ne remplace pas le contrôle indépendant du
parcours réel, et ne démontre ni le fonctionnement d'un vrai modèle, ni
une correction réelle, ni la publication GitLab, ni la promotion Docker.
Le test ciblé utilise les cinq spécialistes et trois outils ECC, plus edit.
Les huit outils et l'autocorrection ont été testés séparément dans R11.0.
