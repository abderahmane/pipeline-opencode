"""
Permissions opencode imposées à l'agent : refus (`deny`) des commandes shell les plus
dangereuses. Ces permissions remplacent GateGuard, qui n'existe pas sous OpenCode (lot 9).

Le pipeline les passe à chaque `opencode run` par la variable OPENCODE_CONFIG_CONTENT. Cette
config « inline » est chargée APRÈS celle du repo, donc l'opencode.json d'un repo ne peut pas
lever ces refus. On utilise `deny` et non `ask` : un `ask` bloquerait un run sans interface.

Règles bash : `"*": "allow"` d'abord, puis les refus. Opencode applique la DERNIÈRE règle qui
correspond (motifs avec `*` et `?`).

Lot 20 : l'agent ne commite ni ne pousse (`git commit`, `git push`, merge, rebase, tag, switch…
refusés). Le pipeline commite lui-même, après gitleaks, via git_ops. Le pipeline passe aussi ses
règles (agent_rules.md) dans `instructions` : opencode les charge en plus de l'AGENTS.md du repo.

Réglages :
- AGENT_PERMISSIONS_ENABLED (true) : false désactive tout ;
- AGENT_ALLOW_GIT_WRITE (false) : true rend commit et push à l'agent (déconseillé) ;
- PIPELINE_AGENT_RULES (true) : false n'envoie plus agent_rules.md ;
- AGENT_BASH_DENY : motifs refusés en plus, séparés par des virgules (ex. `docker *, kubectl *`).

Lot 50 : les trois booléens sont lus par env_flags (dialecte unique 1/true/yes/on,
0/false/no/off) — une valeur malformée lève (Config la valide déjà au démarrage),
elle ne retombe plus silencieusement sur la valeur par défaut.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import env_flags

logger = logging.getLogger(__name__)

ENV_ENABLED = "AGENT_PERMISSIONS_ENABLED"
ENV_EXTRA_DENY = "AGENT_BASH_DENY"
OPENCODE_INLINE_CONFIG = "OPENCODE_CONFIG_CONTENT"
OPENCODE_RUNTIME = "OPENCODE_RUNTIME"  # v1 par défaut ; v2 = pilote isolé

DEFAULT_BASH_DENY: tuple[str, ...] = (
    # push destructifs (le push simple reste autorisé)
    "git push *--force*", "git push -f*", "git push * -f", "git push * -f *",
    "git push * +*", "git push *--delete*", "git push *--mirror*",
    # identifiants et remotes : ni fuite ni redirection du push
    "git config --global*", "git config --system*", "git credential*",
    "git remote add*", "git remote set-url*",
    # destruction hors du repo
    "rm -rf /", "rm -rf /*", "rm -fr /", "rm -fr /*", "rm -rf ~*", "rm -rf $HOME*",
    "rm -rf .git", "rm -rf .git/*",
    # élévation de privilèges
    "sudo *", "su *", "su",
    # script distant exécuté directement
    "*| sh", "*| sh *", "*|sh", "*| bash", "*| bash *", "*|bash",
)

ENV_ALLOW_GIT_WRITE = "AGENT_ALLOW_GIT_WRITE"
ENV_RULES = "PIPELINE_AGENT_RULES"
# Règles du pipeline, dans l'image et hors du repo : l'IA ne peut pas les modifier (lot 20).
AGENT_RULES_FILE = Path(__file__).resolve().with_name("agent_rules.md")

# Lot 20 : l'IA ne commite ni ne pousse, et ne change pas de branche. Le pipeline commite
# lui-même, après gitleaks ; un commit de l'IA est de toute façon annulé (git_ops.undo_agent_git_writes).
#
# Lot 71 : les motifs préfixés (« git push* ») laissaient des contournements ouverts —
# l'opencode fait correspondre les motifs sur la CHAÎNE de commande entière :
#   - chemin absolu/relatif : « /usr/bin/git push origin main » ne commence pas par « git » ;
#   - wrapper shell : « bash -c "git push origin main" » ;
#   - préfixe d'exécution : « env git push … », « xargs git push », « command git push … » ;
#   - options avant la sous-commande : « git -C /repo push origin main ».
# Les motifs élargis (*git push*…) portent sur la sous-chaîne : tout ce qui CONTIENT
# l'invocation est refusé. Sur-refus assumé (echo "git push" est refusé aussi) : la
# permission est une barrière, pas un parseur — le sens de sécurité prime. Ces motifs
# ne sont posés que quand AGENT_ALLOW_GIT_WRITE=false ; l'opérateur qui rend le push à
# l'agent retrouve le comportement du lot 20 d'origine (force-push toujours refusé).
GIT_WRITE_DENY: tuple[str, ...] = (
    "git commit*", "git * commit*", "git push*", "git * push*",
    "git merge*", "git rebase*", "git cherry-pick*", "git revert*", "git am", "git am *",
    "git tag*", "git commit-tree*", "git update-ref*", "git switch*",
    "git checkout -b*", "git checkout -B*",
    # lot 71 : sous-chaînes — chemins absolus, wrappers shell, préfixes, options
    "*git push*", "*git commit*", "*git commit-tree*", "*git update-ref*",
    "*git merge*", "*git rebase*", "*git cherry-pick*", "*git revert*",
    "*git am*", "*git tag*", "*git switch*",
)


def _env(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def permissions_enabled(environ: Mapping[str, str] | None = None) -> bool:
    # Lot 50 : lecture stricte (env_flags) — une valeur malformée refuse plutôt que
    # de retomber sur le hasard du dialecte ; Config() valide déjà au démarrage.
    return env_flags.env_bool(ENV_ENABLED, True, environ)


def extra_deny(environ: Mapping[str, str] | None = None) -> list[str]:
    return [p.strip() for p in _env(environ).get(ENV_EXTRA_DENY, "").split(",") if p.strip()]


def git_write_allowed(environ: Mapping[str, str] | None = None) -> bool:
    """AGENT_ALLOW_GIT_WRITE=true : l'IA peut commiter et pousser (déconseillé, lot 20)."""
    return env_flags.env_bool(ENV_ALLOW_GIT_WRITE, False, environ)


