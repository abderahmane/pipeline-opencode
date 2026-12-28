# V2.19 — Préqualification isolée (pas une admission production)

Le contrôle est volontairement limité à l'archive V2.15–V2.19. Il ne remplace pas `scripts/v2_ext_final_qualification.py` ni le workflow historique. Il ne valide pas V1/V2, V2.0–V2.14, LIVE ou une publication. Aucune preuve déclarative ne peut ouvrir le verrou.

Depuis une extraction neuve de confiance, avec Python 3.11+ (cible projet à confirmer) et `packaging`, Node et un compilateur TypeScript de confiance déjà installés hors du candidat :

```sh
python -B -m scripts.v2_ext_release_preflight . --run-local-tests --typescript-module /chemin/typescript/lib/typescript.js
```

La commande exécute les tests du candidat : ne jamais l'utiliser sur du code non fiable. Ce n'est pas un bac à sable. Ne pas modifier l'extraction simultanément. Aucun téléchargement, installation, push ou appel fournisseur n'est prévu par ce module. L'environnement transmis aux tests est réduit, ce qui n'interdit pas techniquement toute lecture de fichiers ou tout accès réseau par du code malveillant.

La liste des fichiers et le nombre attendu de tests sont figés pour cette livraison isolée ; leur modification nécessite une révision explicite. L'inventaire refuse les fichiers supplémentaires, manquants, spéciaux et liens symboliques. Il calcule les empreintes SHA-256 des octets avant/après, sans prétendre prouver l'origine du candidat. Le contrôle de syntaxe compile les sources Python en mémoire et utilise `node --check` pour le fichier CJS. Les tests ignorés, absents, en erreur, ou le changement d'inventaire bloquent la préqualification. La présence d'outils ne prouve pas leur exécution. Le compilateur doit être fourni pour éviter l'ignorance du test JS/TS.

Codes de retour : 2 = refus ou préqualification locale incomplète ; 3 = préqualification locale réussie mais livraison globale bloquée. Aucun code 0 d'admission production. Les rapports JSON peuvent être comparés mais ne sont ni une signature ni une preuve d'audit indépendant.

## Passage à la qualification complète

1. Retrouver la véritable base V2 et le cumul V2.14 avec leur identité Git, sans reconstruire les lots manquants à partir de suppositions.
2. Appliquer les ajouts V2.15–V2.19 sur une branche propre, résoudre les conflits et comparer V1/V2 à la base de référence. Examiner et adapter le préflight (inventaire isolé) et intégrer les nouveaux modules au parcours de qualification existant sans remplacer le workflow historique.
3. Vérifier le contrat Telegram/mobile sur des checkpoints authentifiés ; qualifier les interfaces avec la sélection dynamique, le dashboard, l'analyse architecturale et les dépendances.
4. Exécuter Ruff, mypy, Python 3.12, les tests Node/ECC, la régression exhaustive V1/V2, les images Docker natives et les scénarios synthétiques GitHub Actions sur une base propre. Vérifier les dépendances réelles contre une source de vulnérabilités à jour et de confiance. Ne pas lancer de fournisseur LIVE sans autorisation.
5. Faire examiner indépendamment par Claude le diff, les preuves, les tests et les contrats réels. Traiter les écarts et rejouer les suites concernées. La décision de publication appartient à l'opérateur ; aucun push automatique.
