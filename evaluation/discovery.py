"""Inspect and edit a bounded public project tree using fixed container operations."""

import hashlib
from itertools import chain
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shlex
import sys
from uuid import uuid4
from zipfile import ZipFile

from aishell.core import AIShellError
from aishell.edit import MAX_PROJECT_BYTES, MAX_PROJECT_FILES, read_edit_target, save_project_edit
from aishell.project_change import is_test_path
from aishell.python_index import PythonIndex
from aishell.repository import ENTRY_NAMES, SKIP_DIRS, SOURCE_EXTENSIONS, _paths, _source_file
from aishell.worker import open_dir, safe_path


MAX_FILE_BYTES = 32 * 1024
MAX_SCAN_FILES = 160
MAX_SCAN_BYTES = 768 * 1024
TEST_DIRS = frozenset(('test', 'tests', '__tests__'))
PRIVATE_DIRS = SKIP_DIRS | frozenset(
    'test tests __tests__ testdata test_data fixtures solution solutions verifier verifiers hidden_tests answers'.split()
)
PRIVATE_FILES = frozenset('solution answer verifier verify reward reward-details ctrf'.split())
EDITABLE_EXTENSIONS = SOURCE_EXTENSIONS - frozenset(
    '.sh .bash .sql .yaml .yml .toml .json .jsonl .xml .gradle .txt'.split()
)
_SECRET = re.compile(
    r'-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:api[_-]?key|client[_-]?secret|password|access[_-]?token)'
    r'\s*["\']?\s*[:=]\s*["\'][A-Za-z0-9+/_.=-]{16,}', re.IGNORECASE,
)
_SECRET_NAMES = re.compile(r'(?:^|[._-])(?:secrets?|credentials?|password|passwd|token|api[_-]?key)(?:[._-]|$)')
_WORD = re.compile(r'[a-z0-9]+|[\u3400-\u9fff]{2,16}')
_CAMEL = re.compile(r'(?<=[a-z0-9])(?=[A-Z])')
_WEB_EXTENSIONS = ('.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs')
_WEB_IMPORT = re.compile(r'''\b(?:from\s+|(?:import|require)\s*\(?\s*)['"](\.[^'"\n]+)['"]''')
_HEADER = re.compile(r'^\s*#\s*include\s*"([^"\n]+)"', re.MULTILINE)
_COMMON = frozenset(
    'the and for from with this that are into within when which will have should must can not only your you '
    'task code file files run add update change tests test input output return true false none self value use using '
    'example behavior function module repository project existing expected requirement implementation'.split()
)


def allowed_path(path, *, write=False, editable_tests=()):
    try:
        if safe_path(path) != path or path == '.':
            return False
    except ValueError:
        return False
    entry = PurePosixPath(path.casefold())
    private_dirs = PRIVATE_DIRS.intersection(entry.parts[:-1])
    test_path = is_test_path(path)
    approved_test = test_path and path in editable_tests
    if approved_test:
        private_dirs -= TEST_DIRS
    if (private_dirs or entry.stem in PRIVATE_FILES or (test_path and not approved_test)
            or _SECRET_NAMES.search(entry.name) or entry.name.startswith(('dockerfile', 'docker-compose', 'compose.'))
            or not _source_file(entry.name, overview=True)):
        return False
    return not write or entry.suffix in EDITABLE_EXTENSIONS


def _scanned(fd, *, editable_tests=()):
    budget = {'visits': 0, 'limited': False}
    files = {}
    total = 0
    visited = 0
    candidates = chain(editable_tests, _paths(fd, budget, overview=True, skip_dirs=PRIVATE_DIRS))
    for path in candidates:
        if path in files or not allowed_path(path, editable_tests=editable_tests):
            continue
        if visited >= MAX_SCAN_FILES or total >= MAX_SCAN_BYTES:
            budget['limited'] = True
            break
        visited += 1
        try:
            snapshot = read_edit_target(fd, path, max_bytes=MAX_FILE_BYTES)
        except AIShellError:
            budget['limited'] = True
            continue
        if len(snapshot.data) + total > MAX_SCAN_BYTES:
            budget['limited'] = True
            continue
        if not _SECRET.search(snapshot.text):
            files[path] = snapshot.text
            total += len(snapshot.data)
    return {'files': files, 'limited': budget['limited']}


def _words(text):
    return set(_WORD.findall(_CAMEL.sub(' ', text).casefold())) - _COMMON