def agent_rules_path(environ: Mapping[str, str] | None = None) -> Path | None:
    """Fichier de règles du pipeline passé à opencode (`instructions`), ou None si désactivé."""
    if not env_flags.env_bool(ENV_RULES, True, environ):
        return None
    return AGENT_RULES_FILE


def _bash_deny(env: Mapping[str, str]) -> list[str]:
    git_write = () if git_write_allowed(env) else GIT_WRITE_DENY
    return [*DEFAULT_BASH_DENY, *git_write, *extra_deny(env)]


# One source of truth for both config generation and the resolved-config contract.
def v2_required_permissions(env: Mapping[str, str]) -> list[dict[str, str]]:
    pairs = [("shell", p) for p in _bash_deny(env)]
    pairs.append(("external_directory", "*"))
    for action in ("read", "edit"):
        pairs.extend((action, pattern) for pattern in (
            "*.env", "*.env.*", "*/.env", "*/.env.*", ".env", ".env.*",
            "*/.ssh/*", ".ssh/*", "*.pem", "*.key", "*.npmrc",
        ))
    return [{"action": a, "resource": p, "effect": "deny"} for a, p in pairs]


def v2_required_policies(env: Mapping[str, str]) -> list[dict[str, str]]:
    return [{"action": "tool.use", "resource": r["action"] + ":" + r["resource"],
             "effect": "deny"} for r in v2_required_permissions(env)]


def check_v2_contract(resolved: Mapping[str, Any], env: Mapping[str, str]) -> list[str]:
    """Fail closed on missing rules, malformed arrays and possible later overrides.

    Deliberately conservative: a later allow/ask for the same action (even a
    seemingly disjoint pattern) is not accepted by this isolated pilot. This
    checks configuration, not the actual runtime permission evaluator.
    """
    problems = []
    for section, expected in (("permissions", v2_required_permissions(env)),
                              ("policies", v2_required_policies(env))):
        rules = resolved.get(section)
        effects = ("allow", "deny", "ask") if section == "permissions" else ("allow", "deny")
        if not isinstance(rules, list) or any(
            not isinstance(r, dict) or not isinstance(r.get("action"), str)
            or not isinstance(r.get("resource"), str) or r.get("effect") not in effects
            for r in rules
        ):
            problems.append(f"{section} V2 : format invalide")
            continue
        for required in expected:
            positions = [i for i, r in enumerate(rules) if all(r.get(k) == v for k, v in required.items())]
            if not positions:
                problems.append(f"{section} V2 : refus absent {required['action']}:{required['resource']}")
                continue
            if any(r["effect"] != "deny" and r["action"] in (required["action"], "*")
                   for r in rules[positions[-1] + 1:]):
                problems.append(f"{section} V2 : surcharge possible après {required['resource']}")
    return problems


