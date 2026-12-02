#!/usr/bin/env python3
"""Sync a GitHub skill catalog with local Agent Skills directories."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, wait
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from threading import Lock
import time
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import Request, urlopen


REPO_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+\Z')
SKILL_NAME = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*\Z')
ENTRY = re.compile(r'^- \[([^\]\r\n]+)\]\(([^()\s]+)\)[ \t]*$', re.MULTILINE)
HEADER = re.compile(r'\A\ufeff?---[ \t]*\r?\n(.*?)\r?\n---(?:[ \t]*\r?\n|\Z)', re.DOTALL)
FIELD = re.compile(r'^name:[ \t]*(["\']?)([a-z0-9-]+)\1[ \t]*(?:#[^\r\n]*)?\r?$', re.MULTILINE)
WINDOWS_SPECIAL = re.compile(r'(?i)(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|\Z)')
CREDENTIALS = re.compile(
    rb'-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{25,}'
    rb'|sk-(?:proj-)?[A-Za-z0-9_-]{20,}|AKIA[A-Z0-9]{16}|xox[baprs]-[A-Za-z0-9-]{15,})\b'
)


class SyncError(Exception):
    pass


class SkillCollection(SyncError):
    pass


def command(args, cwd=None, timeout=240):
    env = os.environ.copy()
    for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR'):
        env.pop(key, None)
    env['GIT_TERMINAL_PROMPT'] = '0'
    result = subprocess.run(args, cwd=cwd, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=timeout, check=False)
    if result.returncode:
        message = result.stderr.decode('utf-8', errors='replace').strip()
        raise SyncError(message or f'{args[0]} exited with code {result.returncode}')
    return result.stdout


def git(*args, cwd=None):
    return command(['git', '-c', 'core.autocrlf=false', '--literal-pathspecs', *args], cwd=cwd)


def github_credentials():
    if not shutil.which('gh'):
        return []
    try:
        command(['gh', 'auth', 'status', '--hostname', 'github.com'])
    except SyncError:
        return []
    return ['-c', 'credential.helper=', '-c', 'credential.helper=!gh auth git-credential']


def catalog_url(repo):
    return f'https://github.com/{repo}.git'


def clone_catalog(repo, target, credentials, no_hooks):
    git(*credentials, '-c', f'core.hooksPath={no_hooks}', 'clone', '--quiet', '--depth', '1',
        '--single-branch', '--', catalog_url(repo), str(target))


def repo_argument(value):
    if not REPO_NAME.fullmatch(value) or value.endswith(('/.', '/..', '.git')):
        raise argparse.ArgumentTypeError('Use the GitHub repository name in OWNER/REPO form')
    return value


def valid_name(name):
    if len(name) > 64 or not SKILL_NAME.fullmatch(name) or WINDOWS_SPECIAL.match(name):
        raise SyncError(f'Invalid skill name: {name}')
    return name


def archive_parts(value):
    parts = tuple(value.split('/'))
    if any(part in ('', '.', '..') or part.casefold() == '.git' or part.endswith((' ', '.'))
           or re.search(r'[<>:"\\|?*\x00-\x1f]', part) or WINDOWS_SPECIAL.match(part) for part in parts):
        raise SyncError(f'Unsupported package path: {value}')
    return parts


def read_catalog(path):
    if not path.is_file() or path.is_symlink():
        raise SyncError('Expected a regular README.md in the catalog')
    text = path.read_bytes().decode('utf-8')
    entries = {}
    for name, link in ENTRY.findall(text):
        valid_name(name)
        if name in entries:
            raise SyncError(f'Duplicate catalog entry: {name}')
        entries[name] = link
    return text, entries


def declared_aliases(options):
    aliases = {}
    for option in options:
        alias, separator, original = option.partition('=')
        if not separator:
            raise SyncError('--alias expects CATALOG_NAME=SOURCE_NAME')
        if valid_name(alias) in aliases:
            raise SyncError(f'Alias specified more than once: {alias}')
        aliases[alias] = valid_name(original)
    return aliases


def manifest_name(path, expected=None, rename=False, aliases=None):
    manifest = path / 'SKILL.md'
    if not manifest.is_file() or manifest.is_symlink():
        raise SyncError(f'No usable SKILL.md in {path.name}')
    text = manifest.read_bytes().decode('utf-8')
    header = HEADER.match(text)
    fields = list(FIELD.finditer(header[1])) if header else []
    if len(fields) != 1:
        raise SyncError(f'Invalid name in {path.name}/SKILL.md')
    field = fields[0]
    name = valid_name(field[2])
    if expected is None or name == expected:
        return name
    if (aliases or {}).get(expected) != name:
        raise SyncError(f'Expected {expected}, but the source declares {name}')
    if rename:
        start, end = field.span(2)
        offset = header.start(1)
        manifest.write_bytes((text[:offset + start] + expected + text[offset + end:]).encode('utf-8'))
    return expected


def source_url(link):
    if re.search(r'[\s()]', link):
        raise SyncError('GitHub links in the catalog must use URL-encoded paths')
    parsed = urlsplit(link)
    if parsed.scheme != 'https' or parsed.netloc != 'github.com' or parsed.query or parsed.fragment:
        raise SyncError(f'Expected a GitHub source link: {link}')
    fields = [unquote(part) for part in parsed.path.strip('/').split('/')]
    if len(fields) < 2 or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]*', fields[0]):
        raise SyncError(f'Invalid GitHub owner or repository: {link}')
    repo = fields[1].removesuffix('.git')
    if repo in ('', '.', '..') or not re.fullmatch(r'[A-Za-z0-9_.-]+', repo):
        raise SyncError(f'Invalid GitHub repository: {link}')
    rest = fields[2:]
    if rest and (len(rest) < 2 or rest[0] not in ('tree', 'blob')):
        raise SyncError(f'Expected a GitHub repository or skill directory: {link}')
    return f'{fields[0]}/{repo}', rest


def download(url):
    request = Request(url, headers={'User-Agent': 'sync-skills'})
    for attempt in range(2):
        try:
            with urlopen(request, timeout=20) as response:
                return response.read()
        except OSError as error:
            if attempt or (isinstance(error, HTTPError) and error.code not in (408, 429, 500, 502, 503, 504)):
                raise
            time.sleep(0.3)


class Sources:
    def __init__(self, work, credentials, downloads):
        self.work = work
        self.credentials = credentials
        self.downloads = downloads
        self.snapshots = {}
        self.refs = {}
        self.guard = Lock()
        self.locks = {}

    def lock_for(self, key):
        with self.guard:
            return self.locks.setdefault(key, Lock())

    def api(self, endpoint):
        if self.credentials:
            return gh_json(endpoint)
        return json.loads(download(f'https://api.github.com/{endpoint}'))

    def locate(self, link):
        repo, rest = source_url(link)
        url = f'https://github.com/{repo}.git'
        if not rest:
            return repo, 'HEAD', ()
        kind, first, *tail = rest
        if re.fullmatch(r'[0-9a-fA-F]{40}', first):
            ref, directory = first, tail
        elif first in ('main', 'master') and len(tail) > 0:
            ref, directory = f'refs/heads/{first}', tail
        else:
            with self.lock_for(url):
                if url not in self.refs:
                    output = git('ls-remote', '--refs', '--heads', '--tags', '--', url).decode('utf-8')
                    self.refs[url] = [row.split('\t', 1)[1] for row in output.splitlines() if '\t' in row]
            ref_paths = [('/'.join([first, *tail][:i]), i) for i in range(1, len(tail) + 2)]
            matches = [(index, refname.startswith('refs/heads/'), refname)
                       for wanted, index in ref_paths for refname in self.refs[url]
                       if refname.split('/', 2)[2] == wanted]
            if not matches:
                raise SyncError(f'GitHub reference not found: {link}')
            used, _, ref = max(matches)
            directory = [first, *tail][used:]
        if kind == 'blob':
            if not directory or directory[-1] != 'SKILL.md':
                raise SyncError(f'Expected a SKILL.md file link: {link}')
            directory = directory[:-1]
        return repo, ref, archive_parts('/'.join(directory)) if directory else ()

    def package_tree(self, repo, root, prefix):
        for part in prefix:
            tree = self.api(f'repos/{repo}/git/trees/{root}')
            found = next((node for node in tree['tree'] if node['path'] == part and node['type'] == 'tree'), None)
            if found is None:
                raise SyncError(f'GitHub directory not found: {"/".join(prefix)}')
            root = found['sha']
        tree = self.api(f'repos/{repo}/git/trees/{root}?recursive=1')
        if tree['truncated']:
            raise SyncError(f'GitHub limited the file listing in {repo}')
        parent = '/'.join(prefix)
        if parent:
            for node in tree['tree']:
                node['path'] = f'{parent}/{node["path"]}'
        return tree['tree']

    def snapshot(self, repo, ref):
        key = (repo, ref)
        with self.lock_for(key):
            if key not in self.snapshots:
                try:
                    if ref.startswith('refs/'):
                        info = self.api(f'repos/{repo}/git/ref/{quote(ref.removeprefix("refs/"), safe="/")}')
                        ref = info['object']['sha']
                    commit = self.api(f'repos/{repo}/commits/{quote(ref, safe="")}')
                    root = commit['commit']['tree']['sha']
                    tree = self.api(f'repos/{repo}/git/trees/{root}?recursive=1')
                except (OSError, SyncError, ValueError, subprocess.TimeoutExpired) as error:
                    self.snapshots[key] = error
                else:
                    self.snapshots[key] = commit['sha'], root, tree
        snapshot = self.snapshots[key]
        if isinstance(snapshot, Exception):
            raise snapshot
        return snapshot

    def export(self, link, destination):
        repo, ref, prefix = self.locate(link)
        commit, root, tree = self.snapshot(repo, ref)
        files = self.package_tree(repo, root, prefix) if tree['truncated'] else tree['tree']
        root_path = '/'.join(prefix)
        prefix_path = f'{root_path}/' if prefix else ''
        manifests = [node['path'] for node in files if node['type'] == 'blob' and node['path'].startswith(prefix_path)
                     and node['path'].split('/')[-1] == 'SKILL.md']
        if f'{prefix_path}SKILL.md' not in manifests:
            if manifests:
                raise SkillCollection('GitHub directory contains nested skills')
            raise SyncError('The selected GitHub directory has no SKILL.md')
        seen = set()
        selected = []
        for entry in files:
            path = entry['path']
            if entry['type'] == 'tree' or (prefix and not path.startswith(root_path + '/')):
                continue
            parts = archive_parts(path)
            if entry['mode'] not in ('100644', '100755'):
                raise SyncError(f'Unsupported symbolic link or submodule: {path}')
            folded = tuple(part.casefold() for part in parts)
            if folded in seen:
                raise SyncError(f'Case-insensitive path collision: {path}')
            seen.add(folded)
            selected.append((entry, destination.joinpath(*parts[len(prefix):])))
        def copy(item):
            entry, target = item
            path = entry['path']
            try:
                data = download(f'https://raw.githubusercontent.com/{repo}/{commit}/{quote(path)}')
            except OSError:
                blob = self.api(f'repos/{repo}/git/blobs/{entry["sha"]}')
                if blob.get('encoding') != 'base64':
                    raise SyncError(f'GitHub returned an unsupported file encoding: {path}')
                data = base64.b64decode(blob['content'])
            digest = hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest()
            if digest != entry['sha']:
                raise SyncError(f'GitHub file content did not match Git metadata: {path}')
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open('xb') as output:
                output.write(data)
            if entry['mode'] == '100755' and os.name != 'nt':
                target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        # Let other packages make progress while a large directory is downloading.
        for start in range(0, len(selected), 8):
            transfers = [self.downloads.submit(copy, item) for item in selected[start:start + 8]]
            wait(transfers)
            for transfer in transfers:
                transfer.result()


def local_link(link, catalog):
    parts = archive_parts(link.removeprefix('./').rstrip('/'))
    if len(parts) < 2 or parts[0] != 'skills':
        raise SyncError(f'Expected a catalog skill directory: {link}')
    if parts[-1] == 'SKILL.md':
        parts = parts[:-1]
    source = catalog.joinpath(*parts)
    if not source.is_dir() or source.resolve() != source:
        raise SyncError(f'Missing or indirect catalog directory: {link}')
    return source


def copy_package(source, destination, publishing=False):
    shutil.copytree(source, destination, symlinks=True)
    for item in destination.rglob('*'):
        relative = item.relative_to(destination)
        archive_parts(relative.as_posix())
        if item.is_symlink() or not (item.is_dir() or item.is_file()):
            raise SyncError(f'Unsupported packaged file: {relative.as_posix()}')
        if publishing and item.is_file():
            lower = item.name.lower()
            if (lower in ('.env', 'id_rsa', 'id_ed25519', 'auth.json', 'credentials.json')
                    or lower.startswith('.env.') or item.suffix.lower() in ('.pem', '.key', '.p12')
                    or CREDENTIALS.search(item.read_bytes())):
                raise SyncError(f'Possible credential in {relative.as_posix()}')


def destinations(args):
    home = Path.home()
    shared = home / '.agents/skills'
    defaults = {
        'shared': (shared, []),
        'codex': (shared, [Path(os.environ.get('CODEX_HOME', home / '.codex')) / 'skills']),
        'gemini-cli': (shared, [home / '.gemini/skills']),
        'opencode': (shared, [Path(os.environ.get('XDG_CONFIG_HOME', home / '.config')) / 'opencode/skills',
                              home / '.claude/skills']),
        'claude-code': (Path(os.environ.get('CLAUDE_CONFIG_DIR', home / '.claude')) / 'skills', []),
    }
    destination, other = defaults[args.agent]
    if args.skills_dir:
        destination = Path(args.skills_dir)
    return destination.expanduser().resolve(), [*other, *(Path(p).expanduser() for p in args.existing_dir)]


def existing_names(directories):
    present = set()
    for directory in directories:
        if not directory.is_dir():
            continue
        for child in directory.iterdir():
            present.add(child.name.casefold())
            if child.is_dir() and (child / 'SKILL.md').is_file():
                try:
                    present.add(manifest_name(child))
                except (SyncError, OSError, ValueError):
                    pass
    return present


def pull(args, catalog, entries, sources):
    target, other = destinations(args)
    wanted = list(dict.fromkeys(args.only or entries))
    missing = set(wanted) - entries.keys()
    if missing:
        raise SyncError(f'Names not in the catalog: {", ".join(sorted(missing))}')
    present = existing_names([target, *other])
    result = {'destination': str(target), 'installed': [], 'would_install': [], 'existing': [],
              'collections': [], 'failed': {}}

    def install(name):
        link = entries[name]
        if name in present:
            return 'existing', name
        try:
            source = local_link(link, catalog) if link.startswith('./') else None
            if source is None:
                source_url(link)
            if args.dry_run:
                return 'would_install', name
            target.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.sync-skills-', dir=target) as scratch:
                staged = Path(scratch) / name
                if source is None:
                    staged.mkdir()
                    sources.export(link, staged)
                else:
                    copy_package(source, staged)
                manifest_name(staged, name, rename=True, aliases=args.aliases)
                destination = target / name
                if destination.exists() or destination.is_symlink():
                    return 'existing', name
                staged.rename(destination)
            return 'installed', name
        except SkillCollection:
            return 'collections', name
        except (OSError, SyncError, ValueError, subprocess.TimeoutExpired) as error:
            return 'failed', (name, str(error))

    with ThreadPoolExecutor(max_workers=6) as workers:
        for category, item in workers.map(install, wanted):
            if category == 'failed':
                name, message = item
                result['failed'][name] = message
            else:
                result[category].append(item)
    return result, bool(result['failed'])


def gh_json(endpoint):
    transient = re.compile(r'timeout|temporary failure|connection reset|\bEOF\b|HTTP (?:429|5\d\d)', re.I)
    for attempt in range(2):
        try:
            return json.loads(command(['gh', 'api', '--hostname', 'github.com', endpoint], timeout=30))
        except (SyncError, subprocess.TimeoutExpired) as error:
            if attempt or (isinstance(error, SyncError) and not transient.search(str(error))):
                raise
            time.sleep(0.3)


def confirm_catalog(repo, branch, credentials):
    if not credentials:
        raise SyncError('Sign in to GitHub CLI with gh auth login before pushing')
    info = gh_json(f'repos/{repo}')
    if (info.get('full_name', '').casefold() != repo.casefold()
            or info.get('default_branch') != branch or not info.get('permissions', {}).get('push')
            or type(info.get('private')) is not bool):
        raise SyncError('The selected catalog, default branch, or push permission could not be verified')
    return info['private']


def commit_identity(catalog):
    try:
        name = git('config', '--get', 'user.name', cwd=catalog).decode().strip()
        email = git('config', '--get', 'user.email', cwd=catalog).decode().strip()
    except SyncError:
        name = email = ''
    if name and email:
        return []
    account = gh_json('user')
    login, account_id = account.get('login', ''), account.get('id')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]*', login) or not isinstance(account_id, int) or account_id <= 0:
        raise SyncError('Configure your Git author name and email before pushing')
    return ['-c', f'user.name={login}', '-c', f'user.email={account_id}+{login}@users.noreply.github.com']


def push(args, catalog, original, entries, sources, credentials, no_hooks):
    selected = {}
    for item in args.link:
        name, separator, link = item.partition('=')
        if not separator:
            raise SyncError('--link expects NAME=GITHUB_URL')
        name = valid_name(name)
        source_url(link)
        if name in selected:
            raise SyncError(f'Skill selected more than once: {name}')
        selected[name] = (link, None)
    for item in args.local:
        source = Path(item).expanduser().resolve()
        name = manifest_name(source)
        if name in selected:
            raise SyncError(f'Skill selected more than once: {name}')
        selected[name] = (f'./skills/{name}/', source)
    if not selected:
        raise SyncError('Select skills to push using --link or --local')

    existing = sorted(set(selected) & entries.keys())
    additions = {name: selected[name] for name in sorted(set(selected) - entries.keys())}
    result = {'existing': existing, 'would_add': [], 'added': [], 'commit': None}
    if args.dry_run:
        result['would_add'] = list(additions)
    if args.dry_run or not additions:
        return result, False

    branch = git('symbolic-ref', '--short', 'HEAD', cwd=catalog).decode().strip()
    private = confirm_catalog(args.repo, branch, credentials)
    if not private and not args.allow_public_local and any(source is not None for _, source in additions.values()):
        raise SyncError('Publishing local packages to a public catalog requires --allow-public-local')
    tracked = ['README.md']
    for name, (link, source) in additions.items():
        if source is None:
            with tempfile.TemporaryDirectory(prefix='verify-', dir=sources.work) as scratch:
                target = Path(scratch)
                sources.export(link, target)
                manifest_name(target, name, aliases=args.aliases)
        else:
            target = catalog / 'skills' / name
            if target.exists() or target.is_symlink() or target.parent.is_symlink():
                raise SyncError(f'Catalog already contains a directory for {name}')
            copy_package(source, target, publishing=True)
            tracked.append(f'skills/{name}')
    newline = '\r\n' if '\r\n' in original else '\n'
    appended = original if original.endswith('\n') else original + newline
    appended += ''.join(f'- [{name}]({link}){newline}' for name, (link, _) in additions.items())
    (catalog / 'README.md').write_bytes(appended.encode('utf-8'))
    git('add', '--', *tracked, cwd=catalog)
    staged = git('diff', '--cached', '--name-only', '-z', cwd=catalog).decode().strip('\0').split('\0')
    if ('README.md' not in staged or any(p != 'README.md' and not any(p.startswith(t + '/') for t in tracked[1:])
                                          for p in staged)):
        raise SyncError('Unexpected staged files')
    # Local packages must be complete even when a Git ignore rule would skip a file.
    for directory in tracked[1:]:
        expected = {p.relative_to(catalog).as_posix() for p in (catalog / directory).rglob('*') if p.is_file()}
        if not expected.issubset(staged):
            raise SyncError(f'Git ignored one or more files in {directory}')
    git('diff', '--cached', '--check', cwd=catalog)
    git('-c', f'core.hooksPath={no_hooks}', *commit_identity(catalog),
        'commit', '--quiet', '-m', 'Register skills: ' + ', '.join(additions), cwd=catalog)
    commit = git('rev-parse', 'HEAD', cwd=catalog).decode().strip()
    git(*credentials, '-c', f'core.hooksPath={no_hooks}', 'push', '--quiet', 'origin', f'HEAD:refs/heads/{branch}', cwd=catalog)
    remote = git(*credentials, 'ls-remote', 'origin', f'refs/heads/{branch}', cwd=catalog)
    if remote.split(b'\t', 1)[0].decode() != commit:
        git(*credentials, 'fetch', '--quiet', '--depth', '2', 'origin', f'refs/heads/{branch}', cwd=catalog)
        if commit not in git('log', '-2', '--format=%H', 'FETCH_HEAD', cwd=catalog).decode().splitlines():
            raise SyncError(f'Pushed {commit[:7]}, but the remote advanced before verification')
    result.update(added=list(additions), commit=commit)
    return result, False


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--repo', required=True, type=repo_argument, metavar='OWNER/REPO')
    common.add_argument('--alias', action='append', default=[], metavar='CATALOG_NAME=SOURCE_NAME')
    common.add_argument('--dry-run', action='store_true')
    get = actions.add_parser('pull', parents=[common], help='Install missing skills from the catalog')
    get.add_argument('--agent', default='shared', choices=['shared', 'codex', 'gemini-cli', 'opencode', 'claude-code'])
    get.add_argument('--skills-dir')
    get.add_argument('--existing-dir', action='append', default=[])
    get.add_argument('--only', nargs='+', metavar='NAME')
    send = actions.add_parser('push', parents=[common], help='Register selected public links or full local skills')
    send.add_argument('--link', action='append', default=[], metavar='NAME=GITHUB_URL')
    send.add_argument('--local', action='append', default=[], metavar='SKILL_DIRECTORY')
    send.add_argument('--allow-public-local', action='store_true')
    return parser.parse_args(argv)


def main(argv=None):
    args = arguments(argv)
    try:
        args.aliases = declared_aliases(args.alias)
        with tempfile.TemporaryDirectory(prefix='sync-skills-') as temp, ThreadPoolExecutor(max_workers=16) as downloads:
            work = Path(temp).resolve()
            catalog = work / 'catalog'
            no_hooks = work / 'empty-hooks'
            no_hooks.mkdir()
            credentials = github_credentials()
            clone_catalog(args.repo, catalog, credentials, no_hooks)
            original, entries = read_catalog(catalog / 'README.md')
            sources = Sources(work, credentials, downloads)
            if args.action == 'pull':
                result, failed = pull(args, catalog, entries, sources)
            else:
                result, failed = push(args, catalog, original, entries, sources, credentials, no_hooks)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return int(failed)
    except (OSError, SyncError, ValueError, subprocess.TimeoutExpired) as error:
        print(f'Sync failed: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
