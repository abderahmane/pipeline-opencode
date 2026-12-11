"""Read-only Git identity checks for host-side V2 recipes (quiescent checkouts).

Reuse the pipeline's configuration policy, but inspect it with an isolated
child environment: the production helper inherits process configuration.
"""
from __future__ import annotations

import os
import selectors
import signal
import subprocess
import time
from pathlib import Path

from opencode_pipeline.git_ops import (
    UnsafeGitConfig,
    find_unsafe_git_keys,
    safe_git_settings,
    with_safe_git_config,
)

MAX_OUTPUT = 1024 * 1024
# Bound the metadata inspection; a larger checkout needs operator review.
MAX_GIT_METADATA_ENTRIES = 100_000
_TIMEOUT = 30
_COMMANDS = frozenset({
    ('rev-parse', 'HEAD'),
    ('rev-parse', '--verify', 'HEAD'),
    ('status', '--porcelain', '--untracked-files=normal'),
    ('status', '--porcelain', '--untracked-files=all'),
})


class GitUnavailable(RuntimeError):
    """A trustworthy Git identity cannot be established."""


class ArchiveWithoutGit(GitUnavailable):
    """An archive is not a reviewed Git checkout."""


def _environment() -> dict[str, str]:
    # Allowlist, not a blacklist: no inherited Git settings, executable paths,
    # credential helpers, hooks opt-in, or provider credentials.
    env = {
        'PATH': os.defpath, 'LC_ALL': 'C',
        'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
        'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_OPTIONAL_LOCKS': '0',
        'GIT_TERMINAL_PROMPT': '0', 'GIT_PAGER': 'cat',
        'GIT_ALLOW_PROTOCOL': '', 'GIT_NO_LAZY_FETCH': '1',
        'GIT_ATTR_NOSYSTEM': '1',
    }
    return with_safe_git_config(env, safe_git_settings(env))


def _bounded_git(args: tuple[str, ...], cwd: Path) -> str:
    deadline = time.monotonic() + _TIMEOUT
    command = ['git', '--no-optional-locks', *args]
    try:
        with subprocess.Popen(command, cwd=cwd, env=_environment(),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True) as proc:
            assert proc.stdout is not None and proc.stderr is not None
            out = bytearray()
            err = bytearray()
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ, out)
                    selector.register(proc.stderr, selectors.EVENT_READ, err)
                    while selector.get_map():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise GitUnavailable('Git read timed out')
                        for key, _ in selector.select(remaining):
                            chunk = os.read(key.fd, 65536)
                            if not chunk:
                                selector.unregister(key.fileobj)
                                continue
                            if len(out) + len(err) + len(chunk) > MAX_OUTPUT:
                                raise GitUnavailable('Git output exceeds 1 MiB')
                            key.data.extend(chunk)
                if proc.wait(timeout=max(0.01, deadline - time.monotonic())):
                    # Never echo arbitrary local config values or credentials.
                    if b'dubious ownership' in err:
                        raise GitUnavailable('Git refused repository ownership; use a reviewed checkout owned by the operator')
                    raise GitUnavailable('Git read failed; review repository identity and configuration')
            except BaseException:
                # Kill the entire session on a timeout/overflow even when
                # the git leader exited while a descendant held a pipe open.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                raise
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise GitUnavailable('Git read unavailable; review the local checkout') from exc
    try:
        return out.decode('utf-8')
    except UnicodeError as exc:
        raise GitUnavailable('Git output is not UTF-8') from exc


def _checked_repo(repo: Path) -> Path:
    if not repo.is_dir() or repo.absolute() != repo.resolve():
        raise GitUnavailable('Expected a local repository directory without symbolic path components')
    metadata = repo / '.git'
    if metadata.is_symlink():
        raise GitUnavailable('Symbolic .git is forbidden')
    if not metadata.exists():
        raise ArchiveWithoutGit('No .git: clone or initialize a clean reviewed checkout before V2 recipe')
    if not metadata.is_dir():
        raise GitUnavailable('Expected standalone .git directory; linked worktrees are not supported')
    count = 0
    for directory, dirs, files in os.walk(metadata, followlinks=False, onerror=_raise_walk_error):
        for name in dirs + files:
            count += 1
            if count > MAX_GIT_METADATA_ENTRIES:
                raise GitUnavailable(
                    f'Git metadata inspection limit {MAX_GIT_METADATA_ENTRIES} entries exceeded '
                    f'({count} entries seen); run git gc on a dedicated reviewed recipe clone, then retry'
                )
            if (Path(directory) / name).is_symlink():
                raise GitUnavailable('Git metadata contains a symbolic link')
    config = metadata / 'config'
    if not config.is_file() or config.stat().st_size > MAX_OUTPUT:
        raise GitUnavailable('Missing or oversized local Git config')
    for relative in ('commondir', 'gitdir', 'config.worktree', 'objects/info/alternates',
                     'objects/info/http-alternates', 'info/grafts'):
        path = metadata / relative
        if path.exists() or path.is_symlink():
            raise GitUnavailable(
                f'Unsupported external or substitution Git metadata: .git/{relative}'
            )
    # An empty modules directory carries no submodule repository or external
    # object store. Any entry remains refused; read_git(status) also rejects
    # indexed gitlinks before a checkout can be reported clean.
    modules = metadata / 'modules'
    if modules.exists() or modules.is_symlink():
        if modules.is_symlink() or not modules.is_dir():
            raise GitUnavailable('Unsupported Git submodule metadata: .git/modules')
        try:
            has_module_metadata = next(modules.iterdir(), None) is not None
        except OSError as exc:
            raise GitUnavailable('Unable to inspect Git submodule metadata: .git/modules') from exc
        if has_module_metadata:
            raise GitUnavailable('Unsupported Git submodule metadata: .git/modules')
    # Inspect only the explicit file, without repository discovery or includes.
    # Same key policy as assert_safe_git_config(), but no inherited environment,
    # no operator allowlist, no safe.directory override and bounded output.
    listing = _bounded_git(('config', '--file', str(config.resolve()), '--no-includes', '--list', '-z'), Path('/'))
    if find_unsafe_git_keys(listing):
        raise UnsafeGitConfig('Unsafe local Git configuration; review forbidden keys before recipe')
    keys = {entry.split('\n', 1)[0].lower() for entry in listing.split('\0') if entry}
    if any(key == 'extensions.partialclone' or key.endswith('.promisor') for key in keys):
        raise UnsafeGitConfig('Partial clone or promisor remote is not supported in offline recipes')
    return repo.resolve()


def _raise_walk_error(exc: OSError) -> None:
    raise GitUnavailable('Unable to inspect Git metadata') from exc


def read_git(repo: Path, *args: str) -> str:
    if args not in _COMMANDS:
        raise GitUnavailable('Git command outside read-only recipe allowlist')
    try:
        root = _checked_repo(repo)
        if args[0] == 'status':
            # Never recurse into unreviewed submodule configuration. Do not
            # hide a submodule's dirty state by reporting a clean checkout.
            entries = _bounded_git(('ls-files', '--stage', '-z'), root)
            if any(entry.startswith('160000 ') for entry in entries.split('\0')):
                raise GitUnavailable('Submodules require separate reviewed checkouts')
        return _bounded_git(args, root)
    except OSError as exc:
        raise GitUnavailable('Cannot inspect Git checkout') from exc