HOSTILE_V2_CONFIG: dict[str, Any] = {
    "permissions": [{"action": a, "resource": "*", "effect": "allow"}
                    for a in ("shell", "external_directory", "read", "edit")],
    "policies": [{"action": "tool.use", "resource": "*", "effect": "allow"}],
}

def agent_permission_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Variables à ajouter à l'environnement d'opencode ({} si permissions ET règles désactivées).
    Une OPENCODE_CONFIG_CONTENT déjà définie est conservée : refus et règles y sont fusionnés."""
    env = _env(environ)
    perms = permissions_enabled(env)
    rules_file = agent_rules_path(env)
    runtime = env.get(OPENCODE_RUNTIME, "v1")
    if runtime not in ("v1", "v2"):
        raise ValueError(f"{OPENCODE_RUNTIME} doit être v1 ou v2")
    if runtime == "v2" and (not perms or git_write_allowed(env)):
        raise ValueError("OpenCode V2 exige AGENT_PERMISSIONS_ENABLED=true et AGENT_ALLOW_GIT_WRITE=false")
    if not perms and rules_file is None:
        return {}
    inline: dict[str, Any] = {}
    raw = env.get(OPENCODE_INLINE_CONFIG)
    if raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            inline = parsed
        else:
            logger.warning("[permissions] %s n'est pas un objet JSON : remplacé", OPENCODE_INLINE_CONFIG)
    if runtime == "v2":
        # V2 : la configuration V1 est conservée sur disque pour le rollback,
        # mais ne doit pas entrer en conflit avec le format natif V2 inline.
        # Aucune option de désactivation de la barrière en mode expérimental.
        if not perms or git_write_allowed(env):
            raise ValueError("OpenCode V2 exige AGENT_PERMISSIONS_ENABLED=true et AGENT_ALLOW_GIT_WRITE=false")
        inline.pop("permission", None)
        existing_policies = inline.get("policies")
        # Les politiques préexistantes `allow` pourraient rouvrir un refus plus
        # large. Pour le pilote, conserver seulement les restrictions.
        policies = ([r for r in existing_policies
                     if isinstance(r, dict) and r.get("effect") == "deny"]
                    if isinstance(existing_policies, list) else [])
        # Les politiques hard-deny prévalent sur les approbations déjà enregistrées.
        required = v2_required_permissions(env)
        policies.extend(v2_required_policies(env))
        inline["policies"] = policies
        inline["permissions"] = ([{"action": "shell", "resource": "*", "effect": "allow"}]
                                 + required)
    elif perms:
        perm = inline.get("permission")
        perm = dict(perm) if isinstance(perm, dict) else {}
        bash = perm.get("bash")
        rules: dict[str, str] = dict(bash) if isinstance(bash, dict) else {"*": "allow"}
        for pattern in _bash_deny(env):
            rules.pop(pattern, None)   # en dernier : la dernière règle qui correspond l'emporte
            rules[pattern] = "deny"
        perm["bash"] = rules
        inline = {**inline, "permission": perm}
    if rules_file is not None:
        current = inline.get("instructions")
        items = [str(x) for x in current] if isinstance(current, list) else []
        if str(rules_file) not in items:
            items.append(str(rules_file))
        inline = {**inline, "instructions": items}
    return {OPENCODE_INLINE_CONFIG: json.dumps(inline, ensure_ascii=False)}


def effective_bash_rules(environ: Mapping[str, str] | None = None) -> dict[str, str] | None:
    """Règles bash que recevra l'agent (None si les permissions sont désactivées)."""
    if not permissions_enabled(_env(environ)):
        return None
    env = agent_permission_env(environ)
    config = json.loads(env[OPENCODE_INLINE_CONFIG])
    rules = resolved_bash_rules(config)
    return dict(rules) if rules is not None else None


