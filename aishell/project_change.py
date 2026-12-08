"""Discover relevant files and verify candidate changes on an independent project copy."""

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import re
from tempfile import TemporaryDirectory

from .core import AIShellError
from .edit import MAX_PROJECT_BYTES, MAX_PROJECT_FILES, EditSnapshot, read_edit_target
from .repository import RepositorySearch
from .check_sandbox import PublicCheck, run_sandbox_checks
from .worker import safe_path


PYTHON_TEST_IMAGE = 'python:3.12-slim'
_PYTHON_TEST = PublicCheck('unittest', ('python3', '-m', 'unittest', 'discover', '-s', 'tests'), timeout=25)


@dataclass(frozen=True)
class ProjectInputs:
    editable: tuple[EditSnapshot, ...]
    references: tuple[EditSnapshot, ...]
    sources: dict[str, str]
    limited: bool


def is_test_path(path):
    entry = PurePosixPath(path.casefold())
    return (bool({'test', 'tests', '__tests__'} & set(entry.parts[:-1]))
            or entry.stem in {'test', 'tests', 'conftest'} or entry.stem.startswith('test_')
            or entry.stem.endswith(('_test', '.test', '.spec')))


def select_project_inputs(cwd, terms, *, api_key=''):
    search = RepositorySearch(cwd, api_key=api_key)
    paths = tuple(dict.fromkeys(excerpt.path for excerpt in search.find(terms).excerpts))
    if len(search.sources) <= MAX_PROJECT_FILES:
        paths = tuple(dict.fromkeys((*paths, *search.sources)))
    editable, references = [], []
    total = 0
    limited = search.limited or len(paths) < len(search.sources)
    for path in paths:
        try:
            snapshot = read_edit_target(cwd, path, max_bytes=32 * 1024)
        except AIShellError:
            limited = True
            continue
        if (api_key and api_key in snapshot.text) or len(snapshot.data) + total > MAX_PROJECT_BYTES:
            limited = True
            continue
        if snapshot.text != search.sources[path]:
            raise AIShellError(f'{path} 在查找过程中有变化，请重新发起修改。')
        total += len(snapshot.data)
        (references if is_test_path(path) else editable).append(snapshot)
    if not editable:
        raise AIShellError('没有找到可编辑的文件。可以在要求里补充功能名、函数名或文件名。')
    sources = {name: data for name, data in search.sources.items() if not api_key or api_key not in data}
    return ProjectInputs(tuple(editable), tuple(references), sources, limited)


def run_python_checks(sources, updates):
    if not any(name.startswith('tests/') and PurePosixPath(name).match('test*.py') for name in sources):
        return {'status': 'unavailable', 'reason': '未找到 tests/ 下的 Python 测试文件。'}
    try:
        in_scope = all(safe_path(name) == name for name in sources) and updates.keys() <= sources.keys()
    except ValueError:
        in_scope = False
    if not in_scope:
        raise AIShellError('测试副本包含工作目录之外的路径。')
    with TemporaryDirectory(prefix='aishell-workspace-') as directory:
        root = Path(directory) / 'project'
        root.mkdir()
        root.chmod(0o755)
        for name, contents in sources.items():
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            for parent in target.parents:
                if parent == root:
                    break
                parent.chmod(0o755)
            target.write_text(contents, encoding='utf-8')
            target.chmod(0o644)
        result = run_sandbox_checks(PYTHON_TEST_IMAGE, (_PYTHON_TEST,), updates, project=root)
    if result['status'] != 'finished':
        return result
    check = result['checks']['unittest']
    match = re.search(r'^Ran (\d+) tests? in ', check['stderr'], flags=re.MULTILINE)
    count = int(match[1]) if match else None
    return {**check, 'tests': count,
            'status': 'failed' if check['status'] == 'passed' and not count else check['status']}
