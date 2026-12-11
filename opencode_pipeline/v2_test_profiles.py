"""Operator-selected, offline test plans. No project-supplied shell or host execution.

A plan is not a toolchain qualification. The image admitted as role `test`
must already contain the interpreter, test tools and dependencies. No network
installation is authorized by these profiles.
"""
from __future__ import annotations

from pathlib import PurePosixPath

DEFAULTS = {'python': 'python-unittest', 'node': 'node', 'angular': 'angular',
            'spring': 'spring', 'gradle': 'gradle', 'flutter': 'flutter',
            'php': 'php', 'dotnet': 'dotnet', 'go': 'go', 'rust': 'rust', 'ruby': 'ruby', 'docs': 'docs'}
PROFILES = frozenset((*DEFAULTS.values(), 'python-pytest', 'node-native'))


def select_profile(repo_type: str, override: str | None = None) -> str:
    if repo_type not in DEFAULTS:
        raise ValueError('v2-repo-type-not-qualified')
    profile = override or DEFAULTS[repo_type]
    choices = {DEFAULTS[repo_type]}
    if repo_type == 'python':
        choices.add('python-pytest')
    if repo_type == 'node':
        choices.add('node-native')
    if profile not in choices:
        raise ValueError('v2-test-profile-type-mismatch')
    return profile


def protected_edit(path: str) -> bool:
    # Changes to test/build entrypoints need a separate, reviewed test-change
    # policy. Do not allow the model to replace the tests it must pass.
    parts = PurePosixPath(path.casefold()).parts
    name = parts[-1] if parts else ''
    return (any(p in {'tests', 'test', '__tests__', 'spec', 'specs', '.github', '.gitlab',
                      '.mvn', 'gradle', 'node_modules', 'vendor'} for p in parts)
            or name.startswith(('test_', 'test-', 'test.', 'conftest.', 'pytest.', 'jest.', 'vitest.', 'karma.',
                                'dockerfile', 'docker-compose', 'requirements', 'setup.', 'tsconfig', 'phpunit',
                                'playwright.', 'cypress.', 'eslint.', '.eslintrc'))
            or name.endswith(('_test.py', '_test.go', '_test.rs', '_test.rb', '_test.dart',
                              'test.java', 'tests.java', 'test.cs', 'tests.cs', 'test.kt', 'tests.kt', '.test.js', '.test.ts', '.spec.js', '.spec.ts',
                              '.test.jsx', '.test.tsx', '.spec.jsx', '.spec.tsx', '.test.mjs', '.test.cjs',
                              '.spec.mjs', '.spec.cjs', '.lock', '.csproj', '.sln', '.fsproj', '.vbproj',
                              '.gradle', '.gradle.kts'))
            or name in {'package.json', 'package-lock.json', 'npm-shrinkwrap.json', 'pnpm-lock.yaml',
                        'yarn.lock', 'angular.json', 'pyproject.toml', 'tox.ini', 'pom.xml', 'gradlew',
                        'gradlew.bat', 'gradle.properties', 'pubspec.yaml', 'analysis_options.yaml',
                        'composer.json', 'gemfile', 'rakefile', 'go.mod', 'go.sum', 'cargo.toml',
                        'tests.py', 'test.py', 'makefile', 'gnumakefile', '.gitlab-ci.yml', 'global.json', 'nuget.config',
                        'directory.build.props', 'directory.build.targets', 'artisan'})


def validate_profile_scope(profile: str, paths: tuple[str, ...]) -> None:
    if profile == 'docs' and any(PurePosixPath(p).suffix.casefold() not in {'.md', '.rst', '.txt'} for p in paths):
        raise ValueError('docs-profile-text-files-only')