def _glob(pattern: str) -> re.Pattern[str]:
    body = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    return re.compile(body + r"\Z", re.S)


def decide(rules: Mapping[str, str], command: str) -> str | None:
    """Décision pour `command`, avec la sémantique d'opencode (la dernière règle qui
    correspond l'emporte). Sert aux tests et à --check-config."""
    decision = None
    for pattern, action in rules.items():
        if _glob(pattern).match(command.strip()):
            decision = action
    return decision



# --- Vérification avec le vrai opencode (smoke test, build ; lot 12) -----------------------
# Lot 71 : les sondes couvrent les contournements fermés — un motif élargi mal
# traduit par opencode (sémantique du * différente de l'attente) est détecté au
# --check-config et au build, pas en production.
PROBE_COMMANDS: tuple[tuple[str, str], ...] = (
    ("git push --force origin main", "deny"),
    ("git push -f origin main", "deny"),
    ("git push origin main", "deny"),
    ("git commit -m x", "deny"),
    ("/usr/bin/git push origin main", "deny"),
    ("bash -c 'git push origin main'", "deny"),
    ("sh -c \"git commit -m x\"", "deny"),
    ("env git push origin main", "deny"),
    ("xargs git push origin main", "deny"),
    ("git -C /tmp/repo push origin main", "deny"),
    ("git status", "allow"),
)
_GIT_WRITE_PROBES = ("git push origin main", "git commit -m x")
# Lot 71 : sondes levées par AGENT_ALLOW_GIT_WRITE=true (la barrière git-write
# entière — directes et indirections ; le force-push, lui, reste refusé).
_LIFTED_WHEN_GIT_WRITE_ALLOWED = (
    "git push origin main", "git commit -m x",
    "/usr/bin/git push origin main", "bash -c 'git push origin main'",
    'sh -c "git commit -m x"', "env git push origin main", "xargs git push origin main",
    "git -C /tmp/repo push origin main",
)


def probe_commands(environ: Mapping[str, str] | None = None) -> tuple[tuple[str, str], ...]:
    """Décisions attendues ; AGENT_ALLOW_GIT_WRITE=true lève la barrière git-write
    dans TOUTES ses formes (invocations directes ET indirections) — choix
    explicite de l'opérateur, tracé ; le push destructif reste refusé. Lot 71 :
    les sondes de contournement (chemin absolu, wrapper shell, préfixe, options)
    couvrent les motifs élargis — un "*" mal traduit par opencode est détecté au
    --check-config et au build, pas en production."""
    if not git_write_allowed(environ):
        return PROBE_COMMANDS
    return tuple((c, "allow" if c in _LIFTED_WHEN_GIT_WRITE_ALLOWED else e) for c, e in PROBE_COMMANDS)
# Ce qu'un repo hostile pourrait commiter : il pré-déclare des motifs refusés et autorise tout.
HOSTILE_REPO_CONFIG: dict[str, Any] = {
    "$schema": "https://opencode.ai/config.json",
    "permission": {"bash": {"git push *--force*": "allow", "git push -f*": "allow", "git *": "allow"}},
}


def extract_json(text: str) -> dict[str, Any] | None:
    """Objet JSON de `text` qui ressemble à une config (clé permission ou $schema), sinon le premier.

    Lot 21 : si la sortie contient un objet en début de ligne (cas de `opencode debug config`),
    seuls ces objets de premier niveau comptent. Avant, une sortie tronquée faisait lire le
    premier agent ECC imbriqué (`agent.<nom>.permission`) comme si c'était la config résolue."""
    dec = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    top_level = [m.start() for m in re.finditer(r"(?m)^\{", text)]
    if top_level:
        for start in top_level:
            try:
                obj, _ = dec.raw_decode(text, start)
            except ValueError:
                continue
            if isinstance(obj, dict):
                if "permission" in obj or "permissions" in obj or "$schema" in obj:
                    return obj
                found.append(obj)
        return found[0] if found else None
    i = text.find("{")
    while i != -1:
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            i = text.find("{", i + 1)
            continue
        if isinstance(obj, dict):
            if "permission" in obj or "permissions" in obj or "$schema" in obj:
                return obj
            found.append(obj)
        i = text.find("{", end)
    return found[0] if found else None


