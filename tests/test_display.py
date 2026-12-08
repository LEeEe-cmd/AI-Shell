import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aishell import parse_plan, ExecutionResult
from aishell.cli import show_plan, show_result, main
from aishell.display import show_feedback, visible


class DisplayTests(unittest.TestCase):
    def test_default_plan_is_readable_and_verbose_keeps_actual_command(self):
        with tempfile.TemporaryDirectory() as directory:
            p = parse_plan(json.dumps({'status': 'ready', 'action': 'LIST_FILES',
                                      'parameters': {'path': '.'}, 'explanation': '查看目录'}), directory)
            with patch('sys.stdout', new_callable=io.StringIO) as output:
                show_plan(p)
                self.assertIn('列出目录 [LIST_FILES]', output.getvalue())
                self.assertNotIn('worker.py', output.getvalue())
            with patch('sys.stdout', new_callable=io.StringIO) as output:
                show_plan(p, verbose=True)
                self.assertIn(p.command, output.getvalue())

    def test_results_keep_files_types_and_counts(self):
        stdout = json.dumps({'action': 'LIST_FILES', 'result': {
            'entries': [{'path': 'a.txt', 'type': 'file'}, {'path': 'folder', 'type': 'directory'}],
            'count': 2}, 'operation_verified': True})
        with patch('sys.stdout', new_callable=io.StringIO) as output:
            show_result(ExecutionResult(stdout, '', 0, 0.1, 'completed'))
            text = output.getvalue()
        self.assertIn('[文件] a.txt', text)
        self.assertIn('[目录] folder', text)
        self.assertIn('共 2 项', text)
        self.assertIn('执行结果：成功', text)

    def test_feedback_still_shows_content_metadata_and_pending_targets(self):
        content = json.dumps({'type': 'execution_observation', 'step': 'ready',
                              'action': 'READ_TEXT', 'parameters': {'path': 'a.txt'},
                              'cwd': '/example', 'status': 'completed', 'exit_code': 0,
                              'stdout': 'PRIVATE_TO_REVIEW', 'stderr': 'ERROR_TO_REVIEW',
                              'execution_truncated': False, 'feedback_truncated': False,
                              'pending_checks': [{'path': 'new.txt', 'type': 'file'}]})
        with patch('sys.stdout', new_callable=io.StringIO) as output:
            show_feedback(content)
            text = output.getvalue()
        for expected in ['PRIVATE_TO_REVIEW', 'ERROR_TO_REVIEW', 'new.txt', 'a.txt', '/example', 'READ_TEXT']:
            self.assertIn(expected, text)
        self.assertEqual(visible('\x1b[2J'), '\\u001b[2J')

    def test_actions_command_never_calls_model(self):
        with patch('aishell.core._post_json') as api, patch('sys.stdout', new_callable=io.StringIO) as output:
            self.assertEqual(main(['--list-actions']), 0)
            with patch('sys.stdin', io.StringIO('/exit\n')):
                self.assertEqual(main(['--session', '--cwd', tempfile.gettempdir(), '/actions']), 0)
        api.assert_not_called()
        self.assertIn('COPY_FILE', output.getvalue())
