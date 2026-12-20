# V3.29 — raccordement local, Telegram et mode strict sans dépense

Candidat de stabilisation. Le nouveau point d'entrée
`python -m scripts.v3_operational_runner` exécute réellement la préparation
Git isolée V3.12 via C2/C3 et C4 avec dédoublonnage inter-lots. Il ne
lance pas d'agent IA, n'exécute pas le code des issues et ne publie rien.
Tous les interrupteurs sont OFF dans l'exemple fourni.

## Configuration et utilisation

- Créer un répertoire d'état privé (0700), externe au dépôt des sources
  et aux sorties Git. Les fichiers de configuration JSON doivent être
  privés (0600), appartenir à l'opérateur, sans lien symbolique.
- Copier `v3-operational-runner.example.json` et activer `enabled`,
  `local_git`, renseigner le SHA-256 stable du projet. `telegram_poll`
  reste indépendant (OFF par défaut). Limites de requêtes de contrôle
  et de cycles de polling configurables.
- C2 : enabled=true, models=[un seul modèle approuvé], active_model=ce
  modèle, modules.recovered.enabled=true, parallel=true. Pour le mode
  Telegram, modules.telegram_control.enabled=true, operator_id et
  allowed_actions explicitement définis. Ne pas activer le contrôle
  Telegram historique en même temps. Ce runner local n'héberge pas les
  autres adaptateurs (mémoire, audit, sélection opérationnelle, etc.).
- C3 : enabled=true, operations=["recovered"] ; ajouter "telegram_control"
  si Telegram est activé. C4 : enabled=true, operations=["recovered"],
  deduplicate_issues=true. Utiliser la même base intacte.
- Préparer les fichiers puis définir les arguments communs :
  `--root /chemin/prive --config runner.json --central central.json --orchestrator orch.json --journal journal.json`.
  Les exemples de chemins sont à adapter. Commandes : `init` une seule
  fois ; `status` ; `control start --authorize` ; `prepare --source ... --out ... --commit ... --batch ... --operation-id ... --issues issues.json --authorize`.
  Le fichier issues contient une liste d'objets {issue_id, paths}, par
  exemple [{"issue_id":"17","paths":["src/a.py"]}].
- `control pause|resume|stop --authorize` modifie l'admission des lots.
  /lancer ouvre l'admission ; il ne déclenche pas automatiquement un
  lot ni un modèle. La préparation reste une commande explicite de
  l'opérateur. Aucun processus actif n'est tué : les transitions se
  font entre lots. Une demande pendant un lot actif est refusée.
- `telegram --authorize` avec V3_TELEGRAM_TOKEN dans l'environnement
  du processus lance une session de polling finie, un seul consommateur
  par répertoire privé. Le contrôleur C3 existant filtre utilisateur,
  chat, âge et confirme les actions ; le backend persiste les
  révisions/empreintes des confirmations. Redémarrer une session
  invalide les confirmations en mémoire. Ne pas utiliser simultanément
  le même bot dans un autre consommateur. Aucun envoi automatique
  par défaut. Le transport Telegram réel reste à qualifier.
- L'identité de configuration est liée à l'état durable. Changer une
  configuration déjà utilisée exige une migration d'état explicitement
  revue ; aucun reset automatique du journal ou des confirmations.
  Arrêter tous les anciens workers avant installation. Une interruption
  durant un travail bloque l'état ; pas de reprise automatique ni
  procédure automatique pour libérer des réservations. Ne pas remplacer
  ou supprimer les bases pour débloquer.

## Modèle unique et zéro dépense

Le runner local exige exactement un modèle C2 actif et ne possède aucun
chemin d'inférence. Les trois entrées historiques `v3_activation`,
`v3_direct` et `v3_routed_issue` acceptent l'option facultative
`--strict-central-config` (fichier C2 privé, voir placement dans --help).
Le mode strict refuse le routage à deux modèles et les routes non
concordantes ; même une route publique à modèle unique est refusée
tant qu'aucune garantie de plafond fournisseur zéro dépense vérifiable
n'est implémentée. Une preuve tarifaire fournie par l'opérateur, un
quota local ou un readback du gateway ne suffisent pas. Il n'existe
pas de paramètre permettant d'autoriser une dépense dans ce mode.

Les entrées V1/V2 et les modes V3 historiques sans option stricte
restent inchangés pour compatibilité ; ils sont hors de cette garantie.
L'opérateur doit imposer le point d'entrée strict et ne pas laisser
tourner les autres runners. Aucune attestation LIVE ni qualification
du runner Docker/IA ou du compte fournisseur n'a été effectuée.

## Qualification

Fixtures locales : opérations Git réelles sans remote, journaux
temporaires, transport Telegram simulé, aucun fournisseur contacté.
Ne pas confondre commande d'autorisation locale avec lancement
effectif d'un agent IA. La production reste non qualifiée.
