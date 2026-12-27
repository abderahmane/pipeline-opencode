# V2.29-C2 — Configuration centrale (candidat isolé)

Le fichier v2-central-config.example.json présente les valeurs par défaut de 14 modules. Tous sont désactivés par défaut dans cette interface; les API historiques restent inchangées.

```python
from pathlib import Path
from scripts.v2_ext_central_config import load
cfg = load(Path('v2-central-config.example.json'))
collector_config = cfg.module('measurement')
selector_config = cfg.module('selection')
```

Activer enabled à la racine puis dans chaque module concerné. La liste centrale models est propagée aux quatre modules de mesure, sélection et rapports; seuls les trois parcours existants acceptés par V2.20/V2.21 sont admissibles. active_model est null par défaut (le runner devra fournir son modèle courant avant d'activer la sélection); une seule chaîne autorisée, jamais une liste. Les listes de modèles locales sont refusées. Les provenances de mesure et sélection doivent correspondre si activées ensemble; la santé exige une sélection de même provenance, le tableau automatique doit accepter la provenance de la mesure active. Deux consommateurs Telegram simultanés sont refusés.

Les validateurs natifs sont réutilisés; trois adaptateurs historiques appliquent les budgets de leurs API et ne font rien si désactivés. Les clés inconnues, doublons JSON et contradictions sont refusés. Le SHA-256 canonique identifie la configuration, mais ne constitue ni signature ni autorisation. Ne pas placer de secret dans ce fichier, qui doit provenir d'un opérateur de confiance. Les chemins de stockage et secrets restent fournis séparément par le runner. Les limites de sécurité restent fixes.

Limites: pas de raccordement automatique au runner, de rechargement à chaud, de migration ni de garantie d'exclusivité hors de cette interface. Les budgets LIVE ne sont pas mutualisés avec le scan hors ligne. Le préflight V2.19 historique reste figé. Cumul V2.14 et V2 indisponibles; audit indépendant, contrôle V2.0–V2.14, Ruff/mypy/Docker/Python 3.12 et qualification LIVE restent nécessaires. Production bloquée.
