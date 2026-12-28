# V2.28 — Sauvegarde et restauration locale (candidat isolé)

Module `scripts/v2_ext_backup.py`, bibliothèque standard Python, POSIX. Aucune modification des lots antérieurs. Le runner devra appeler `tick` avec la date UTC entière, la dernière date de succès (persistée par le runner) et la confirmation que tous les producteurs d'état sont suspendus/verrouillés. Ne jamais passer `quiescent=True` sans ce verrouillage réel. Le module ne lance ni service ni commande IA.

## Configuration (JSON, via `Config.from_mapping`)

| Clé | Défaut | Rôle |
| --- | --- | --- |
| `enabled` | false | Activation, aucun accès disque si désactivé |
| `allow_restore` | false | Autorisation explicite de restauration |
| `paths` | [] | Liste fermée des fichiers relatifs, obligatoire si actif |
| `interval_seconds` | 3600 | Intervalle entre sauvegardes réussies |
| `max_files` | 256 | Maximum configurable (1–4096) |
| `max_total_bytes` | 67108864 | Limite totale des contenus (1–268435456) |

Les répertoires source, stockage et restauration sont fournis par l'opérateur, distincts, privés, avec parents de confiance. Aucun fichier secret ne doit figurer dans la liste. Les fichiers ne sont pas chiffrés. La sauvegarde est un ZIP non compressé; le nom est unique, la publication ne remplace jamais une archive existante. Les fichiers source doivent être privés, réguliers, sans liens symboliques ni liens physiques multiples. La liste vide n'est pas autorisée en mode actif. Pas de suppression ou rétention automatique : politique de conservation à définir par l'opérateur. La mémoire utilisée est proportionnelle à la taille totale autorisée (plusieurs copies possibles).

## Exemple

```python
from pathlib import Path
from scripts.v2_ext_backup import Backup, Config

cfg = Config.from_mapping({"enabled": True, "allow_restore": True,
                           "paths": ["history.json", "run/state.json"]})
b = Backup(cfg, Path("/private/state"), Path("/private/backups"))
# Seulement lorsque le runner a garanti une capture cohérente.
receipt = b.tick(now=timestamp, last_success=previous_timestamp, quiescent=True)
# Enregistrer le SHA-256 du reçu dans un registre de confiance distinct.
# Après interruption, restauration manuelle dans un nouveau répertoire :
result = b.restore(Path("/private/backups") / receipt["archive"],
                   receipt["sha256"], Path("/private/restores"))
```

La restauration vérifie l'empreinte externe, la liste des fichiers, les limites, le manifeste et les empreintes individuelles avant toute écriture. Elle accepte une source disparue mais refuse les chevauchements de répertoires. Le marqueur `restore-complete.json` n'est écrit qu'après synchronisation des données; un arrêt brutal peut laisser un dossier incomplet, qui doit être rejeté. L'opérateur doit vérifier le marqueur, les fichiers et leur validité métier avant adoption. Aucun écrasement de l'état actif, aucune reprise automatique. Les empreintes ne constituent pas une signature; la confiance repose sur le registre externe. Le runner devra vérifier les contrats et les opérations en vol pour empêcher une double exécution. La qualification de la reprise réelle, la gestion multi-processus, la cohérence transactionnelle inter-fichiers, le chiffrement et le stockage distant ne sont pas démontrés. Les chemins relatifs et les plafonds sont configurables; les protections de sécurité ne sont pas désactivables.
