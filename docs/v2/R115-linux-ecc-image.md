# R11.5 — image ECC candidate Linux reconstruite

Base : R11.4 (732 fichiers). L'image ECC locale Mac reste épinglée à
`sha256:3ca79a5f5ef0f1f1226bb24ebcb6a7b4b0d33dfb28ce123394ec57001a02bea3`.
Sur Linux uniquement, le parcours candidat R11.1/R11.3 et son setup
utilisent maintenant l'identifiant exact :

`sha256:c9a5a17d4ef5b02ae381e41d94cff628f8dbcebaea13844643937b28d64e177c`

Preuve reçue : `opencode-R105-ECC-linux-rebuild-evidence.zip`, SHA256
`158e649b638861c41bcd2ea3b820866e79ac78740f6668d020324d2aa9407d3e`.
L'archive est intègre, ses 21 fichiers de contexte sources correspondent
exactement à R11.4 et le 22e (binaire) correspond au pin existant. Le rapport
natif se termine par `PASS_R105_PACKAGED_OFFLINE`, 5 commandes sur 26,
`production_ready=false`, `full_ecc_qualified=false`. Le journal de build
corrobore l'identifiant candidat et l'ascendance déclarée (23+3 couches).
Ce sont des preuves fournies par WorkBuddy, pas une inspection indépendante
des octets de l'image. L'image n'est pas qualifiée G1 par ce patch.

Aucun tag mutable, fallback arbitraire ou pin fourni par le profil n'est
accepté. Le setup, le preflight et l'exécution utilisent la même sélection
par plateforme. L'image est revérifiée par ID avant la création du conteneur.
Les quatre images et rapports du verrou R10.2-C, Gitleaks, seccomp, le
contrôle indépendant des tests, la séparation du réseau fournisseur et
les protections du conteneur demeurent inchangés. Le parcours reste candidat,
sans promotion ni publication, sans OmniRoute obligatoire.

Sur le Linux où cette image a été construite, appliquer le patch, puis
réutiliser le profil du projet de test déjà préparé. Depuis la racine :

```sh
make pipeline-setup V2_CONFIG=/chemin/absolu/opencode-v2-test.json
make pipeline-check V2_CONFIG=/chemin/absolu/opencode-v2-test.json
```

Le chemin ci-dessus est à remplacer par le profil Linux existant. Si le
fournisseur n'est pas configuré, le setup doit rester BLOCKED et ne doit
pas lancer de modèle ni demander des secrets. L'image reste locale au bac
à sable ; un autre VPS doit disposer de la même image ou faire l'objet d'une
nouvelle décision d'admission candidate après reconstruction vérifiée.
