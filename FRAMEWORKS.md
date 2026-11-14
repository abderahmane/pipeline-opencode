# Frameworks supplémentaires — OpenCode Pipeline

Le pipeline accepte désormais `php`, `dotnet`, `go`, `rust` et `ruby` dans `REPOS`
(anciennement `GITLAB_REPOS`). Les types déjà présents (`gradle`, `spring`,
`flutter`, `node`, `angular`, `python`, `docs`) ne changent pas.

| Type `REPOS` | Alias | Test exécuté par le pipeline | SDK requis dans l'agent |
|---|---|---|---|
| `php` | `laravel`, `symfony` | `php artisan test --no-ansi` si `artisan` ; sinon `php bin/phpunit`, `php vendor/bin/phpunit` ou `php vendor/bin/pest` | PHP, extensions du projet, dépendances Composer déjà installées |
| `dotnet` | `aspnet`, `aspnetcore`, `asp-net-core` | `dotnet test --no-restore --nologo` | SDK .NET compatible, restauration NuGet déjà effectuée |
| `go` | `gin`, `fiber`, `echo` | `go test ./...` (`GOPROXY=off`, `GOTOOLCHAIN=local`) | Go, modules déjà présents dans le cache |
| `rust` | `axum`, `actix`, `actix-web` | `cargo test --offline` (`--locked` si `Cargo.lock` existe) | Cargo, rustc, crates déjà présentes en cache |
| `ruby` | `rails`, `ruby-on-rails` | `bundle exec rails test` si `bin/rails` ; et `bundle exec rspec` si `spec/` existe | Ruby, Bundler, gems déjà installées |

Une absence de lanceur PHP ou Rails, une suite échouée ou une dépendance manquante
est une **erreur** : jamais un succès silencieux. L'environnement des commandes
est filtré par `untrusted_env()` puis par la politique des enfants du service agent, y compris hors Docker.

## Configuration

```dotenv
REPOS=api:laravel,back:symfony,service:aspnetcore,edge:gin,engine:axum,admin:rails
```

## Docker et connexion limitée

**Aucune image du projet n'installe automatiquement ces cinq toolchains.**
L'image `opencode-pipeline` par défaut ne contient pas tous ces SDK. Il faut
préparer une image agent dérivée, contenant **l'ensemble du runtime OpenCode
Pipeline** en plus des SDK nécessaires, avec un approvisionnement contrôlé.
Ne pas pointer l'overlay vers une simple image `golang`, `php`, `ruby` ou `.NET`
qui ne contiendrait pas `opencode_pipeline.agent_server` et OpenCode.

La surcouche facultative `docker-compose.frameworks.yml` sélectionne l'image
agent préalablement construite en local ; `pull_policy: never` interdit un
pull implicite. Exemple (hors ligne, après préparation de l'image) :

```bash
docker image inspect "$OPENCODE_FRAMEWORKS_AGENT_IMAGE"
docker compose -f docker-compose.egress.yml -f docker-compose.agent.yml -f docker-compose.frameworks.yml config --quiet
```

Ajouter cette surcouche **aux commandes Compose qui démarrent l'agent** ; elle
n'est pas activée par défaut, pour préserver Gradle/Flutter et les services
existants. `--check-config` vérifie la présence des SDK auprès de l'agent via
`/health`, et échoue si un SDK est absent. Les dépendances PHP, NuGet, Go,
Rust et Ruby doivent être préparées à l'avance dans l'image/cache ou le dépôt.
Les runners .NET/Go/Rust ne téléchargent rien à l'exécution des tests.

**Sécurité** : ne montez pas de secrets de registres dans les dépôts. Les SDK,
les caches et toute sortie réseau doivent rester soumis aux limites de l'agent
et au proxy Squid. Ce patch ne modifie pas la liste blanche Squid et n'ouvre
aucun domaine supplémentaire : si vous activez un gestionnaire de dépendances
hors de cette procédure, auditez ses domaines explicitement.

Les workflows CI GitHub Actions n'installent pas ces SDK automatiquement : leur
image doit être adaptée et validée avant une exécution réelle.
