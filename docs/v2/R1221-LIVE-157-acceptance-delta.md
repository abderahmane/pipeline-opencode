# R12.2.1 V2 — LIVE #157 : critères d'acceptation différentiels

Base : `opencode-R12.2.1-v2-LIVE-157-review-policy.patch` appliqué.

Le dernier essai LIVE démontre le TDD RED/GREEN/REFACTOR (9 anciens tests,
5 nouveaux tests en échec attendu, puis 14/14 réussis), les audits ECC et
AgentShield. La publication est bloquée par les critères 157.8 et 157.12 ;
la tentative d'ajouter CORS globalement a correctement été refusée hors périmètre.

- Le planificateur reçoit l'ensemble des critères et doit signaler les
  contradictions explicites avant le développement (`DECISION_REQUIRED`).
- Le critère général de conformité à AGENTS.md est évalué par deux lectures
  isolées : archive initiale et candidat testé. Le constat initial est lié au
  SHA256 de l'archive et réutilisé uniquement tant que l'archive est identique.
  Une dette préexistante non aggravée et non explicitement visée n'est pas une
  violation introduite par la tâche. Aucun verdict initial ne vaut dispense
  automatique. Le candidat doit obtenir un verdict positif avec preuve.
  Une vérification ambiguë/incomplète reste bloquante ; un échec du critère
  général déclenche une décision de périmètre, jamais un élargissement automatique.
  Les critères demandant une modification explicite ne sont pas réinterprétés.
- Un résumé français est généré par le contrôleur à partir des observations
  de tests et d'audits, soumis au scanner, puis transmis par le circuit normal
  des rapports. Aucun README n'est modifié. Le résumé ne présume pas la publication.
- Le refactor sans modification peut avoir `NOT_APPLICABLE_NO_CHANGES` uniquement
  après identité vérifiée des fichiers et observation de l'initialisation du hook
  sans événement edit/write. Une trace manquante, une tentative d'édition échouée
  ou un événement incomplet ne sont jamais comptés comme une exécution validée.

Les protections de périmètre, tests gelés et blocages critiques/élevés restent
inchangés. Le cycle TDD et les budgets par session restent inchangés ; la vérification
initiale de conformité peut nécessiter une session ECC en lecture seule supplémentaire.
Le budget de durée global est ajusté pour cette session.

Limites : les contrôles locaux simulent les décisions de l'IA. Ils ne prouvent pas
les verdicts d'un fournisseur réel. Aucun candidat du runner éphémère précédent
n'est disponible ; la reprise d'un candidat bloqué AVANT l'acceptation finale
n'est pas mise en œuvre ici (le mécanisme de récupération de publication existant
reste réservé aux candidats déjà qualifiés). Ne pas transformer un candidat
bloqué en candidat publiable par récupération. PILOT_ONLY maintenu.