def _file_links(sources, package):
    prefix = f'{package}/' if package and '__init__.py' in sources else ''
    python = PythonIndex({prefix + path: text for path, text in sources.items()})
    links = {path.removeprefix(prefix): {neighbor.removeprefix(prefix) for neighbor in adjacent}
             for path, adjacent in python.file_links().items()}
    for path, text in sources.items():
        entry = PurePosixPath(path)
        if entry.suffix in _WEB_EXTENSIONS:
            groups = []
            for imported in _WEB_IMPORT.findall(text):
                base = posixpath.normpath(posixpath.join(str(entry.parent), imported))
                groups.append([base, *(base + suffix for suffix in _WEB_EXTENSIONS),
                               *(base + '/index' + suffix for suffix in _WEB_EXTENSIONS)])
        elif entry.suffix in ('.c', '.cc', '.cpp', '.h', '.hpp'):
            groups = [[posixpath.normpath(posixpath.join(str(entry.parent), header)), header, 'include/' + header]
                      for header in _HEADER.findall(text)]
        else:
            continue
        for group in groups:
            matches = (set(group) & sources.keys()) - {path}
            if len(matches) == 1:
                other = matches.pop()
                links.setdefault(path, set()).add(other)
                links.setdefault(other, set()).add(path)
    return links


