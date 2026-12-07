# R10 — livraison de développement (candidat incomplet)

Base : R9 propre. L'export Git utilisateur diffère uniquement par deux fichiers
vides à la racine (`--out` et `--authorize-synthetic`), à retirer avant application.
Les modules de production V1 restent identiques.

## Périmètre livré

- Dockerfile agent minimal et préparation du binaire local, construction hors réseau
  à partir de bases locales ; verrou des images agent, helper, test et gateway.
- Profil d'édition sans shell, transport Docker borné, volume avec quota et keeper,
  journal des transitions, vérification des modes et application contrôlée.
- Scan des couches et revue Q1 par empreinte exacte ; aucune exemption préremplie.
- Passerelle synthétique, lecture indépendante des sessions, runner restreint au
  dépôt fictif, tests isolés et scénario RED/AMBER/GREEN avec commit local.
- Sondes de frontière et de quota, inventaire statique V1, nettoyage terminal,
  Compose synthétique et point d'entrée `scripts.v2_validate` G0–G4.

## Limites de développement (distinctes de la qualification)

- `main_v2.py` est un pilote indépendant sur un dépôt jetable, et non la boucle
  historique du pipeline réinjectée selon WP-R10-1. Ni tâche réelle, ni MR, ni
  fournisseur réel, ni étape deps autorisée ne sont raccordés. Le test isolé est
  limité au scénario sans dépendances fourni.
- La matrice native complète des rôles, le contrôle négatif B0 intégré, les
  courses temporelles et les preuves I1 exhaustives restent à intégrer. G3 indique
  MISSING et bloque la campagne complète ; G4 sélectionné séparément n'est qu'un
  diagnostic synthétique, jamais une qualification globale.
- La reprise opérationnelle complète après crash, notamment le démontage du
  tmpfs et la réexécution idempotente de l'export, n'est pas livrée. La distinction
  exhaustive des codes de sortie de WP-R10-1 (dont quota 126) reste incomplète.
- Cache par porte, non par cellule. L'empreinte du binaire est comparée au manifeste
  de l'image existante ; l'intégrité du tarball npm original n'est pas revalidée.
- Le build exige des bases locales épinglées compatibles (Alpine et helper Python
  avec requests). Aucune disponibilité locale de ces bases n'est présumée.

## Qualification reportée

Aucune construction Docker, exécution réelle OpenCode, campagne G0–G4, utilisation
IA payante ou promotion n'a été effectuée dans cette livraison. Le scanner de
l'image minimale n'a pas été exécuté. Le comportement Docker du keeper, les
bibliothèques du binaire, le quota et le lecteur de sessions restent à observer.
Ruff/mypy et la suite exhaustive restent à exécuter à la qualification.
Ne pas utiliser pour la production. PILOT_ONLY et fail-closed restent obligatoires.

> Mise à jour : voir `R10-finalization.md` pour les développements R10.1.