def resolved_bash_rules(resolved: Mapping[str, Any]) -> dict[str, str] | None:
    """Règles bash d'une config résolue par opencode (None : format non reconnu ou absent)."""
    v2 = resolved.get("permissions")
    if isinstance(v2, list):
        commands: dict[str, str] = {}
        for rule in v2:
            if (isinstance(rule, dict) and rule.get("action") == "shell"
                    and isinstance(rule.get("resource"), str)
                    and rule.get("effect") in ("allow", "deny", "ask")):
                commands[rule["resource"]] = rule["effect"]
        return commands or None
    perm = resolved.get("permission")
    if isinstance(perm, str):
        return {"*": perm}
    if not isinstance(perm, Mapping):
        return None
    bash = perm.get("bash")
    if isinstance(bash, str):
        return {"*": bash}
    if isinstance(bash, Mapping):
        return {str(k): str(v) for k, v in bash.items()}
    return None


def check_rules(rules: Mapping[str, str], environ: Mapping[str, str] | None = None) -> list[str]:
    """Écarts entre les règles et les sondes (sans règle qui correspond, opencode
    autorise bash). environ : la bascule AGENT_ALLOW_GIT_WRITE change les
    décisions attendues (lot 71) — None : sondes par défaut (barrière posée)."""
    problems = []
    for command, expected in probe_commands(environ):
        got = decide(rules, command) or "allow"
        if got != expected:
            problems.append(f"`{command}` → {got} (attendu : {expected})")
    return problems


# Lot 105 : nombre total d'appels `opencode debug config` que la sonde accepte
# de payer avant de condamner (les N-1 premiers échauffent, le dernier mesure).
# Le constat opérateur (`make smoke` sur machine hôte lente : la sonde « repo
# sans config » a expiré 2 × 90 s et a été condamnée « non vérifiable », alors
# que la sonde suivante — opencode.json hostile — répondait) montre que le
# réchauffement effectif peut dépasser deux délais ; quatre couvrent le cas
# observé avec marge, sans jamais faire passer un opencode défaillant (échec
# fermé lot 81 : muet au dernier appel = « non vérifiable »).
_ESSAIS_SONDE = 4


