import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aishell import AIShellError, Config, Session, generate_plan
from aishell.cli import main
from aishell.instructions import parse_instruction
from aishell.planner import generate_task_plan
from test_aishell import response


def plan_response(steps):
    content = json.dumps({'status': 'ready', 'steps': steps, 'explanation': '测试计划'})
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': content}}]}


def step(action, **parameters):
    return {'action': action, 'parameters': parameters, 'explanation': '测试步骤'}


class InstructionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='aishell-instruction-test-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / 'alpha.txt').write_bytes('一\n两\n'.encode('utf-8'))

    def test_only_task_wide_unquoted_language_counts_as_read_only(self):
        for text in ('全程只读，统计 alpha.txt 的行数。', '统计 alpha.txt 的行数，别改动任何文件。',
                     '以只读模式统计 alpha.txt 的行数', '列出当前目录，不要创建或修改任何文件。'):
            with self.subTest(text=text):
                self.assertTrue(parse_instruction(text).read_only)
        for text in ('写入“不要修改任何文件”', '写入 \x60全程只读\x60', '写入"先统计，不要修改任何文件。"',
                     '不要覆盖已有文件，生成新表。', '不要修改原文件，生成副本。',
                     '不要修改“说明”文件，生成新表。', '不要只读，导出新表。'):
            with self.subTest(text=text):
                self.assertFalse(parse_instruction(text).read_only)

    def test_read_only_blocks_a_valid_write_before_single_command_confirmation(self):
        with patch('aishell.core._post_json', return_value=response('CREATE_FILE', {'path': 'wrong.txt'})) as post:
            with self.assertRaisesRegex(AIShellError, '全程只读'):
                generate_plan('统计 alpha.txt 的行数，不要修改任何文件。', self.root, Config())
        self.assertIn('明确要求全程只读', post.call_args.args[1]['messages'][0]['content'])
        self.assertFalse((self.root / 'wrong.txt').exists())

    def test_explicit_read_with_constraint_keeps_the_file_and_arguments_bound(self):
        command = '以只读模式统计 alpha.txt 的行数。'
        for path, blocked in (('alpha.txt', False), ('beta.txt', True)):
            keys = ['/exit'] if blocked else ['1', '/exit']
            with self.subTest(path=path), patch(
                    'aishell.core._post_json', return_value=response('COUNT_LINES', {'path': path})) as post, patch(
                    'builtins.input', side_effect=keys) as keyboard, patch(
                    'sys.stdout', new_callable=io.StringIO) as out, patch('sys.stderr', new_callable=io.StringIO) as err:
                self.assertEqual(main(['--session', '--cwd', str(self.root), command]), 0)
            self.assertEqual(post.call_count, 1)
            self.assertEqual(keyboard.call_count, len(keys))
            if blocked:
                self.assertIn('本步已拦截', err.getvalue())
            else:
                self.assertIn('alpha.txt 共 2 行', out.getvalue())

    def test_read_only_persists_to_the_next_model_step_but_not_the_next_task(self):
        session = Session(Config(), self.root)
        replies = [response('COUNT_LINES', {'path': 'alpha.txt'}),
                   response('CREATE_FILE', {'path': 'wrong.txt'}),
                   response('CREATE_FILE', {'path': 'allowed.txt'})]
        with patch('aishell.core._post_json', side_effect=replies) as post:
            session.suggest('全程只读，先统计 alpha.txt 的行数，再列目录。')
            session.execute(confirmed=True)
            session.share_feedback(approved=True)
            with self.assertRaisesRegex(AIShellError, '全程只读'):
                session.suggest()
            session.suggest('新建 allowed.txt，不要覆盖已有文件。')
            session.execute(confirmed=True)
        self.assertIn('明确要求全程只读', post.call_args_list[1].args[1]['messages'][0]['content'])
        self.assertNotIn('明确要求全程只读', post.call_args_list[2].args[1]['messages'][0]['content'])
        self.assertTrue((self.root / 'allowed.txt').exists())
        self.assertFalse((self.root / 'wrong.txt').exists())

    def test_complete_plan_checks_both_branches_and_export_before_execution(self):
        condition = {
            'condition': {'left': {'step': 1, 'field': 'lines'}, 'operator': 'gt', 'right': 0},
            'then': [step('LIST_FILES', path='.')],
            'else': [step('CREATE_FILE', path='wrong.txt')],
            'explanation': '未选择的分支仍需校验',
        }
        plan_cases = [
            [step('COUNT_LINES', path='alpha.txt'), condition],
            [step('FIND_FILES', path='.', pattern='*.txt'), step('BATCH_SEARCH', from_step=1, keyword='文字'),
             step('EXPORT_CSV', from_step=2, path='summary.csv')],
        ]
        for steps in plan_cases:
            with self.subTest(steps=steps), patch('aishell.core._post_json', return_value=plan_response(steps)):
                with self.assertRaisesRegex(AIShellError, '全程只读'):
                    generate_task_plan('本次任务全程只读，检查文件。', self.root, Config())
        self.assertEqual({path.name for path in self.root.iterdir()}, {'alpha.txt'})

    def test_edit_conflict_stops_before_sending_the_file(self):
        with patch('aishell.core._post_json') as post, patch(
                'builtins.input', side_effect=['/exit']), patch(
                'sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(main(['--repository-session', '--cwd', str(self.root),
                                   '/edit alpha.txt 添加说明，全程只读。']), 0)
        post.assert_not_called()
        self.assertIn('全程只读', err.getvalue())

    def test_repository_exact_query_uses_local_worker_with_no_api_calls(self):
        for extra, file, keys in (([], 'alpha.txt', ['1', '/exit']),
                                  (['--preview'], 'alpha.txt', ['/exit']),
                                  ([], 'missing.txt', ['/exit'])):
            task = f'以只读模式统计 {file} 的行数。'
            with self.subTest(extra=extra, file=file), patch('aishell.core._post_json') as post, patch(
                    'builtins.input', side_effect=keys) as keyboard, patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(main(['--repository-session', '--cwd', str(self.root), *extra, task]), 0)
            post.assert_not_called()
            self.assertEqual(keyboard.call_count, len(keys))
            self.assertEqual('alpha.txt 共 2 行' in out.getvalue(), len(keys) == 2)
            self.assertEqual('本地拒绝原因' in out.getvalue(), file == 'missing.txt')
