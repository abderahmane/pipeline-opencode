"""Backend VM local : contrôleur Linux distant uniquement via SSH loopback.

Le dépôt, le runtime verrouillé et les secrets sont préparés dans la VM.
Aucun transfert de secrets, aucun démarrage de VM ni retry LIVE implicite.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
HOST_ENV = ('PATH', 'HOME', 'USER', 'LOGNAME', 'LANG', 'LC_ALL', 'TMPDIR',
            'SSH_AUTH_SOCK', 'USERPROFILE', 'SYSTEMROOT', 'WINDIR')
# Le serveur reçoit une commande constante. Les chemins/arguments opérateur
# sont sérialisés en données Python sur stdin, jamais interpolés dans un shell.
BOOTSTRAP = r'''
import fcntl
import json
import os
import platform
import re
import stat
import subprocess
import sys
from pathlib import Path

def refuse(reason):
    print(json.dumps({"status":"BLOCKED","reason":reason,"provider_called":False,
                      "published":False,"production_ready":False}), flush=True)
    raise SystemExit(1)

if sys.platform != "linux" or platform.machine() not in ("x86_64", "amd64"):
    refuse("vm-linux-amd64-required")
if os.geteuid() == 0:
    refuse("vm-non-root-user-required")
if not re.fullmatch(r"[1-9][0-9]{0,9}", payload["issue"]):
    refuse("invalid-issue-number")
if (payload["dry_run"] not in ("true","false") or payload["publish"] not in ("true","false")
        or (payload["dry_run"] == "true" and payload["publish"] == "true")):
    refuse("invalid-dispatch-mode")
repo = Path(payload["repo"])
if not repo.is_absolute() or not repo.is_dir():
    refuse("vm-checkout-missing")
repo = repo.resolve()
env = {k: os.environ[k] for k in ("PATH","HOME","LANG","LC_ALL","TMPDIR") if k in os.environ}
git_env = dict(env, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
               GIT_CONFIG_SYSTEM="/dev/null", GIT_NO_REPLACE_OBJECTS="1")
def git(*args):
    try:
        r = subprocess.run(["git","-C",str(repo),*args], env=git_env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        refuse("vm-git-unavailable")
    if r.returncode:
        refuse("vm-git-unavailable")
    return r.stdout.strip()
if Path(git("rev-parse","--show-toplevel")).resolve() != repo:
    refuse("vm-checkout-root-mismatch")
if git("rev-parse","HEAD") != payload["commit"]:
    refuse("vm-checkout-commit-mismatch")
if git("status","--porcelain","--untracked-files=all"):
    refuse("vm-checkout-dirty")
python = Path(payload["python"]) if payload["python"] else Path.home()/".venvs/opencode-v2/bin/python"
if not python.is_absolute() or not python.is_file() or not os.access(python, os.X_OK):
    refuse("vm-python-unavailable")
# Ne pas résoudre le lien du binaire : Python doit conserver son venv.
if python.parent.resolve().is_relative_to(repo):
    refuse("vm-venv-must-be-outside-checkout")
config = Path(payload["env_file"]) if payload["env_file"] else repo/".env"
if not config.is_absolute():
    config = repo/config
if not config.is_file():
    refuse("vm-env-file-missing")
# Les secrets sont lus par le lanceur natif depuis le fichier VM seulement.
# Un fichier opérateur doit rester privé et hors de Git.
if config.stat().st_mode & 0o077:
    refuse("vm-env-file-not-private")
try:
    config_rel = config.resolve().relative_to(repo)
except ValueError:
    pass
else:
    tracked = git("ls-files","--",str(config_rel))
    if tracked:
        refuse("vm-env-file-tracked")
# Un seul lancement VM via ce backend (Compose partage des ressources).
# Le verrou est extérieur au dépôt, mode privé, sans lien symbolique.
lock = Path.home()/".opencode-v2-vm.lock"
try:
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    st = os.fstat(fd)
    if st.st_uid != os.getuid() or st.st_mode & 0o077 or not stat.S_ISREG(st.st_mode):
        refuse("vm-lock-invalid")
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    refuse("vm-already-running-or-lock-unavailable")
print("V2 VM | revision=" + payload["commit"], flush=True)
runtime_check = (
    "import sys, importlib.metadata as m, pathlib, re; "
    "assert sys.version_info >= (3,11) and sys.prefix != sys.base_prefix; "
    "rows = [line.split()[0] for line in pathlib.Path('requirements.lock').read_text().splitlines() "
    "if line and not line[0].isspace() and not line.startswith('#')]; "
    "assert rows and all(re.fullmatch(r'[A-Za-z0-9_.-]+==[A-Za-z0-9_.+-]+', r) for r in rows); "
    "assert all(m.version(r.split('==')[0]) == r.split('==')[1] for r in rows)"
)
try:
    for args in (["-E","-c",runtime_check], ["-E","-m","pip","check"],
                 ["-E","-m","scripts.v2_runtime_smoke"]):
        probe = subprocess.run([str(python),*args], cwd=repo, env=env,
                               stdin=subprocess.DEVNULL, timeout=120)
        if probe.returncode:
            refuse("vm-runtime-lock-or-import-check-failed")
except (OSError, subprocess.TimeoutExpired):
    refuse("vm-runtime-check-unavailable")
try:
    result = subprocess.run([str(python),"-E","-m","scripts.v2_local_issue",
                             "--backend","native","--issue",payload["issue"],
                             "--dry-run",payload["dry_run"],"--publish",payload["publish"],
                             "--env-file",str(config)], cwd=repo, env=env,
                            stdin=subprocess.DEVNULL, pass_fds=(fd,))
except OSError:
    refuse("vm-runtime-unavailable")
finally:
    os.close(fd)
raise SystemExit(result.returncode)
'''


class VmError(ValueError):
    """Erreur publique fixe, jamais une commande ou un secret."""


def ssh_env(env: dict[str, str]) -> dict[str, str]:
    return {k: env[k] for k in HOST_ENV if k in env}


def local_commit(env: dict[str, str]) -> str:
    clean = ssh_env(env) | {'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
                            'GIT_CONFIG_SYSTEM': os.devnull, 'GIT_NO_REPLACE_OBJECTS': '1'}
    def git(*args: str) -> str:
        try:
            result = subprocess.run(['git', '-C', str(ROOT), *args], env=clean,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise VmError('local-git-unavailable') from None
        if result.returncode:
            raise VmError('local-git-unavailable')
        return result.stdout.strip()
    commit = git('rev-parse', 'HEAD')
    if not re.fullmatch(r'[0-9a-f]{40,64}', commit):
        raise VmError('local-commit-invalid')
    if git('status', '--porcelain', '--untracked-files=all'):
        raise VmError('local-checkout-dirty-commit-required')
    return commit


def absolute_vm_path(value: str) -> bool:
    return bool(value and len(value) <= 4096 and PurePosixPath(value).is_absolute()
                and not any(ord(c) < 32 or ord(c) == 127 for c in value)
                and '..' not in PurePosixPath(value).parts)


def vm_config(env: dict[str, str]) -> dict[str, str]:
    user = env.get('V2_VM_USER', '')
    port = env.get('V2_VM_PORT', '2222')
    repo = env.get('V2_VM_REPO', '')
    python = env.get('V2_VM_PYTHON', '')
    env_file = env.get('V2_VM_ENV_FILE', '')
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]{0,63}', user) or user == 'root':
        raise VmError('vm-user-required-non-root')
    if not re.fullmatch(r'[1-9][0-9]{0,4}', port) or not 1 <= int(port) <= 65535:
        raise VmError('vm-port-invalid')
    if not absolute_vm_path(repo) or (python and not absolute_vm_path(python)):
        raise VmError('vm-absolute-path-required')
    if env_file and not absolute_vm_path(env_file):
        raise VmError('vm-env-file-absolute-path-required')
    identity = env.get('V2_VM_IDENTITY', '')
    if identity and (not Path(identity).is_absolute() or not Path(identity).is_file()):
        raise VmError('vm-ssh-identity-invalid')
    return {'user': user, 'port': port, 'repo': repo, 'python': python,
            'env_file': env_file, 'identity': identity}


def ssh_args(config: dict[str, str]) -> list[str]:
    # Aucun hôte arbitrable, aucun transfert d'agent/port, aucune acceptation
    # automatique d'une clé serveur, aucun ProxyCommand de ~/.ssh/config.
    result = ['ssh', '-F', os.devnull, '-T', '-p', config['port'],
              '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
              '-o', 'ForwardAgent=no', '-o', 'ForwardX11=no',
              '-o', 'ClearAllForwardings=yes', '-o', 'PermitLocalCommand=no',
              '-o', 'ProxyCommand=none', '-o', 'ProxyJump=none',
              '-o', 'ControlMaster=no', '-o', 'ConnectTimeout=15',
              '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3']
    if config['identity']:
        result += ['-i', config['identity'], '-o', 'IdentitiesOnly=yes']
    return result + [config['user'] + '@127.0.0.1', 'python3 -I -']


def payload_source(payload: dict[str, Any]) -> str:
    return 'import json\npayload = json.loads(' + repr(json.dumps(payload, ensure_ascii=True)) + ')\n' + BOOTSTRAP


def run(issue: str, dry_run: str, publish: str, env: dict[str, str]) -> int:
    from scripts.v2_local_issue import LocalIssueError, validate_dispatch

    try:
        validate_dispatch(issue, dry_run, publish)
        config = vm_config(env)
        commit = local_commit(env)
    except (VmError, LocalIssueError) as exc:
        print(json.dumps({'status': 'BLOCKED', 'reason': str(exc), 'provider_called': False,
                          'published': False, 'production_ready': False}))
        return 1
    payload = {key: config[key] for key in ('repo', 'python', 'env_file')}
    payload.update(issue=issue, dry_run=dry_run, publish=publish, commit=commit)
    print('V2 VM | exécution dans la VM locale, aucun repli distant automatique.', flush=True)
    try:
        result = subprocess.run(ssh_args(config), input=payload_source(payload), text=True,
                                env=ssh_env(env), check=False)
    except OSError:
        print('V2 VM | SSH indisponible ; aucune nouvelle tentative automatique.', flush=True)
        return 1
    if result.returncode:
        # Une liaison interrompue peut perdre le dernier résultat après une
        # publication. Ne jamais annoncer published=false ni redéclencher ici.
        print('V2 VM | échec ou résultat non confirmé ; vérifier la VM et GitLab '
              'avant toute reprise. Aucun retry automatique.', flush=True)
    return result.returncode
