from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from aishell.core import AIShellError
from evaluation.discovery import DiscoveryUnavailable, RemoteProject, _apply, _scanned, allowed_path, select_context
from evaluation.harbor_tasks import TaskProfile


class DiscoveryTests(unittest.TestCase):
    def test_follows_python_callers_and_web_imports_before_text_decoys(self):
        sources = {
            'processing.py': 'def reconcile_invoice():\n    unrounded_invoice = 1\n    return unrounded_invoice\n',
            'adapter.py': 'from processing import reconcile_invoice as handle\ndef submit():\n    return handle()\n',
            'launch.py': 'from adapter import submit\ndef boot():\n    return submit()\n',
            'src/tax.ts': 'const quarterlyAdjustment = 0;\nexport const computeTax = () => quarterlyAdjustment;',
            'src/view.tsx': 'import { computeTax } from "./tax";\nexport const Page = computeTax;',
        }
        for number in range(30):
            sources[f'unrelated/doc{number}.md'] = 'the quarterly invoice and tax'
        selected, links = select_context(sources, 'Correct unrounded and quarterlyAdjustment')
        self.assertEqual(len(selected), 24)
        self.assertEqual(links['adapter.py'], 'processing.py')
        self.assertEqual(links['launch.py'], 'adapter.py')
        self.assertEqual(links['src/view.tsx'], 'src/tax.ts')
        self.assertEqual(TaskProfile('manifest', 'instruction', 'raw', PurePosixPath('/app')).supported_variants,
                         ('discovery',))

    def test_scanner_protects_test_assets_hidden_files_links_and_secret_content(self):
        with TemporaryDirectory() as directory:
            repo = Path(directory)
            for name in ('tests', 'solution', 'config', '.git'):
                (repo / name).mkdir()
            for path, content in {
                'core.py': 'x = 1', 'core.test.tsx': 'testing', 'tests/check.py': 'test evidence',
                'solution/answer.py': 'excluded', 'verifier.py': 'excluded', 'tests.py': 'excluded',
                '.git/hooks.py': 'hidden', 'config/app.json': '{"mode": "demo"}',
                'config/private.json': '{"api_key": "example-long-credential-1234"}',
                'package.json': '{"name": "fixture"}',
            }.items():
                (repo / path).write_text(content)
            (repo / 'link.py').symlink_to(repo / 'core.py')
            fd = os.open(repo, os.O_DIRECTORY)
            try:
                files = _scanned(fd)['files']
            finally:
                os.close(fd)
        self.assertEqual(set(files), {'core.py', 'config/app.json', 'package.json'})
        self.assertFalse(allowed_path('config/app.json', write=True))
        self.assertFalse(allowed_path('../other.py', write=True))

    def test_resolves_relative_imports_when_the_workspace_is_a_package(self):
        files = {'__init__.py': '', 'engine.py': 'def work():\n    return exclusive_keyword\n',
                 'entry.py': 'from .engine import work\ndef run():\n    return work()\n'}
        _, links = select_context(files, 'Use the exclusive keyword', package='sample')
        self.assertEqual(links, {'entry.py': 'engine.py'})

    def test_only_explicit_public_regression_file_can_be_selected_and_written(self):
        approved = ('tests/regression_test.cc',)
        original = b'// public regression case\n'
        change = {'before': sha256(original).hexdigest(), 'after': '// preserved plus new case\n'}
        with TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / 'tests').mkdir()
            (repo / 'tests' / 'hidden_tests').mkdir()
            for path in (*approved, 'tests/other.cc', 'tests/hidden_tests/private.cc', 'engine.cc'):
                (repo / path).write_bytes(original)
            fd = os.open(repo, os.O_DIRECTORY)
            try:
                self.assertNotIn(approved[0], _scanned(fd)['files'])
                files = _scanned(fd, editable_tests=approved)['files']
                self.assertEqual(set(files), {approved[0], 'engine.cc'})
                for denied in ('tests/other.cc', 'tests/hidden_tests/private.cc'):
                    with self.assertRaisesRegex(AIShellError, 'unapproved file'):
                        _apply(fd, {approved[0]: change, denied: change}, editable_tests=approved)
                    self.assertEqual((repo / approved[0]).read_bytes(), original)
                self.assertFalse(allowed_path('tests/hidden_tests/private.cc', write=True,
                                              editable_tests=('tests/hidden_tests/private.cc',)))
                self.assertEqual(_apply(fd, {approved[0]: change}, editable_tests=approved),
                                 {'written': list(approved)})
            finally:
                os.close(fd)
        files.update({f'src_{index}.cc': 'correct integer parsing' for index in range(30)})
        selected, _ = select_context(files, 'correct integer parsing', editable_tests=approved)
        self.assertIn(approved[0], selected)

    def test_stale_snapshot_stops_whole_patch_before_touching_other_file(self):
        with TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / 'primary.py').write_bytes(b'x = 1\n')
            (repo / 'guide.md').write_bytes(b'newer guide\n')
            proposed = {'primary.py': {'before': sha256(b'x = 1\n').hexdigest(), 'after': 'x = 2\n'},
                        'guide.md': {'before': sha256(b'old guide\n').hexdigest(), 'after': 'example\n'}}
            fd = os.open(repo, os.O_DIRECTORY)
            try:
                with self.assertRaisesRegex(AIShellError, 'since the source snapshot'):
                    _apply(fd, proposed)
                self.assertEqual((repo / 'primary.py').read_bytes(), b'x = 1\n')
                proposed['guide.md']['before'] = sha256(b'newer guide\n').hexdigest()
                self.assertEqual(_apply(fd, proposed), {'written': ['primary.py', 'guide.md']})
            finally:
                os.close(fd)
            self.assertEqual((repo / 'primary.py').read_bytes(), b'x = 2\n')
            self.assertEqual((repo / 'guide.md').read_bytes(), b'example\n')


class RemoteDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_interpreter_is_distinguished_from_scan_or_apply_failure(self):
        environment = SimpleNamespace(exec=AsyncMock(return_value=SimpleNamespace(return_code=127, stdout='')))
        project = RemoteProject(environment, '/app', Path('/unused'))
        with self.assertRaises(DiscoveryUnavailable):
            await project._operation('scan')
        with self.assertRaises(AIShellError) as apply_error:
            await project._operation('apply', '/tmp/patch.json')
        self.assertNotIsInstance(apply_error.exception, DiscoveryUnavailable)
        environment.exec.return_value.return_code = 1
        with self.assertRaises(AIShellError) as scan_error:
            await project._operation('scan')
        self.assertNotIsInstance(scan_error.exception, DiscoveryUnavailable)
