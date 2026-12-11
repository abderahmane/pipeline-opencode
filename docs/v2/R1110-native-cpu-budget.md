# R11.10 — budget CPU local étendu

Base : export Git R11.9 `1557a42beb677eb4f6cdbbd21d30f0ce6fb92517`.
Le rapport R11.8 confirme trois retours ECC, aucun OOM, mais un cycle
incomplet à 3600 s. Le contexte croît jusqu'à 7699 tokens et le fournisseur
utilisait 16 threads pour un quota CPU de 4. R11.9 compacte les retours ;
son efficacité en inférence réelle reste à mesurer.

Le plafond explicite `seconds` passe de 3600 à 7200 s **par tentative**.
Le défaut reste 180 s. Le watchdog hôte conserve `seconds + 30` et le
runner natif reçoit la même durée via le spec. Le timeout HTTP de 900000 ms,
les délais ECC et le plafond des tests indépendants de 300 s sont inchangés.
Une seule correction après échec des tests reste possible : le cycle entier
peut donc dépasser deux heures. Le temps de confinement autorisé augmente ;
aucune autre protection, image, politique, permission ou règle V1 ne change.
Pas de reconstruction Docker.

Pour le test local, réutiliser le fixture officiel R11.7 via prepare.py,
avec un dépôt propre, un st_dev cohérent, et des chemins out/monitor frais.
Fixer explicitement `seconds: 7200` dans le profil généré. Conserver Qwen3
4B Instruct, contexte 8192, 6 Gio si la marge globale est vérifiée, un seul
modèle et une seule requête, Flash Attention et cache q8_0 réellement actifs.
Aligner `num_thread=4` dans le fournisseur Ollama par un mécanisme supporté
par la version installée ; vérifier les threads réellement utilisés et le
débit. Ce réglage est externe au harnais, ne nécessite pas de nouveau poids
et ne doit pas modifier les sources ni les protections. Si une variante
locale du modèle est nécessaire, documenter son identifiant, vérifier les
poids identiques, ne conserver qu'un modèle de test et adapter le profil.
Ne pas prétendre que quatre threads accélèrent nécessairement l'inférence.

Après `make pipeline-check V2_CONFIG=...`, lancer une seule campagne réelle
avec `make pipeline V2_CONFIG=... V2_AUTHORIZE=1`. Observer les cinq retours
réels (le contrat natif impose plan et code-review seulement), les tokens par
requête, les retours compacts, le débit, les erreurs HTTP et la mémoire.
Exiger app.py corrigé, 3/3 tests indépendants, commit local et review.bundle.
Arrêter proprement en cas d'OOM répétés, de risque pour les autres services
ou de boucle sans progrès ; conserver les preuves. Ni promotion production,
ni publication, ni qualification G0–G4, ni OmniRoute, ni appel payant, ni
modification de RIMSPOTS. Le plafond n'est pas une garantie de réussite.
