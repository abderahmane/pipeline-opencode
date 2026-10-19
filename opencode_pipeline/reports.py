"""Rapports et notes formatés du pipeline (lot 46).

Responsabilité unique extraite de `pipeline.py` (Partie C du lot 46 — une seule
responsabilité à la fois, sans changement de comportement) : TOUT le texte
présenté à l'humain — titre de MR, résumé des revues automatiques dans la
description de MR, rapports recopiés en notes de discussion, notes d'issue
(OOM, panne d'environnement, fichiers exclus) et liens d'issue.

Ce sont des fonctions pures de mise en forme : aucune décision (elles reçoivent
des verdicts déjà calculés), aucune écriture disque, aucun appel réseau. Les
notes de publication restent dans `publish_gate.py`, celles des tests modifiés
dans `autocorrect_guard.py` — seuls les formats encore dans `pipeline.py` ont
été déplacés ici. Les noms restent importables depuis `opencode_pipeline.pipeline`
(re-exports) : l'interface publique est inchangée.
"""
from __future__ import annotations

from .config import Config
from .ecc import EccOutcome

# Lot 33 : limite GitLab sur le titre d'une merge request. Les messages de commit
# ECC sont déjà bornés à 100 caractères ; la borne est surtout défensive.
_MAX_MR_TITLE = 255


def merge_request_title(
    commit_desc: str, conventional: bool, repo_name: str, branch_name: str, prefix: str,
) -> str:
    """Titre de la MR (lot 33) : le message de commit Conventional Commits généré
    par l'IA quand il existe — lisible, court, cohérent avec l'historique git du
    dépôt ; sinon le titre historique « Auto: {repo} - {branche} ». Sans ECC (ou
    sans message exploitable), le comportement est strictement celui d'avant.
    Le préfixe Draft éventuel s'applique aux deux formes, et la longueur reste
    sous la limite GitLab (255 caractères)."""
    candidate = commit_desc.strip() if conventional and commit_desc else ""
    base = candidate or f"Auto: {repo_name} - {branch_name}"
    title = f"{prefix}{base}"
    if len(title) > _MAX_MR_TITLE:
        title = title[:_MAX_MR_TITLE - 1] + "…"
    return title


def _issue_link(config: Config, iid: int) -> str:
    """Lien markdown vers l'issue source. La MR vit dans le dépôt ciblé alors que
    l'issue vit dans tasks_project : une référence « #N » pointerait vers l'issue
    N du DÉPÔT, souvent inexistante — l'URL complète est obligatoire."""
    return f"[#{iid}]({config.gitlab_base_url}/{config.tasks_project}/-/issues/{iid})"


def mr_review_summary_section(
    ecc: EccOutcome | None, secrets_note: str | None, matches: list[dict], config: Config,
) -> str | None:
    """Résumé des revues automatiques pour la DESCRIPTION de la MR (lot 33) : un
    verdict lisible d'un coup d'œil au moment du merge, les liens vers les issues
    sources, et le renvoi vers les notes de discussion pour le détail. None si
    rien n'a tourné : aucune section vide pour un pipeline sans ECC ni scan."""
    lines: list[str] = []
    if ecc is not None:
        if ecc.security_done:
            if ecc.security_verdict == "PASS":
                lines.append("- Revue de sécurité (ECC) : **PASS** ✅")
            elif ecc.security_verdict == "FAIL":
                # Une revue FAIL bloquante n'arrive jamais ici : aucun push, donc aucune MR.
                lines.append("- Revue de sécurité (ECC) : **FAIL** ⚠️ (revue informative, le push n'est pas bloqué)")
            else:
                lines.append("- Revue de sécurité (ECC) : exécutée, sans verdict exploitable — voir la note de discussion")
        if ecc.review_done:
            lines.append("- Relecture de code (ECC) : effectuée — rapport complet dans les notes de la MR")
    if secrets_note:
        lines.append("- Scan de secrets (gitleaks) : constats signalés — voir la note de discussion")
    if not lines:
        return None
    if matches:
        lines.insert(0, "Tâche(s) liée(s) : " + ", ".join(_issue_link(config, m["row_number"]) for m in matches))
    return "### 🛡️ Revues automatiques\n\n" + "\n".join(lines)


def _mr_review_notes(ecc: EccOutcome | None, secrets_note: str | None) -> list[str]:
    """Rapports complets à recopier en NOTES de discussion de la MR (lot 33) : les
    mêmes que ceux postés sur l'issue, là où le relecteur décide du merge."""
    notes = list(ecc.notes) if ecc is not None else []
    if secrets_note:
        notes.append(secrets_note)
    return notes


def _oom_issue_note(repo_name: str, cause: str) -> str:
    return (
        f"🧠 **Tests tués faute de mémoire** sur `{repo_name}` ({cause}) : rien n'a été poussé.\n\n"
        "L'auto-correction n'a pas été lancée : le code n'est probablement pas en cause. Augmente la "
        "mémoire du conteneur (`--memory`) ou réduis celle des tests (`NODE_OPTIONS`, `JAVA_TOOL_OPTIONS`, "
        "voir la section « Mémoire » du README), puis remets `status::todo`. Si la fuite vient du code "
        "lui-même, corrige-la à la main."
    )


def _env_failure_issue_note(repo_name: str, cause: str) -> str:
    """Lot 37 : note issue d'une panne d'environnement — pas d'auto-correction lancée."""
    return (
        f"🧩 **Panne d'environnement** sur `{repo_name}` : {cause}.\n\n"
        "Les tests n'ont pas pu s'exécuter et l'auto-correction n'a PAS été lancée : le code n'est pas en "
        "cause. Causes typiques : sandbox Chromium indisponible, registre npm inaccessible, disque plein, "
        "dépôt Maven inaccessible, ou paquet manquant (« Cannot find module 'paquet' », sans `./`) — un "
        "IMPORT RELATIF manquant (`./fichier`) serait lui un bug de code et aurait été confié à l'IA. "
        "Corrige l'environnement puis remets `status::todo`."
    )


def _excluded_files_list(excluded: list[str], limit: int = 20) -> str:
    lines = [f"- `{p}`" for p in excluded[:limit]]
    if len(excluded) > limit:
        lines.append(f"- … et {len(excluded) - limit} autre(s)")
    return "\n".join(lines)


def _excluded_files_note(repo_name: str, excluded: list[str], branch_name: str) -> str:
    return (
        f"⚠️ **Fichiers laissés hors du commit** sur `{repo_name}` (branche `{branch_name}`) : ils ressemblent "
        "à des artefacts de build ou à des secrets et ne sont pas couverts par le `.gitignore` du repo. "
        "Ils sont restés sur le disque, rien n'a été poussé pour eux.\n\n"
        f"{_excluded_files_list(excluded)}\n\nAjoute-les au `.gitignore` du repo."
    )


def _excluded_files_mr_section(excluded: list[str]) -> str:
    return (
        "### ⚠️ Fichiers laissés hors du commit\n\n"
        "Non couverts par le `.gitignore`, ils ressemblent à des artefacts de build ou à des secrets :\n\n"
        + _excluded_files_list(excluded)
    )
