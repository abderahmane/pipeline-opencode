# V2-L13 — Transport privé superviseurs / contrôleur (candidat)

**NO-GO production.** Aucune variable d'environnement ne lie ce transport, aucun changement de groupe GitHub, Compose, n8n, Publish Gate ou protocole agent 3. Le contrôleur séquentiel est conservé. `MAX_PARALLEL_REPOS=1` reste imposé. Le nouvel adaptateur de lancement/confinement du vrai pipeline n'est pas livré par ce patch.

## Contrat

`IpcController` réutilise `Coordinator.claim` (admission avant/après réservation atomique), puis crée un `socketpair(AF_UNIX, SOCK_SEQPACKET)` sans nom ni listener. Un seul endpoint est transféré au superviseur Python de confiance par l'adaptateur `IpcWorkerHandle.start`; le parent ferme sa copie. Le worker appelle `worker_gate(fd, lease, prepare, deadline=...)` AVANT tout appel OpenCode. Le descripteur devient non héritable. `Gate` utilise désormais un `AttemptStore` structurel : le proxy `RemoteSlots` n'a besoin ni de chemin ni de fichier SQLite. L'autre endpoint reste au contrôleur.

Le canal est une capacité privée obtenue par transmission du descripteur, pas une authentification par PID (SO_PEERCRED d'une socketpair créée dans le parent n'identifie pas le futur enfant). **Ce modèle suppose un superviseur de confiance** et l'impossibilité pour l'agent de lire ses descripteurs, de l'inspecter, de lui injecter du code ou d'accéder au registre. Le non-héritage par exec est nécessaire mais insuffisant contre un processus du même UID, `/proc`, ptrace, SCM_RIGHTS ou un montage hôte. En recette réelle, séparer les identités et namespaces, interdire ptrace/accès au `/proc` des superviseurs, ne monter ni registre ni endpoint ni socket Docker dans les agents. Ne pas placer le superviseur et l'agent dans le même domaine de confiance. L'adaptateur doit en apporter les preuves sur la VM ; il n'est pas fourni ici. Aucun reconnect automatique ni transmission du FD via variable d'environnement.

Chaque message est un paquet JSON UTF-8 de 4 Kio maximum, version 1, séquence entière stricte croissante, liste d'identifiants bornés. Champs inconnus, répétitions de clés, paquets tronqués, FD auxiliaires, opérations étrangères ou répétées : fermeture du canal. Aucun `run_id`, statut GitLab, commande, chemin ou preuve booléenne ne vient du worker. Le run est fixé par le parent lors de la création de la session. Une session par réservation de run : une seconde admission avec le même identifiant est refusée par le registre. Les codes de réponse sont fermés; les erreurs internes ne traversent pas le canal.

| Opération | Effet |
|---|---|
| reserve | FIFO existant, au plus une tentative simple en attente/active sur la session ; enregistre la frontière hôte avant d'autoriser |
| pair | deux réservations atomiques ECC, aucune si capacité insuffisante, respecte la FIFO |
| cancel | uniquement une demande encore en attente, jamais une autorisation accordée |
| finish | demande de révocation et vérification hôte, pas une déclaration de terminaison |

`HostProof.register(attempt, deadline)` prépare une frontière inerte identifiée par le parent. `revoke_and_verify(attempt, deadline)` doit interdire tout nouveau lancement pour cette autorisation AVANT de démontrer l'arrêt complet. C'est une interface de confiance, pas une preuve OS en elle-même : le véritable backend devra établir la correspondance entre autorisation et invocation et vérifier la disparition de tous ses descendants, même en cas de lancement incomplet ou de service agent distant. Un code de retour, un reçu du worker et un TTL ne suffisent pas. En cas d'échec de register ou de preuve, les réservations restent dans SQLite. Vérification hors transaction SQLite, puis transition atomique du ticket. Les deux preuves ECC restent individuelles.

Échéance monotone du run imposée côté hôte ; 5 s de timeout par opération socket côté client (15 s pour finish, comprenant la fenêtre de nettoyage de 10 s) ; au plus 100 000 échanges par session. Ces bornes sont candidates. Les callbacks d'adaptateur doivent eux-mêmes être bornés et ne sont pas interrompus par la socket. Un client ne réutilise jamais un canal après perte ou réponse invalide. EOF avec tickets en attente ou actifs, crash après autorisation, réponse perdue, lancement partiel : aucune libération automatique. Un EOF sans ticket ne prouve pas l'arrêt du worker ; `IpcController` exige aussi `wait` et `stop` vérifiés. En cas de session non qualifiée, le run reste réservé, même si un nettoyage a été effectué. Réconciliation humaine après observation indépendante ; jamais supprimer/recréer le registre pour débloquer une recette. La contention SQLite et le transport peuvent consommer le délai disponible; aucune tentative après échéance locale (Gate).

## Validation et limites

`python -m pytest -q tests/test_v2_l13_host_ipc.py` : tests adversariaux du protocole, deux processus Python réels avec un jeton commun, non-héritage lors d'un exec normal, crash après réservation, cycle de vie du contrôleur, raccordement au vrai `_run_ai` avec exécution OpenCode simulée. Les preuves de terminaison par tentative sont des doubles de test; le contrôleur de test arrête et récolte les vrais superviseurs Python, pas des agents OpenCode. Pas de backend Docker positif ni d'isolation UID/namespaces démontrée.

Avant toute activation : backend hôte concret et vérifié (liaison exacte entre autorisation et cgroup, arrêt, révocation, preuve d'absence de FD et DB côté agent), tests adversariaux sur VM, qualification V2-L10A/L11A, garde d'admission V2-L12 en enforce approuvée, rapprochement des réservations V2-L14A si aucun appel ne démarre, workflow n8n de déclenchement, limites réelles fournisseur, seuils et mesures V2-L13.3. Ce transport ne mesure pas les requêtes internes du fournisseur et ne résout pas l'incertitude budgétaire avant lancement.

Retour arrière : revert du patch. Ne pas supprimer les registres existants. Aucun changement de schéma SQLite.