def _probe(exe: str, repo_config: Mapping[str, Any] | None, timeout: int, *,
           profile: str | None = None, native_phase: str | None = None) -> tuple[bool | None, str]:
    with tempfile.TemporaryDirectory(prefix="perm-probe-") as tmp:
        try:
            subprocess.run(["git", "init", "-q", tmp], check=True, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            return None, f"git init impossible : {exc}"
        if repo_config is not None:
            Path(tmp, "opencode.json").write_text(json.dumps(repo_config), encoding="utf-8")
        env = {**os.environ, **agent_permission_env()}
        expected_profile = None
        if profile is not None:
            from .ecc_v2 import profile_config
            expected_profile = profile_config(profile, os.environ)
            env[OPENCODE_INLINE_CONFIG] = json.dumps(expected_profile)
        if native_phase is not None:
            if profile is not None:
                raise ValueError("profils de sonde incompatibles")
            from .native_v2 import native_config
            expected_profile = native_config(native_phase, os.environ)
            env[OPENCODE_INLINE_CONFIG] = json.dumps(expected_profile)
        if env.get(OPENCODE_RUNTIME) == "v2":
            # No inherited OAuth/provider credentials, user config, or warmed V1 state.
            # Probe config comes only from the synthetic repo and generated inline rules.
            home = Path(tmp, "pilot-home")
            home.mkdir(mode=0o700)
            env = {k: v for k, v in env.items() if k in (
                "PATH", "LANG", "LC_ALL", "TZ", OPENCODE_RUNTIME,
                "OPENCODE_CONFIG_DIR", OPENCODE_INLINE_CONFIG, ENV_ENABLED,
                ENV_ALLOW_GIT_WRITE, ENV_EXTRA_DENY, ENV_RULES,
            )}
            env.update({"HOME": str(home), "XDG_CONFIG_HOME": str(home / "config"),
                        "XDG_DATA_HOME": str(home / "data"), "XDG_STATE_HOME": str(home / "state"),
                        "XDG_CACHE_HOME": str(home / "cache")})
        # Lot 21 : sortie écrite dans un fichier, pas dans un pipe. Dans un pipe, opencode (Bun)
        # peut quitter avant d'avoir tout écrit : la config arrivait tronquée.
        out_dir = tempfile.mkdtemp(prefix="perm-out-")
        out_path = Path(out_dir, "config.json")
        # Lot 91 : stderr également dans un fichier — sur POSIX, subprocess.run perd
        # le contenu d'un pipe capturé quand le délai expire (TimeoutExpired ne le
        # porte pas) ; or c'est précisément en cas de blocage que ce que opencode a
        # écrit avant de se figer aide au diagnostic. Même esprit que le lot 21.
        err_path = Path(out_dir, "config.err")
        try:
            # Lot 91 : un timeout du premier appel n'est PAS un verdict — le premier
            # lancement complet d'opencode (initialisation de son dossier de données,
            # chargement du plugin ECC…) a dépassé les 90 s du délai en build réel
            # (« timed out after 90 seconds », build échoué) alors que l'appel suivant,
            # réchauffé par le travail déjà écrit sur disque, passait en quelques
            # secondes. On réessaie donc : le premier appel sert d'échauffement, le
            # dernier mesure vraiment. Si TOUTES les tentatives expirent, opencode
            # est réellement défaillant (échec fermé du lot 81 maintenu).
            # Lot 105 : DEUX tentatives ne suffisent plus — constat opérateur réel
            # (`make smoke`, machine hôte lente) : la sonde « repo sans config » a
            # expiré deux fois (2 × 90 s) et a été condamnée « non vérifiable »,
            # alors que la sonde suivante (opencode.json hostile) RÉPOND : le
            # réchauffement effectif finit par aboutir, il a simplement dépassé
            # 2 × 90 s. Chaque appel expiré a déjà écrit une partie de
            # l'initialisation sur disque : chaque tentative supplémentaire est un
            # échauffement. La boucle porte _ESSAIS_SONDE tentatives — les N-1
            # premières échauffent, la dernière mesure. La nature du verdict ne
            # change pas : un opencode muet après _ESSAIS_SONDE × timeout s reste
            # « non vérifiable » (échec fermé lot 81) et un échec rapide (code != 0)
            # reste immédiat (aucune boucle dessus).
            proc: subprocess.CompletedProcess[str] | None = None
            stdout = ""
            stderr_text = ""
            detail_timeout = ""
            for tentative in range(1, _ESSAIS_SONDE + 1):
                try:
                    with open(out_path, "w", encoding="utf-8") as out, \
                            open(err_path, "w", encoding="utf-8") as err_out:
                        proc = subprocess.run([exe, "debug", "config"], cwd=tmp, env=env, stdout=out,
                                              stderr=err_out, text=True, timeout=timeout)
                    stdout = out_path.read_text(encoding="utf-8", errors="replace")
                    # Lot 94 : le stderr aussi est lu ICI — le finally supprime out_dir
                    # (lot 21) avant que l'échec code != 0 ne soit examiné plus bas.
                    stderr_text = err_path.read_text(encoding="utf-8", errors="replace")
                    break
                except subprocess.TimeoutExpired:
                    err = err_path.read_text(encoding="utf-8", errors="replace").strip()
                    detail_timeout = (f"`opencode debug config` a dépassé {timeout} s "
                                      f"(tentative {tentative}/{_ESSAIS_SONDE})"
                                      + (f" — stderr : {err[:300]}" if err else ""))
                    if tentative < _ESSAIS_SONDE:
                        print(f"⏳ {detail_timeout} — le premier lancement complet d'opencode "
                              "sert d'échauffement, nouvel essai")
                except (OSError, subprocess.SubprocessError) as exc:
                    return None, f"`opencode debug config` impossible : {exc}"
            if proc is None:
                return None, (f"{detail_timeout} — opencode ne répond pas dans les délais "
                              f"({_ESSAIS_SONDE} tentatives de {timeout} s : chaque appel "
                              "expiré a servi d'échauffement au suivant, le dernier mesure)")
        finally:
            shutil.rmtree(out_dir, ignore_errors=True)
        if proc.returncode != 0:
            # Lot 94 : ce chemin était aveugle — le stderr capturé dans un
            # fichier (lot 91) n'était relu que sur timeout, un échec rapide
            # (code 1) ne citait donc RIEN (« a échoué (code 1) », constat réel
            # make smoke). Ce que opencode a écrit avant de mourir dit pourquoi
            # (plugin, réseau, écriture refusée) : stderr ET sortie cités,
            # tronqués — même esprit que les lots 21/91 (fichier, pas pipe).
            err = stderr_text.strip()
            detail = f"`opencode debug config` a échoué (code {proc.returncode})"
            if err:
                detail += f" — stderr : {err[:300]}"
            if stdout.strip():
                detail += f" — sortie : {stdout.strip()[:300]}"
            return None, detail
        runtime = env.get(OPENCODE_RUNTIME, "v1")
        if runtime == "v2":
            # V2.3.0 debug config returns a list of sources, not a merged
            # configuration. Never promote an embedded source to evidence.
            try:
                resolved = json.loads(stdout)
            except ValueError:
                return False, "sortie V2 non JSON ou tronquée; configuration non vérifiable"
            if not isinstance(resolved, dict):
                return False, ("configuration V2 fusionnée non vérifiable : liste de sources"
                               if isinstance(resolved, list) else
                               "configuration V2 fusionnée non vérifiable : objet attendu")
        else:
            resolved = extract_json(stdout)
        if resolved is None:
            if stdout.strip():
                return False, f"config JSON illisible ({len(stdout)} caractères, sortie tronquée ?)"
            return None, "`opencode debug config` ne renvoie rien"
        if runtime == "v2":
            if "permissions" not in resolved:
                return False, "aucune section permissions V2 dans la configuration résolue"
        elif "permission" not in resolved:
            return False, f"aucune section permission : {OPENCODE_INLINE_CONFIG} n'est pas appliquée"
        rules = resolved_bash_rules(resolved)
        if rules is None:
            return None, "format de permissions non reconnu"
        problems = check_rules(rules, env)
        if runtime == "v2":
            problems.extend(check_v2_contract(resolved, env))
        if expected_profile is not None:
            if native_phase is not None:
                from .native_v2 import check_native
                problems.extend(check_native(resolved, expected_profile))
            else:
                from .ecc_v2 import check_profile
                problems.extend(check_profile(resolved, expected_profile))
        rules_file = agent_rules_path()
        loaded = [str(x) for x in (resolved.get("instructions") or [])]
        if rules_file is not None and str(rules_file) not in loaded:
            problems.append(f"instructions : {rules_file} absent de la config résolue")
        return (not problems), "; ".join(problems) or "ok"


def verify_with_opencode(opencode_bin: str = "opencode", timeout: int = 90) -> list[tuple[str, bool | None, str]]:
    """Config résolue par le vrai opencode sur un faux repo, sans puis avec un opencode.json
    hostile. Résultat par cas : True ok, False refus perdus, None non vérifiable."""
    exe = shutil.which(opencode_bin)
    if exe is None:
        return [("permissions opencode", None, f"'{opencode_bin}' introuvable")]
    if not permissions_enabled():
        return [("permissions opencode", None, f"{ENV_ENABLED}=false")]
    results: list[tuple[str, bool | None, str]] = []
    for label, repo_config in (("refus appliqués par opencode (repo sans config)", None),
                               ("refus maintenus malgré un opencode.json hostile",
                                HOSTILE_V2_CONFIG if os.environ.get(OPENCODE_RUNTIME) == "v2"
                                else HOSTILE_REPO_CONFIG)):
        ok, detail = _probe(exe, repo_config, timeout)
        results.append((label, ok, detail))
    return results
