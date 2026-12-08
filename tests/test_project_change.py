import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from aishell.cli import main
from aishell.core import AIShellError
from aishell.edit import read_edit_target, save_edit, save_project_edit


def reply(data):
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(data)}}]}


class ProjectChangeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix='aishell-change-test-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / 'tests').mkdir()
        self.test_source = self.root / 'tests/test_labels.py'
        self.test_source.write_text('# checked independently\n', encoding='utf-8')
        self.files = {'normalize.py': 'def label(value):\n    return value\n',
                      'report.py': 'def row(value):\n    return {"label": value}\n'}
        for path, content in self.files.items():
            (self.root / path).write_text(content, encoding='utf-8')
        self.args = ['--repository-session', '--cwd', str(self.root)]

    def test_discovers_two_sources_and_keeps_tests_read_only(self):
        plan = reply({'keywords': ['label', 'row']})
        change = reply({'files': [
            {'path': 'normalize.py', 'edits': [{'old': 'return value', 'new': 'return value.strip()'}]},
            {'path': 'report.py', 'edits': [{'old': '"label": value', 'new': '"label": value.strip()'}]},
        ]})
        with patch('builtins.input', side_effect=['/change 报表里的标签要去掉两侧空格', '1', '1', '/exit']), patch(
                'aishell.core._post_json', side_effect=[plan, change]) as post, patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(main(self.args), 0)
        payload = json.loads(post.call_args.args[1]['messages'][-1]['content'])
        self.assertEqual(set(payload['editable']), {'report.py', 'normalize.py'})
        self.assertEqual(set(payload['read_only']), {'tests/test_labels.py'})
        for path in self.files:
            self.assertIn('value.strip()', (self.root / path).read_text(encoding='utf-8'))
        self.assertEqual(self.test_source.read_text(encoding='utf-8'), '# checked independently\n')

    def test_failed_test_feedback_is_used_only_after_confirmation(self):
        plan = reply({'keywords': ['label']})
        proposal = reply({'files': [{'path': 'normalize.py',
                                    'edits': [{'old': 'return value', 'new': 'return value.upper()'}]}]})
        repair = reply({'files': [{'path': 'normalize.py',
                                  'edits': [{'old': 'value.upper()', 'new': 'value.strip().upper()'}]}]})
        checks = [{'status': 'passed', 'tests': 1}, {'status': 'failed', 'tests': 1, 'stderr': 'Whitespace mismatch'},
                  {'status': 'passed', 'tests': 1}]
        with patch('builtins.input', side_effect=['/change --test 规范化标签', '1', '1', '1', '/exit']), patch(
                'aishell.core._post_json', side_effect=[plan, proposal, repair]) as post, patch(
                'aishell.cli.run_python_checks', side_effect=checks) as run_tests, patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(main(self.args), 0)
        self.assertEqual(run_tests.call_count, 3)
        self.assertIn('Whitespace mismatch', post.call_args.args[1]['messages'][-1]['content'])
        self.assertIn('value.strip().upper()', (self.root / 'normalize.py').read_text(encoding='utf-8'))

    def test_plan_mode_shares_the_checklist_with_the_editor(self):
        keywords = reply({'keywords': ['label']})
        checklist = [{'behavior': 'Trim labels', 'paths': ['normalize.py'], 'verification': 'Drop outer spaces.'}]
        plan = reply({'items': checklist})
        change = reply({'files': [{'path': 'normalize.py',
                                  'edits': [{'old': 'return value', 'new': 'return value.strip()'}]}]})
        with patch('builtins.input', side_effect=['/change --plan 规范化标签', '1', '1', '/exit']), patch(
                'aishell.core._post_json', side_effect=[keywords, plan, change]) as post, patch(
                'sys.stdout', new_callable=io.StringIO):
            self.assertEqual(main(self.args), 0)
        payload = json.loads(post.call_args.args[1]['messages'][-1]['content'])
        self.assertEqual(payload['checklist'], checklist)
        self.assertIn('value.strip()', (self.root / 'normalize.py').read_text(encoding='utf-8'))

    def test_rolls_back_written_files_if_a_later_save_fails(self):
        updates = {path: b'# candidate\n' for path in self.files}
        for after_write in (False, True):
            snapshots = tuple(read_edit_target(self.root, path) for path in self.files)

            def interrupt_second(cwd, snapshot, data):
                if snapshot.path == 'report.py' and data == updates['report.py']:
                    if after_write:
                        save_edit(cwd, snapshot, data)
                    raise AIShellError('模拟写入失败')
                save_edit(cwd, snapshot, data)

            with self.subTest(after_write=after_write), patch('aishell.edit.save_edit', side_effect=interrupt_second):
                with self.assertRaisesRegex(AIShellError, '模拟写入失败'):
                    save_project_edit(self.root, snapshots, updates)
                for path, text in self.files.items():
                    self.assertEqual((self.root / path).read_text(encoding='utf-8'), text)