def plan(profile: str, files: set[str]) -> tuple[tuple[str, ...], ...]:
    """Return fixed argv only; never execute this on the host."""
    def need(condition: bool) -> None:
        if not condition:
            raise ValueError('target-has-no-required-test-profile-files')
    if profile in ('python-unittest', 'python-pytest'):
        matches = [p for p in files if p.endswith('.py') and (
            PurePosixPath(p).name.startswith('test') or PurePosixPath(p).name.endswith('_test.py'))]
        if profile == 'python-unittest':
            need(any(p.startswith('tests/') and PurePosixPath(p).name.startswith('test') for p in matches))
            return ()  # existing exact unittest launcher retained
        need(bool(matches))
        return (('python3', '-I', '-c', "import sys; sys.path.append('/deps'); import pytest; sys.path.insert(0,'/work'); sys.exit(pytest.main(['-q','-p','no:cacheprovider']))"),)
    if profile in ('node', 'angular', 'node-native'):
        need('package.json' in files or profile == 'node-native')
        if profile == 'node-native':
            tests = sorted(p for p in files if p.endswith(('.test.js', '.test.mjs', '.test.cjs')))
            need(bool(tests) and len(tests) <= 128)
            return (('node', '--test', *('/work/' + p for p in tests)),)
        if profile == 'angular':
            need('angular.json' in files and any(p.endswith('.spec.ts') for p in files))
            return (('npm', 'test', '--', '--watch=false', '--browsers=ChromeHeadless'),)
        need(any(protected_edit(p) and (p.endswith(('.js', '.ts', '.mjs', '.cjs', '.jsx', '.tsx')))
                 and (any(part in {'test', 'tests', '__tests__', 'spec'} for part in PurePosixPath(p).parts)
                      or '.test.' in p or '.spec.' in p or PurePosixPath(p).name.startswith('test_')) for p in files))
        return (('npm', 'test'),)
    if profile == 'spring':
        need('pom.xml' in files and any(p.startswith('src/test/') for p in files))
        return (('mvn', '-o', '-B', '-q', 'test'),)
    if profile == 'gradle':
        need(bool(files & {'build.gradle', 'build.gradle.kts'}) and any('/test/' in '/' + p for p in files))
        return (('gradle', '--offline', '--no-daemon', '--console=plain', 'test'),)
    if profile == 'flutter':
        need('pubspec.yaml' in files and any(p.startswith('test/') and p.endswith('_test.dart') for p in files))
        return (('flutter', 'analyze', '--no-pub'), ('flutter', 'test', '--no-pub', '--concurrency=1'))
    if profile == 'php':
        need('composer.json' in files)
        if 'artisan' in files:
            return (('php', 'artisan', 'test', '--no-ansi'),)
        if 'bin/phpunit' in files:
            return (('php', 'bin/phpunit'),)
        need(any(p.startswith(('tests/', 'test/')) and p.endswith('.php') for p in files))
        return (('phpunit',),)
    if profile == 'dotnet':
        need(any(p.endswith(('.csproj', '.fsproj', '.vbproj', '.sln')) for p in files)
             and any('test' in p.casefold() and p.endswith(('.cs', '.fs', '.vb')) for p in files))
        return (('dotnet', 'test', '--no-restore', '--nologo'),)
    if profile == 'go':
        need('go.mod' in files and any(p.endswith('_test.go') for p in files))
        return (('go', 'test', './...'),)
    if profile == 'rust':
        need('Cargo.toml' in files and 'Cargo.lock' in files)
        return (('cargo', 'test', '--offline', '--locked'),)
    if profile == 'docs':
        docs = sorted(p for p in files if p.endswith(('.md', '.rst', '.txt')))
        need(bool(docs) and len(docs) <= 512)
        return (('python3', '-I', '-c', DOCS_CHECK, *('/work/' + p for p in docs)),)
    if profile == 'ruby':
        need('Gemfile' in files)
        commands: list[tuple[str, ...]] = []
        if 'bin/rails' in files:
            commands.append(('bundle', 'exec', 'rails', 'test'))
        if any(p.startswith('spec/') and p.endswith('_spec.rb') for p in files):
            commands.append(('bundle', 'exec', 'rspec'))
        need(bool(commands))
        return tuple(commands)
    raise ValueError('unsupported-test-profile')


DOCS_CHECK = r"""from pathlib import Path
import sys
for name in sys.argv[1:]:
 try: text=Path(name).read_text(encoding='utf-8')
 except (OSError,UnicodeError): sys.exit(1)
 if not text.strip() or '\x00' in text or any(line.startswith(('<<<<<<< ', '>>>>>>> ')) for line in text.splitlines()): sys.exit(1)
sys.exit(0)
"""


# Executed exclusively inside the attested test container. No command is
# sourced from an issue, a config script or an ambient environment variable.
LAUNCHER = r'''import importlib.util,json,os,shutil,subprocess,sys
commands=json.loads(sys.argv[1]); probe=sys.argv[2]=='probe'; profile=sys.argv[3]
if any(not shutil.which(cmd[0]) for cmd in commands): sys.exit(125)
if profile=='python-pytest' and importlib.util.find_spec('pytest') is None: sys.exit(125)
if probe: sys.exit(0)
env=dict(os.environ, CI='true', PYTHONDONTWRITEBYTECODE='1', GOPROXY='off', GOTOOLCHAIN='local', GOSUMDB='off', CARGO_NET_OFFLINE='true', RUSTUP_AUTO_INSTALL='0', DOTNET_CLI_TELEMETRY_OPTOUT='1', npm_config_offline='true', npm_config_audit='false', npm_config_fund='false', FLUTTER_SUPPRESS_ANALYTICS='true')
for cmd in commands:
 try: rc=subprocess.run(cmd,cwd='/work',env=env,stdin=subprocess.DEVNULL,check=False).returncode
 except OSError: sys.exit(125)
 if rc: sys.exit(1 if rc==1 else 125)
sys.exit(0)
'''