def select_context(sources, instruction, *, package=None, editable_tests=()):
    """Rank text matches, then bring in connected callers and callees."""
    terms = {term for term in _words(instruction[:20000]) if len(term) >= 3 and not term.isdecimal()}
    matches = {path: _words(text) & terms for path, text in sources.items()}
    path_matches = {path: _words(path) & terms for path in sources}
    document_frequency = dict.fromkeys(terms, 1)
    for matched in matches.values():
        for term in matched:
            document_frequency[term] += 1

    def score(path):
        return (sum(10000 // document_frequency[term] for term in matches[path])
                + sum(20000 // document_frequency[term] for term in path_matches[path]))

    ranked = sorted(sources, key=lambda path: (-score(path), path.count('/'), path))
    anchors = [path for path in ranked if score(path) > 0 and allowed_path(path, write=True)][:6]
    entries = [path for path in ranked if PurePosixPath(path).name.casefold() in ENTRY_NAMES | {'__main__.py', 'cli.py'}]
    anchors = anchors or [path for path in entries if allowed_path(path, write=True)][:4]
    links = _file_links(sources, package)
    connected = {}
    frontier = anchors
    for _ in range(2):
        new = []
        for seed in frontier:
            for path in sorted(links.get(seed, ()), key=lambda name: (-score(name), name)):
                if path not in anchors and path not in connected:
                    connected[path] = seed
                    new.append(path)
        frontier = new
    approved = [path for path in editable_tests if path in sources]
    order = dict.fromkeys((*approved, *anchors, *list(connected)[:8], *entries[:3], *ranked))
    selected = []
    total = 0
    for path in order:
        size = len(sources[path].encode('utf-8'))
        if total + size <= MAX_PROJECT_BYTES:
            selected.append(path)
            total += size
        if len(selected) == MAX_PROJECT_FILES:
            break
    return selected, {path: connected[path] for path in selected if path in connected}


def _apply(fd, changes, *, editable_tests=()):
    if not isinstance(changes, dict) or not 1 <= len(changes) <= MAX_PROJECT_FILES:
        raise AIShellError('Invalid project patch scope.')
    originals, updates = [], {}
    for path, change in changes.items():
        if (not allowed_path(path, write=True, editable_tests=editable_tests)
                or not isinstance(change, dict) or set(change) != {'before', 'after'}):
            raise AIShellError('Project patch contains an unapproved file.')
        after = change['after']
        if not isinstance(after, str) or not after or '\x00' in after or _SECRET.search(after):
            raise AIShellError('Project patch contains unsupported or sensitive content.')
        data = after.encode('utf-8')
        if len(data) > MAX_FILE_BYTES:
            raise AIShellError('Project patch exceeds the file limit.')
        snapshot = read_edit_target(fd, path, max_bytes=MAX_FILE_BYTES)
        if hashlib.sha256(snapshot.data).hexdigest() != change['before']:
            raise AIShellError('Project changed since the source snapshot. No patch was applied.')
        originals.append(snapshot)
        updates[path] = data
    save_project_edit(fd, originals, updates)
    return {'written': list(updates)}


def container_main(workspace, operation, test_paths, patch_file=None):
    editable_tests = json.loads(test_paths)
    root = PurePosixPath(workspace)
    try:
        relative = root.relative_to('/app')
    except ValueError:
        raise AIShellError('Discovery only supports a project rooted under /app.') from None
    if '..' in relative.parts or str(root) != workspace:
        raise AIShellError('Invalid discovery workspace.')
    system = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        directory = open_dir(system, str(root.relative_to('/')))
        try:
            if operation == 'scan' and patch_file is None:
                result = _scanned(directory, editable_tests=editable_tests)
            elif operation == 'apply' and patch_file is not None:
                with open(patch_file, encoding='utf-8') as handle:
                    result = _apply(directory, json.load(handle), editable_tests=editable_tests)
            else:
                raise AIShellError('Unknown discovery operation.')
        finally:
            os.close(directory)
    finally:
        os.close(system)
    print(json.dumps(result, ensure_ascii=False))


def worker_bundle(destination):
    source = Path(__file__).resolve().parents[1]
    with ZipFile(destination, 'w') as archive:
        for path in sorted((source / 'aishell').glob('*.py')):
            archive.write(path, path.relative_to(source).as_posix())
        archive.writestr('evaluation/__init__.py', '')
        archive.write(__file__, 'evaluation/discovery.py')


_BOOTSTRAP = ('import sys; sys.version_info >= (3, 9) or sys.exit(78); sys.path.insert(0, sys.argv[1]); '
              'from evaluation.discovery import container_main; container_main(*sys.argv[2:])')


class DiscoveryUnavailable(AIShellError):
    """The project environment cannot run the discovery helper."""


class RemoteProject:
    def __init__(self, environment, workspace, staging, *, editable_tests=()):
        self.environment, self.workspace, self.staging = environment, str(workspace), staging
        self.editable_tests = editable_tests
        self.remote = '/tmp/aishell-discovery-' + uuid4().hex

    async def _operation(self, operation, *arguments):
        command = shlex.join(('python3', '-I', '-B', '-c', _BOOTSTRAP, self.remote + '.zip', self.workspace,
                              operation, json.dumps(self.editable_tests), *arguments))
        try:
            result = await self.environment.exec(command, cwd='/tmp', timeout_sec=25)
            if operation == 'scan' and result.return_code in (78, 126, 127):
                raise DiscoveryUnavailable('Automatic file discovery requires a runnable Python 3.9 or newer.')
            if result.return_code != 0 or not result.stdout or len(result.stdout) > 6 * MAX_SCAN_BYTES:
                raise ValueError('Operation did not produce a bounded result.')
            return json.loads(result.stdout)
        except (RuntimeError, TimeoutError, ValueError, TypeError):
            raise AIShellError(f'Container project {operation} failed. Check the workspace, Python and file permissions.') from None

    async def discover(self, instruction, api_key):
        bundle = self.staging / '.discovery.zip'
        worker_bundle(bundle)
        await self.environment.upload_file(bundle, self.remote + '.zip')
        report = await self._operation('scan')
        if (not isinstance(report, dict) or type(report.get('limited')) is not bool
                or not isinstance(report.get('files'), dict) or len(report['files']) > MAX_SCAN_FILES):
            raise AIShellError('Container returned an invalid source inventory.')
        sources = {}
        total = 0
        for path, text in report['files'].items():
            if not allowed_path(path, editable_tests=self.editable_tests) or not isinstance(text, str) or '\x00' in text:
                raise AIShellError('Container returned an invalid source file.')
            size = len(text.encode('utf-8'))
            total += size
            if size > MAX_FILE_BYTES or total > MAX_SCAN_BYTES:
                raise AIShellError('Container returned source above the scan limit.')
            if not (api_key and (api_key in path or api_key in text)) and not _SECRET.search(text):
                sources[path] = text
        paths, linked = select_context(sources, instruction, package=PurePosixPath(self.workspace).name,
                                       editable_tests=self.editable_tests)
        snapshots = {}
        for path in paths:
            target = self.staging / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(sources[path].encode('utf-8'))
            snapshots[path] = read_edit_target(self.staging, path, max_bytes=MAX_FILE_BYTES)
        editable = tuple(path for path in paths if allowed_path(path, write=True, editable_tests=self.editable_tests))
        if not editable:
            raise AIShellError('No editable application source was found within the discovered scope.')
        references = tuple(path for path in paths if path not in editable)
        return snapshots, editable, references, {
            'scanned': len(sources), 'limited': report['limited'] or len(paths) < len(sources),
            'editable': list(editable), 'read_only': list(references), 'linked_files': linked,
        }

    async def apply(self, updates, snapshots):
        payload = {path: {'before': hashlib.sha256(snapshots[path].data).hexdigest(), 'after': data.decode('utf-8')}
                   for path, data in updates.items()}
        patch = self.staging / '.discovery-patch.json'
        patch.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        await self.environment.upload_file(patch, self.remote + '.json')
        report = await self._operation('apply', self.remote + '.json')
        if report != {'written': list(updates)}:
            raise AIShellError('Container did not confirm the requested patch.')

    async def close(self):
        command = shlex.join(('rm', '-f', '--', self.remote + '.zip', self.remote + '.json'))
        try:
            await self.environment.exec(command, cwd='/tmp', timeout_sec=5)
        except (RuntimeError, TimeoutError):
            pass
