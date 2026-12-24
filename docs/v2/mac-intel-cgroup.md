# Docker sur macOS Intel : réglage cgroup

Le mode V2 par défaut conserve son exigence Linux AMD64 (Python >= 3.11).
Sur un Mac Intel (`uname -m` = `x86_64`), démarrer Docker Desktop, puis :

```sh
uname -m
docker info --format '{{.OSType}}/{{.Architecture}}/{{.CgroupVersion}}'
make cgroup-check PIPELINE_CGROUP_REQUIRED=false
make build PIPELINE_CGROUP_REQUIRED=false
make smoke-v2 PIPELINE_CGROUP_REQUIRED=false
make v2-status PIPELINE_CGROUP_REQUIRED=false
```

Le réglage peut aussi être exporté dans le shell : `export PIPELINE_CGROUP_REQUIRED=false`.
Il n'est pas nécessaire de modifier les fichiers versionnés. Le mode est
désactivé par défaut. Les commandes d'installation V2 lisent l'environnement,
pas un fichier .env implicite. En cas de changement de code suivi par Git,
le build depuis les sources exige au préalable un commit propre.

Sur macOS, ce réglage déroge seulement au contrôle du type d'hôte de
l'installateur hors ligne. Le démon Docker doit toujours utiliser Linux
AMD64 et cgroup v2 (le résultat attendu de docker info est
`linux/x86_64/2` ou `linux/amd64/2`). Les limites et le durcissement Docker
ne sont pas modifiés. Le résultat `DOCKER_CGROUP_V2_AVAILABLE` vérifie
l'annonce du démon, pas un confinement d'une tâche ni la délégation hôte.
Il ne qualifie ni le parcours GitLab LIVE ni la publication.

Sur Linux, le contrôle de délégation V1 reste disponible avec
`make RUNTIME=v1 cgroup-setup`, `PIPELINE_CGROUP_ROOT`,
`CGROUP_DELEGUE` et `CGROUP_PARENT`. Les réglages V1 historiques, notamment
`PIPELINE_CGROUP_KILL`, ne sont pas modifiés. La qualification complète
V2 de la preuve cgroup demeure une opération Linux avec un sous-arbre frais,
dédié et préprovisionné : voir `python3 -m scripts.v2_qualify --help`,
option `--cgroup-parent`. Ne pas monter la racine cgroup globale dans
un conteneur ni désactiver son durcissement pour imiter cette preuve sur Mac.

Les workflows LIVE GitLab existants ne changent pas et ne sont pas
qualifiés par ces commandes d'installation.
