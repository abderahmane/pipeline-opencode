# V2.27 — Protocole d'audit externe (candidat isolé)

Le contrôleur `scripts.v2_ext_independent_audit` prépare un audit en lecture seule du candidat exact et de ses preuves. Il n'exécute aucun modèle, n'installe rien et ne permet ni lancement du pipeline ni admission en production. Le transport réel Claude, l'identité authentifiée du réviseur, la séparation des droits et la collecte des preuves doivent être raccordés au runner complet. Un rapport signé prouve la possession de la clé configurée, **pas** l'utilisation de Claude ni l'indépendance organisationnelle. Un opérateur ne doit jamais créer une clé de signature pour s'auto-approuver.

## Configuration JSON (via `Config.from_mapping`)

| Paramètre | Défaut |
|---|---|
| enabled | false |
| allow_dispatch | false |
| reviewer_id, model, public_key_hex | vides, obligatoires pour activer |
| scopes | regression, live-contracts, security, configuration |
| ttl_seconds | 3600 |
| max_evidence | 256 |
| max_findings | 100 |
| max_report_bytes | 262144 |

La clé publique Ed25519 brute (32 octets, 64 caractères hexadécimaux minuscules) doit être obtenue et épinglée par un canal indépendant. La clé privée ne doit jamais entrer dans le runner. La vérification utilise `cryptography` (testé localement avec 46.0.4 ; dépendance optionnelle au repos, obligatoire à la vérification, absence bloquante). Ne pas installer automatiquement cette dépendance. Le verrou de production, la consommation unique, le refus d'un contrôle non exécuté ou d'un constat autre qu'informatif sont des invariants de sécurité, pas des options.

## Cycle

1. Le runner authentifie l'opérateur et calcule les empreintes SHA-256 actuelles du candidat et des preuves (diff, journaux, rapports), depuis un instantané immuable et non sensible. `Controller.prepare(candidate_sha256=..., evidence={...}, now=...)` renvoie la demande, son empreinte et un jeton d'approbation. Les libellés de preuves ne doivent contenir aucun secret. Les données brutes ne sont pas incluses. L'adaptateur externe doit fournir au réviseur un accès autorisé aux preuves correspondantes et vérifier leurs empreintes.
2. L'opérateur peut transmettre la demande par un canal externe, ou autoriser `dispatch` avec le jeton et un adaptateur de confiance explicitement configuré. L'adaptateur doit appliquer ses propres budgets, timeout, authentification et politique de confidentialité ; aucun transport n'est inclus. Le jeton n'est pas transmis à l'adaptateur. Aucun retry automatique après échec ou timeout.
3. Le réviseur externe retourne un objet `v3-audit-report/1` : `request_sha256`, `reviewer_id`, `model`, `completed_at` (epoch secondes), `checks` (chaque scope exactement une fois, pass/fail/not_run), `findings` (id, severity, evidence, summary). Chaque constat référence au moins une preuve de la demande. La signature Ed25519 porte sur `canonical(report)` (JSON ASCII, clés triées, séparateurs compacts, sans NaN), encodée en hexadécimal minuscule. Le rapport et la signature sont des données non fiables jusqu'à validation ; ne jamais exécuter un texte de rapport.
4. `accept` reçoit le rapport, la signature et les empreintes actuelles recalculées par le runner. La demande doit être active, non expirée et correspondre exactement au candidat. Une réponse valide consomme la demande. Une demande remplacée, annulée ou issue d'un autre démarrage est inutilisable. Les rapports invalides ne donnent aucun reçu. Conserver les preuves et signatures hors du module pour audit ultérieur.
5. `signed_review_pass` n'est qu'un résultat de vérification de reçu ; `independence_proven`, `claude_execution_verified`, `release_authorized`, `production_ready` restent toujours faux. Un constat non informatif ou un contrôle fail/not_run bloque le reçu. Un nouveau cycle est nécessaire après correction du candidat. Le préflight V2.19 reste inchangé et ne doit pas être contourné.

Limites : un seul audit en attente par contrôleur, état volatile, horloge et instantané fournis par le runner de confiance, pas de preuve cryptographique du fournisseur/modèle, pas de qualification LIVE. Le runner doit sérialiser les modifications du candidat avec l'audit, contrôler la taille des réponses avant décodage et ne pas exposer les jetons. Le module est une interface pour l'intégration future, pas un audit Claude exécuté. Les tests emploient des clés éphémères locales et un adaptateur simulé.
