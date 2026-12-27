# V2.16 — Tableau de bord des performances (candidat isolé)

Outil local, hors ligne et en lecture seule des événements fournis. Aucun appel IA, fournisseur, Telegram, GitHub, déploiement ou changement de sélection. Aucun remplacement de V2.8–V2.14 : leur code cumulatif n'est pas accessible ici. Le ZIP reprend aussi les fichiers V2.15 à l'identique pour une vérification commune ; ne pas l'appliquer comme un patch cumulatif final. Le contrat V2.14 d'export des mesures reste à raccorder et qualifier.

## Entrée normalisée

Objet JSON strict `{"schema":"v3-performance-events/1","events":[...]}` (8 Mio, 20 000 événements au maximum). Chaque ligne contient exactement :

- `event_sha256`: identifiant unique d'une tentative, SHA-256 hexadécimal minuscule (64 caractères).
- `evidence_sha256`: empreinte de la preuve associée, fournie par l'exporteur ; elle n'est pas vérifiée contre un fichier par ce module.
- `model`: `groq/openai/gpt-oss-20b`, `groq/openai/gpt-oss-120b`, `opencode/big-pickle` (parcours connus ; aucune découverte automatique).
- `source`: `local_observed`, `operator_declared` ou `synthetic`. Étiquette déclarée par l'exporteur, pas une attestation.
- `observed_at`: timestamp UTC Unix entier, en secondes, strictement positif et non futur.
- `outcome`: `success`, `failure`, `timeout` ou `cancelled`.
- `duration_ms`: entier de 0 à 604800000 ; null permis pour une annulation seulement.
- `cost_usd_micros`: entier non négatif, exprimé en millionièmes de dollar US, ou null si inconnu. Ce n'est pas une attestation de facture.

Les champs supplémentaires, identifiants en double et valeurs invalides sont refusés. Aucun contenu brut, prompt, clé, compte, URL ni chemin dans le rapport. Ne pas utiliser des données sensibles comme entrée. Protéger le répertoire de travail par les permissions du système ; la sortie est créée avec mode 0600, sans écraser un fichier existant. Si une erreur d'écriture survient, la sortie éventuelle doit être écartée.

## Utilisation

```sh
python -m scripts.v2_ext_performance --input mesures.json --output performances.html --days 7
python -m scripts.v2_ext_performance --input mesures.json --output performances.json --format json --days 7
python -m unittest discover -s tests -p 'test_v2_ext_*.py' -v
```

Sorties HTML autonome (sans JavaScript ni accès externe) et JSON versionné. Fenêtres de 1–90 jours glissants en UTC, période précédente de même durée. Chaque fenêtre est ouverte à gauche, fermée à droite. Les événements hors fenêtre sont comptés. Les groupes ne mélangent jamais modèles ou provenances. Réussite : succès/(succès+échecs+timeouts), annulations séparées. P50/P95 par rang supérieur sur les succès seulement. Coût total ND s'il manque une mesure ; coût connu affiché séparément. Comparaisons d'évolution désactivées en dessous de 20 observations pertinentes dans chaque période ; seuil descriptif et non preuve statistique. Aucun classement automatique ni autorisation de lancement. L'absence de données ne vaut pas une performance nulle.

## Qualification et limites

Les tests utilisent des fixtures artificielles. Le tableau HTML d'exemple est explicitement synthétique, sans données de fournisseurs. La collecte directe et authentifiée auprès des fournisseurs, le raccordement aux événements natifs et au sélecteur V2.14, les quotas réels et la facturation ne sont pas vérifiés. L'intégration dans la branche complète, l'audit indépendant humain/Claude, la régression V1/V2 intégrale, Ruff, mypy, Docker, Python 3.12, GitHub Actions et LIVE restent à réaliser. Ne pas utiliser pour une décision de production ou un lancement.
