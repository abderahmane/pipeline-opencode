#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 100, le test 127 du lot 97 devient hermétique).

Constat (échec réel, make test sur l'image de test) : le test
`test_service_127_nomme_le_path_de_lenfant` (lot 97) présumait « opencode
absent du PATH de l'environnement de test ». Faux sur l'image de test, qui
installe opencode dans /usr/local/bin — le lot 97 lui-même rend ce PATH
atteignable par l'enfant (c'est sa fonction). Le service trouvait donc le
VRAI binaire, le lançait (timeout 5 s côté service) pendant que le client du
test mourait à 3 s : TimeoutError, suite rouge (1 failed, 2620 passed) sur la
machine même que le lot 97 réparait — et sur TOUTE machine où opencode existe.

Prouve les 5 manques de l'état lot 99, en lisant l'arbre sondé (aucune
exécution de commande, aucun réseau, aucun sudo, aucun docker) :
  1. TEST-PATH — le test ne contrôle pas le PATH du service : l'absence
     d'opencode y est PRÉSUMÉE (aucun `monkeypatch.setenv("PATH"`) ; le
     scénario réel (opencode présent) est hors de son contrôle.
  2. TEST-NOMME — l'assertion ne vérifie que le marqueur « PATH de
     l'enfant » : le PATH exact nommé par le 127 n'est pas affirmé.
  3. TEST-DOC — le docstring du test ne nomme ni le lot 100 ni la raison
     d'herméticité (l'image de test installe opencode) : la prémisse fragile
     n'est documentée nulle part.
  4. LOTS — LOTS.md ne journalise pas le lot 100 (pas de ligne `| 100 |`).
  5. README — aucune section lot 100 : l'incident et sa leçon (un test qui
     présume l'ABSENCE d'un binaire que le projet installe lui-même) ne sont
     racontés nulle part.

Exécution : python3 scripts/repro_lot100_test_127_hermetique.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/5 défauts prouvés — attendu 5/5 AVANT correctif (état lot 99),
            0/5 APRÈS. Exit 1 tant qu'un défaut subsiste.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

TEST = "tests/test_lot97_message_agent_perdu.py"


def _defauts(racine: Path) -> list[str]:
    test = (racine / TEST).read_text(encoding="utf-8")
    lots = (racine / "LOTS.md").read_text(encoding="utf-8")
    readme = (racine / "GUIDE_COMPLET.md").read_text(encoding="utf-8")

    constats: list[str] = []

    # 1. TEST-PATH — le PATH du service est-il contrôlé par le test ?
    if 'monkeypatch.setenv("PATH"' not in test:
        constats.append(
            "TEST-PATH — le test présume l'absence d'opencode au lieu de la "
            "garantir : sur toute machine où le binaire existe (l'image de "
            "test l'installe), le service le trouve et le LANCE — réponse 5 s, "
            "client mort à 3 s (TimeoutError)"
        )

    # 2. TEST-NOMME — le PATH exact nommé par le 127 est-il affirmé ?
    if 'str(bin_vide) in body["stderr"]' not in test:
        constats.append(
            "TEST-NOMME — l'assertion vérifie le marqueur « PATH de "
            "l'enfant » mais jamais le PATH exact nommé : le contrat du lot 97 "
            "n'est pas vérifié à la lettre"
        )

    # 3. TEST-DOC — la prémisse et sa raison sont-elles documentées ?
    if "Lot 100" not in test:
        constats.append(
            "TEST-DOC — le docstring du test ne nomme ni le lot 100 ni "
            "l'herméticité : la prémisse fragile (opencode absent) n'est "
            "documentée nulle part"
        )

    # 4. LOTS — le lot 100 est-il journalisé ?
    if "| 100 |" not in lots:
        constats.append(
            "LOTS — LOTS.md ne journalise pas le lot 100 : l'incident make "
            "test (TimeoutError sur l'image) n'a pas de ligne de traçabilité"
        )

    # 5. README — la leçon est-elle racontée ?
    if "(lot 100)" not in readme:
        constats.append(
            "README — aucune section lot 100 : la leçon (un test qui présume "
            "l'ABSENCE d'un binaire que le projet installe lui-même) n'est "
            "racontée nulle part"
        )

    return constats


def main() -> int:
    arg = sys.argv[1] if len(sys.argv) > 1 else (
        os.environ.get("REPRO_ROOT") or Path(__file__).resolve().parent.parent
    )
    racine = Path(arg).resolve()
    if not (racine / "pyproject.toml").is_file():
        print(f"racine invalide (pyproject.toml absent) : {racine}", file=sys.stderr)
        return 2
    constats = _defauts(racine)
    if constats:
        print(f"{len(constats)}/5 défauts prouvés sur {racine} :")
        for c in constats:
            print(f"  - {c}")
        return 1
    print(f"0/5 défauts sur {racine} : test 127 hermétique complet "
          "(TEST-PATH, TEST-NOMME, TEST-DOC, LOTS, README)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
