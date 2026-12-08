import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from aishell import AIShellError, Config, Session
from aishell.cli import main
from aishell.core import RetryableModelError
from test_aishell import response


def malformed_reply():
    reply = response('SEARCH_TEXT', {'path': 'alpha.txt', 'keyword': '练习'})
    reply['choices'][0]['message']['content'] += '}'
    return reply


COPY_COUNT_TASK = '复制 alpha.txt 到 results 文件夹，保持文件名，然后统计副本行数。'


class SessionTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(prefix='aishell-session-')
        self.addCleanup(t.cleanup)
        self.cwd = Path(t.name).resolve()
        (self.cwd / 'alpha.txt').write_text('a\nb\nc\n')
        self.s = Session(Config(api_key='SECRET'), self.cwd)

    def test_copy_count_workflow_uses_one_request_and_two_confirmations(self):
        (self.cwd / 'results').mkdir()
        copy = response('COPY_FILE', {'source': 'alpha.txt', 'destination': 'results/alpha.txt'})
        with patch('aishell.core._post_json', return_value=copy) as api, patch(
                'builtins.input', side_effect=['1', '1', '/exit']) as keyboard, patch(
                'sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(main(['--session', '--max-steps', '1', '--cwd', str(self.cwd),
                                   COPY_COUNT_TASK]), 0)
        self.assertEqual(api.call_count, 1)
        self.assertEqual(keyboard.call_count, 3)
        self.assertEqual((self.cwd / 'results/alpha.txt').read_bytes(), b'a\nb\nc\n')
        self.assertIn('results/alpha.txt 共 3 行', out.getvalue())
        self.assertIn('本地流程完成', out.getvalue())
        self.assertNotIn('发送结果', out.getvalue())

    def test_copy_count_workflow_disagrees_with_wrong_model_destination(self):
        wrong = response('COPY_FILE', {'source': 'alpha.txt', 'destination': 'wrong.txt'})
        with patch('aishell.core._post_json', return_value=wrong) as api, patch(
                'builtins.input', side_effect=['/exit']) as keyboard, patch(
                'sys.stderr', new_callable=io.StringIO) as err, patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(main(['--session', '--cwd', str(self.cwd), COPY_COUNT_TASK]), 0)
        self.assertEqual(api.call_count, 1)
        keyboard.assert_called_once_with('\n你：')
        self.assertIn('本步已拦截', err.getvalue())
        self.assertFalse((self.cwd / 'wrong.txt').exists())

    def test_copy_count_workflow_can_cancel_either_step(self):
        folder = self.cwd / 'results'
        folder.mkdir()
        copy = response('COPY_FILE', {'source': 'alpha.txt', 'destination': 'results/alpha.txt'})
        for keys, exists in [(['2', '/exit'], False), (['1', '2', '/exit'], True)]:
            with self.subTest(keys=keys), patch('aishell.core._post_json', return_value=copy) as api, patch(
                    'builtins.input', side_effect=keys), patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(main(['--session', '--cwd', str(self.cwd), COPY_COUNT_TASK]), 0)
                self.assertEqual(api.call_count, 1)
                self.assertEqual((folder / 'alpha.txt').exists(), exists)
                output = out.getvalue()
                self.assertNotIn('本地流程完成', output)
                if exists:
                    self.assertIn('已经复制的文件仍保留在本机', output)

    def test_copy_count_workflow_checks_counted_bytes_against_original_receipt(self):
        folder = self.cwd / 'results'
        folder.mkdir()
        copy = response('COPY_FILE', {'source': 'alpha.txt', 'destination': 'results/alpha.txt'})
        keys = iter(['1', '1', '/exit'])

        def keyboard(prompt):
            answer = next(keys)
            if answer == '1' and (folder / 'alpha.txt').exists():
                # 保持行数相同，确认程序比较内容而非只看行数。
                (folder / 'alpha.txt').write_bytes(b'w\nx\ny\n')
            return answer

        with patch('aishell.core._post_json', return_value=copy), patch(
                'builtins.input', side_effect=keyboard), patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(main(['--session', '--cwd', str(self.cwd), COPY_COUNT_TASK]), 0)
        self.assertIn('未通过内容比对', out.getvalue())
        self.assertNotIn('本地流程完成', out.getvalue())

    def test_copy_count_workflow_with_existing_target_stops_before_confirmation(self):
        (self.cwd / 'results').mkdir()
        target = self.cwd / 'results/alpha.txt'
        target.write_bytes(b'KEEP')
        copy = response('COPY_FILE', {'source': 'alpha.txt', 'destination': 'results/alpha.txt'})
        with patch('aishell.core._post_json', return_value=copy), patch(
                'builtins.input', side_effect=['/exit']) as keyboard, patch(
                'sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(main(['--session', '--cwd', str(self.cwd), COPY_COUNT_TASK]), 0)
        keyboard.assert_called_once_with('\n你：')
        self.assertEqual(target.read_bytes(), b'KEEP')
        self.assertIn('目标已存在', out.getvalue())

    def test_cli_feedback_choices_and_budget(self):
        from aishell.cli import run_session
        for budget, choices, expected_requests, previews in [
                (1, [], 1, 0), (2, [''], 1, 0),
                (2, ['4', '3', '2'], 1, 1), (2, ['SEN', '?', 'SEND'], 2, 1),
                (2, ['3', '1'], 2, 1)]:
            replies = [response('LIST_FILES'), response(None, {}, 'done')]
            inputs = ['EXE', '1'] + choices + ['/exit']
            with self.subTest(choices=choices, budget=budget), patch(
                    'aishell.core._post_json', side_effect=replies) as api, patch(
                    'builtins.input', side_effect=inputs) as keyboard, patch(
                    'sys.stdout', new_callable=io.StringIO) as output:
                self.assertEqual(run_session(self.s.config, self.cwd, requirement='列文件',
                                             max_steps=budget), 0)
                self.assertEqual(api.call_count, expected_requests)
                self.assertEqual(keyboard.call_count, len(inputs))
                self.assertEqual(output.getvalue().count('[文件] alpha.txt'), 1)
                self.assertEqual(output.getvalue().count('即将分享给模型的反馈'), previews)
                if expected_requests == 2:
                    sent = api.call_args.args[1]['messages'][-1]['content']
                    self.assertIn(sent, output.getvalue())

    def test_format_retry_recovers_local_search_with_one_confirmation(self):
        (self.cwd / 'alpha.txt').write_text('开头\n完成练习\n第三行\n继续练习\n', encoding='utf-8')
        result = response('SEARCH_TEXT', {'path': 'alpha.txt', 'keyword': '练习'})
        malformed = malformed_reply()
        with patch('aishell.core._post_json', side_effect=[malformed, result]) as api, patch(
                'builtins.input', side_effect=['1', '/exit']) as keyboard, patch(
                'sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(main(['--session', '--max-steps', '2', '--cwd', str(self.cwd),
                                   '在 alpha.txt 里查找“练习”。']), 0)
        self.assertEqual(api.call_count, 2)
        first, retry = [call.args[1]['messages'] for call in api.call_args_list]
        self.assertEqual(retry[1:], first[1:])
        self.assertIn('上次回复无法解析', retry[0]['content'])
        self.assertEqual(keyboard.call_count, 2)
        self.assertIn('正在重新请求一次', out.getvalue())
        self.assertIn('本地答案', out.getvalue())
        self.assertIn('行号：2、4', out.getvalue())

    def test_format_retry_is_bounded_by_budget_and_attempts(self):
        for budget, expected in [(1, 1), (2, 2), (8, 2)]:
            session = Session(self.s.config, self.cwd, max_steps=budget)
            with self.subTest(budget=budget), patch('aishell.core._post_json', return_value=malformed_reply()) as api:
                with self.assertRaisesRegex(AIShellError, '有效 JSON'):
                    session.suggest('查找文字')
                self.assertEqual(api.call_count, expected)
                self.assertEqual(session.requests, expected)
                with self.assertRaises(AIShellError):
                    session.execute(confirmed=True)

    def test_format_retry_after_write_reuses_only_approved_feedback(self):
        replies = [response('CREATE_FILE', {'path': 'new.txt'}), malformed_reply(),
                   response('LIST_FILES', status='verify'), malformed_reply()]
        with patch('aishell.core._post_json', side_effect=replies) as api:
            self.s.suggest('创建并核对新文件')
            self.s.execute(confirmed=True)
            self.s.share_feedback(approved=True, mode='compact')
            self.assertEqual(self.s.suggest().status, 'verify')
            failed = api.call_args_list[1].args[1]['messages']
            retry = api.call_args_list[2].args[1]['messages']
            self.assertEqual(failed[1:], retry[1:])
            self.assertEqual(json.loads(retry[-1]['content'])['result']['path'], 'new.txt')
            self.assertTrue((self.cwd / 'new.txt').is_file())
            self.s.execute(confirmed=True)
            self.s.share_feedback(approved=True, mode='compact')
            with self.assertRaisesRegex(AIShellError, '有效 JSON'):
                self.s.suggest()
            self.assertEqual(api.call_count, 4)

    def test_format_retry_requires_a_valid_operation_and_parameters(self):
        bad_plan = response('UNSUPPORTED', {'path': '.'})
        for replies in ([bad_plan], [malformed_reply(), bad_plan]):
            with self.subTest(calls=len(replies)), patch('aishell.core._post_json', side_effect=replies) as api:
                with self.assertRaisesRegex(AIShellError, '不支持的操作'):
                    self.s.suggest('测试操作')
                self.assertEqual(api.call_count, len(replies))
                with self.assertRaises(AIShellError):
                    self.s.execute(confirmed=True)

    def test_multistep_copy_verify_done(self):
        replies = [response('CREATE_DIRECTORY', {'path': 'results'}),
                   response('COPY_FILE', {'source': 'alpha.txt', 'destination': 'results/alpha.txt'}),
                   response('COUNT_LINES', {'path': 'results/alpha.txt'}, 'verify'), response(None, {}, 'done')]
        with patch('aishell.core._post_json', side_effect=replies) as api:
            for i in range(3):
                self.s.suggest('复制并检查' if i == 0 else None)
                self.assertEqual(self.s.execute(confirmed=True).exit_code, 0)
                self.s.share_feedback(approved=True)
            self.assertEqual(self.s.suggest().status, 'done')
        self.assertIn('operation_verified', json.dumps(api.call_args.args[1]))
        self.assertEqual((self.cwd / 'results/alpha.txt').read_text(), 'a\nb\nc\n')

    def test_no_done_without_verification_and_verify_cannot_write(self):
        for reply in [response(None, {}, 'done'), response('CREATE_FILE', {'path': 'new'}, 'verify')]:
            with patch('aishell.core._post_json', return_value=reply), self.assertRaises(AIShellError):
                self.s.suggest('做任务')
        self.assertFalse((self.cwd / 'new').exists())

    def test_output_consent_and_memory(self):
        (self.cwd / 'alpha.txt').write_text('PRIVATE_CONTENT')
        with patch('aishell.core._post_json', side_effect=[response('READ_TEXT', {'path': 'alpha.txt'}), response('LIST_FILES')]) as api:
            self.s.suggest('看文本');self.s.execute(confirmed=True)
            with self.assertRaises(AIShellError):self.s.share_feedback()
            self.s.stop_step();self.s.suggest('看目录')
        self.assertNotIn('PRIVATE_CONTENT', json.dumps(api.call_args.args[1]))

    def test_budget_no_reexecution_and_truncated_verification(self):
        self.s = Session(Config(), self.cwd, max_steps=1)
        with patch('aishell.core._post_json', return_value=response('LIST_FILES', status='verify')) as api:
            self.s.suggest('检查');self.s.execute(confirmed=True, output_limit=4)
            with self.assertRaises(AIShellError):self.s.execute(confirmed=True)
            self.s.share_feedback(approved=True)
            self.assertFalse(self.s._verified)
            with self.assertRaises(AIShellError):self.s.suggest()
            self.assertEqual(api.call_count, 1)

    def test_clarification_reset_and_rejected_raw_shell(self):
        with patch('aishell.core._post_json', return_value=response(None, {}, 'needs_clarification')):
            self.assertEqual(self.s.suggest('整理一下').status, 'needs_clarification')
        self.s.reset();self.assertFalse(self.s._history)
        raw={'choices':[{'finish_reason':'stop','message':{'content':json.dumps({'status':'ready','command':'pwd','explanation':'x','risks':[]})}}]}
        with patch('aishell.core._post_json', return_value=raw), self.assertRaises(AIShellError):
            self.s.suggest('列出目录')

    def test_real_error_can_be_shared(self):
        # 二进制文件通过路径预检，但执行会给出真实的解码错误。
        (self.cwd / 'binary').write_bytes(b'\xff')
        with patch('aishell.core._post_json', side_effect=[response('READ_TEXT', {'path': 'binary'}), response(None, {}, 'needs_clarification')]) as api:
            self.s.suggest('查看文件');r=self.s.execute(confirmed=True)
            self.assertNotEqual(r.exit_code, 0);self.s.share_feedback(approved=True);self.s.suggest()
        self.assertIn('操作失败', api.call_args.args[1]['messages'][-1]['content'])

    def test_cli_session_with_followup(self):
        replies=[response('CREATE_DIRECTORY', {'path': 'results'}),response('LIST_FILES', status='verify'),
                 response(None, {}, 'done'),response('COUNT_LINES', {'path': 'alpha.txt'}, 'verify'),response(None, {}, 'done')]
        with patch('aishell.core._post_json', side_effect=replies), patch('sys.stdin',io.StringIO('EXECUTE\nSEND\nEXECUTE\nSEND\n统计alpha行数\nEXECUTE\nSEND\n/exit\n')), patch('sys.stdout',new_callable=io.StringIO) as out:
            self.assertEqual(main(['--session','--cwd',str(self.cwd),'创建目录']),0)
        self.assertIn('模型根据检查结果判断完成',out.getvalue())
        self.assertTrue((self.cwd/'results').is_dir())

    def test_successful_ready_queries_can_finish_without_repeating(self):
        for action, params in [('LIST_FILES', {'path': '.'}),
                               ('FIND_FILES', {'path': '.', 'pattern': '*.txt'}),
                               ('READ_TEXT', {'path': 'alpha.txt'}),
                               ('COUNT_LINES', {'path': 'alpha.txt'})]:
            self.s.reset()
            with self.subTest(action=action), patch('aishell.core._post_json', side_effect=[
                    response(action, params), response(None, {}, 'done')]) as api:
                self.s.suggest('查询文件')
                self.assertEqual(self.s.execute(confirmed=True).exit_code, 0)
                self.s.share_feedback(approved=True)
                self.assertEqual(self.s.suggest().status, 'done')
                self.assertEqual(api.call_count, 2)

    def test_successful_write_still_needs_read_check(self):
        with patch('aishell.core._post_json', side_effect=[
                response('CREATE_FILE', {'path': 'new.txt'}), response(None, {}, 'done')]):
            self.s.suggest('创建文件')
            self.assertEqual(self.s.execute(confirmed=True).exit_code, 0)
            self.s.share_feedback(approved=True)
            with self.assertRaises(AIShellError):
                self.s.suggest()

    def test_failed_ready_read_cannot_finish(self):
        (self.cwd / 'binary').write_bytes(b'\xff')
        with patch('aishell.core._post_json', side_effect=[
                response('READ_TEXT', {'path': 'binary'}), response(None, {}, 'done')]):
            self.s.suggest('查看文本')
            self.assertNotEqual(self.s.execute(confirmed=True).exit_code, 0)
            self.s.share_feedback(approved=True)
            with self.assertRaises(AIShellError):
                self.s.suggest()

    def test_explicit_queries_answer_locally(self):
        (self.cwd / '学习笔记 1.txt').write_text('第一行\n第二行\n第三行\n', encoding='utf-8')
        cases = [('列出当前目录里的文件。', response('LIST_FILES'), '[文件] alpha.txt'),
                 ('统计 alpha.txt 的行数', response('COUNT_LINES', {'path': 'alpha.txt'}),
                  'alpha.txt 共 3 行'),
                 ('请统计 “学习笔记 1.txt” 的行数',
                  response('COUNT_LINES', {'path': '学习笔记 1.txt'}), '学习笔记 1.txt 共 3 行'),
                 ('预览 `alpha.txt` 的前 2 行',
                  response('READ_TEXT', {'path': 'alpha.txt', 'lines': 2}), 'a\nb\n'),
                 ('在 alpha.txt 里查找“b”',
                  response('SEARCH_TEXT', {'path': 'alpha.txt', 'keyword': 'b'}), '行号：2')]
        for requirement, reply, expected in cases:
            with self.subTest(requirement=requirement), patch(
                    'aishell.core._post_json', return_value=reply) as api, patch(
                    'builtins.input', side_effect=['EXECUTE', '/exit']) as keyboard, patch(
                    'sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(main(['--session', '--cwd', str(self.cwd), requirement]), 0)
                self.assertEqual(api.call_count, 1)
                self.assertEqual(keyboard.call_count, 2)
                self.assertIn('本地答案', out.getvalue())
                self.assertIn(expected, out.getvalue())
                self.assertNotIn('供模型总结或建议下一步', out.getvalue())

    def test_cli_multi_step_task_waits_for_feedback(self):
        with patch('aishell.core._post_json', side_effect=[
                response('LIST_FILES'), response('COUNT_LINES', {'path': 'alpha.txt'}),
                response(None, {}, 'done')]) as api, \
                patch('sys.stdin', io.StringIO('EXECUTE\nSEND\nEXECUTE\nSEND\n/exit\n')), \
                patch('sys.stdout', new_callable=io.StringIO) as out, \
                patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(main(['--session', '--cwd', str(self.cwd),
                                   '列出当前目录里的文件，然后统计 alpha.txt 的行数。']), 0)
        self.assertEqual(api.call_count, 3)
        self.assertNotIn('本地答案', out.getvalue())
        self.assertIn('模型根据检查结果判断完成', out.getvalue())
        self.assertIn('alpha.txt 共 3 行', out.getvalue())
        self.assertEqual(err.getvalue(), '')

    def test_simple_query_requires_matching_target_and_complete_result(self):
        cases = [('列出当前目录里的文件。', response('LIST_FILES'), 4),
                 ('统计 `binary` 的行数', response('COUNT_LINES', {'path': 'binary'}), None)]
        (self.cwd / 'binary').write_bytes(b'\xff')
        for requirement, reply, limit in cases:
            with self.subTest(requirement=requirement), patch('aishell.core._post_json', return_value=reply):
                self.s.suggest(requirement)
                self.s.execute(confirmed=True, output_limit=limit)
                self.assertFalse(self.s.can_answer_locally(requirement))

    def test_explicit_query_mismatch_never_reaches_execution_confirmation(self):
        cases = [('统计 beta.txt 的行数', response('COUNT_LINES', {'path': 'alpha.txt'})),
                 ('预览 alpha.txt 的前 2 行', response('READ_TEXT', {'path': 'alpha.txt', 'lines': 20})),
                 ('列出当前目录里的文件', response('CREATE_FILE', {'path': 'new.txt'}))]
        for requirement, reply in cases:
            with self.subTest(requirement=requirement), patch('aishell.core._post_json', return_value=reply), \
                    patch('builtins.input', side_effect=['/exit']) as keyboard, \
                    patch('sys.stdout', new_callable=io.StringIO) as out, \
                    patch('sys.stderr', new_callable=io.StringIO) as err:
                self.assertEqual(main(['--session', '--cwd', str(self.cwd), requirement]), 0)
                keyboard.assert_called_once_with('\n你：')
                self.assertNotIn('准备操作', out.getvalue())
                self.assertIn('本步已拦截', err.getvalue())
        self.assertFalse((self.cwd / 'new.txt').exists())

    def test_cli_can_share_status_without_text_and_rejects_completion(self):
        (self.cwd / 'alpha.txt').write_text('UNSHARED_BODY')
        replies = [response('READ_TEXT', {'path': 'alpha.txt'}), response(None, {}, 'done')]
        with patch('aishell.core._post_json', side_effect=replies) as api, patch(
                'sys.stdin', io.StringIO('1\n3\n4\n/exit\n')), patch(
                'sys.stdout', new_callable=io.StringIO) as out, patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(main(['--session', '--cwd', str(self.cwd), '请解释 alpha.txt 的内容']), 0)
        sent = api.call_args.args[1]['messages'][-1]['content']
        self.assertIn(sent, out.getvalue())
        self.assertNotIn('UNSHARED_BODY', json.dumps(api.call_args.args[1]))
        self.assertTrue(json.loads(sent)['text_withheld'])
        self.assertIn('尚不能确认完成', err.getvalue())

    def test_compact_feedback_preserves_structured_entries_and_copy_check(self):
        with patch('aishell.core._post_json', side_effect=[
                response('COPY_FILE', {'source': 'alpha.txt', 'destination': 'copy.txt'}),
                response('LIST_FILES', status='verify'), response(None, {}, 'done')]) as api:
            self.s.suggest('复制并检查')
            self.s.execute(confirmed=True)
            full = self.s.feedback_preview()
            compact = self.s.feedback_preview(mode='compact')
            self.assertLess(len(compact), len(full))
            self.assertIn('sha256', full)
            self.assertNotIn('sha256', compact)
            self.assertTrue(json.loads(compact)['result']['content_verified'])
            self.s.share_feedback(approved=True, mode='compact')
            self.s.suggest()
            self.s.execute(confirmed=True)
            self.assertEqual(api.call_args.args[1]['messages'][-1]['content'], compact)
            self.assertEqual(json.loads(self.s.feedback_preview(mode='compact'))['pending_checks'], [])
            self.s.share_feedback(approved=True, mode='compact')
            self.assertEqual(self.s.suggest().status, 'done')

    def test_large_feedback_keeps_valid_json_and_complete_entries(self):
        for index in range(100):
            (self.cwd / ('file%02d_' % index + 'x' * 100)).touch()
        with patch('aishell.core._post_json', return_value=response('LIST_FILES')):
            self.s.suggest('查看内容')
            self.s.execute(confirmed=True)
        observation = json.loads(self.s.feedback_preview(mode='compact'))
        self.assertTrue(observation['feedback_truncated'])
        self.assertGreater(observation['result']['count'], len(observation['result']['entries']))
        self.assertGreater(len(observation['result']['entries']), 0)
        for entry in observation['result']['entries']:
            self.assertTrue((self.cwd / entry['path']).is_file())

    def test_cli_retry_reuses_shared_feedback_without_repeating_write(self):
        replies = [response('CREATE_FILE', {'path': 'new.txt'}), RetryableModelError('临时失败'),
                   response('LIST_FILES', status='verify'), response(None, {}, 'done')]
        with patch('aishell.core._post_json', side_effect=replies) as api, patch(
                'builtins.input', side_effect=['EXECUTE', 'SEND', '/retry', 'EXECUTE', 'SEND', '/exit']), \
                patch('sys.stdout', new_callable=io.StringIO) as out, patch('sys.stderr', new_callable=io.StringIO):
            self.assertEqual(main(['--session', '--cwd', str(self.cwd), '创建并检查新文件']), 0)
        self.assertEqual(api.call_count, 4)
        self.assertEqual(api.call_args_list[1].args[1], api.call_args_list[2].args[1])
        self.assertTrue((self.cwd / 'new.txt').is_file())
        self.assertEqual(out.getvalue().count('创建类型：空文件'), 1)
        self.assertIn('模型根据检查结果判断完成', out.getvalue())

    def test_unrelated_read_cannot_verify_new_target(self):
        replies = [response('CREATE_DIRECTORY', {'path': 'created'}),
                   response('COUNT_LINES', {'path': 'alpha.txt'}, 'verify'), response(None, {}, 'done')]
        with patch('aishell.core._post_json', side_effect=replies):
            for i in range(2):
                self.s.suggest('创建并检查目录' if i == 0 else None)
                self.s.execute(confirmed=True)
                self.s.share_feedback(approved=True)
            with self.assertRaisesRegex(AIShellError, 'created'):
                self.s.suggest()

    def test_all_created_targets_must_be_checked(self):
        replies = [response('CREATE_DIRECTORY', {'path': 'one'}),
                   response('CREATE_DIRECTORY', {'path': 'two'}),
                   response('LIST_FILES', {'path': 'one'}, 'verify'),
                   response('LIST_FILES', {'path': '.'}, 'verify'), response(None, {}, 'done')]
        with patch('aishell.core._post_json', side_effect=replies):
            for i in range(4):
                self.s.suggest('创建两个目录并检查' if i == 0 else None)
                self.s.execute(confirmed=True)
                preview = json.loads(self.s.feedback_preview())
                if i == 2:
                    self.assertEqual(preview['pending_checks'], [{'path': 'two', 'type': 'directory'}])
                self.s.share_feedback(approved=True)
            self.assertEqual(self.s.suggest().status, 'done')

    def test_pending_checks_preview_has_no_side_effect(self):
        with patch('aishell.core._post_json', return_value=response('CREATE_FILE', {'path': 'new.txt'})):
            self.s.suggest('创建文件')
            self.s.execute(confirmed=True)
        first = self.s.feedback_preview()
        self.assertEqual(first, self.s.feedback_preview())
        self.assertEqual(self.s._unverified_targets, {})
        self.s.share_feedback(approved=True)
        self.assertEqual(self.s._unverified_targets, {'new.txt': 'file'})

    def test_create_text_preview_and_search_verification(self):
        task = '新建 notes.txt，写入今天完成练习，然后查找练习。'
        text = '今天完成练习\n'
        replies = [response('CREATE_TEXT', {'path': 'notes.txt', 'text': text}),
                   response('SEARCH_TEXT', {'path': 'notes.txt', 'keyword': '练习'}, 'verify'),
                   response(None, {}, 'done')]
        with patch('aishell.core._post_json', side_effect=replies) as api, patch(
                'sys.stdin', io.StringIO('1\n1\n1\n1\n/exit\n')), patch(
                'sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(main(['--session', '--cwd', str(self.cwd), task]), 0)
        self.assertEqual((self.cwd / 'notes.txt').read_bytes(), text.encode('utf-8'))
        first_feedback = json.loads(api.call_args_list[1].args[1]['messages'][-1]['content'])
        self.assertEqual(first_feedback['parameters'], {'path': 'notes.txt'})
        self.assertEqual(first_feedback['pending_checks'], [{'path': 'notes.txt', 'type': 'file'}])
        self.assertTrue(first_feedback['result']['content_verified'])
        self.assertIn('----- 待写入内容开始 -----\n' + text, out.getvalue())
        self.assertLess(out.getvalue().index('待写入内容开始'), out.getvalue().index('1. 在本机执行'))
        self.assertIn('模型根据检查结果判断完成', out.getvalue())


if __name__ == '__main__': unittest.main()
