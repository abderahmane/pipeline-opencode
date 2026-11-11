"""Consignes communes à tous les prompts IA du pipeline.

Les agents tournent avec le dépôt comme répertoire courant. Sans consigne explicite, certains
modèles lisent `/src/...` ou `/data/...` (chemins absolus hors dépôt) : l'accès est refusé et ils
réclament une autorisation. Une seule constante, injectée partout, évite que les prompts divergent.
"""
from __future__ import annotations

PATH_RULE = (
    "Le répertoire de travail courant est la RACINE du dépôt. Pour lire ou désigner un fichier, utilise toujours "
    "un chemin RELATIF à cette racine, sans slash initial : par exemple `src/app/main.py`. "
    "N'utilise JAMAIS `/src/...`, `/data/...` ni un chemin absolu : ces chemins désignent des "
    "emplacements hors du dépôt et leur accès sera refusé. Ne demande pas d'autorisation pour "
    "accéder à un répertoire externe."
)
