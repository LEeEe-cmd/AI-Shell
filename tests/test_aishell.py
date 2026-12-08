import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch, MagicMock
from aishell import AIShellError, Config, generate_plan, parse_plan, execute_plan, check_risks
from aishell.cli import main
from aishell.core import RetryableModelError, _post_json, compile_plan


def response(action='LIST_FILES', parameters=None, status='ready'):
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({
        'status': status, 'action': action, 'parameters': parameters if parameters is not None else {'path': '.'},
        'explanation': '测试说明'})}}]}


class RegistryTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(prefix='aishell-registry-')
        self.addCleanup(t.cleanup)
        self.cwd = Path(t.name).resolve()
        (self.cwd / 'alpha.txt').write_text('a\nb\nc\n')
        (self.cwd / 'hello.py').write_text('print(1)\n')

    def plan(self, action='LIST_FILES', parameters=None, status='ready'):
        return parse_plan(response(action, parameters, status)['choices'][0]['message']['content'], self.cwd, session=True)

    def run_action(self, action, params):
        result = execute_plan(self.plan(action, params), confirmed=True)
        self.assertEqual(result.exit_code, 0, result.stderr)
        return json.loads(result.stdout)['result']

    def test_all_nine_operations(self):
        self.assertEqual(self.run_action('LIST_FILES', {'path': '.'})['count'], 2)
        self.assertEqual(self.run_action('FIND_FILES', {'path': '.', 'pattern': '*.py'})['entries'], ['hello.py'])
        self.assertEqual(self.run_action('READ_TEXT', {'path': 'alpha.txt', 'lines': 1})['text'], 'a\n')
        self.assertEqual(self.run_action('COUNT_LINES', {'path': 'alpha.txt'})['lines'], 3)
        self.run_action('CREATE_DIRECTORY', {'path': 'results'})
        self.run_action('CREATE_FILE', {'path': 'results/new.txt'})
        r = self.run_action('COPY_FILE', {'source': 'alpha.txt', 'destination': 'results/alpha.txt'})
        self.assertTrue(r['content_verified'])
        self.assertEqual((self.cwd / 'results/alpha.txt').read_text(), 'a\nb\nc\n')
        text = '第一行\na+b a+b\nAA+B\na+b'
        created = self.run_action('CREATE_TEXT', {'path': 'results/笔记.md', 'text': text})
        self.assertTrue(created['content_verified'])
        self.assertEqual(created['bytes'], len(text.encode('utf-8')))
        self.assertEqual((self.cwd / 'results/笔记.md').read_bytes(), text.encode('utf-8'))
        matches = self.run_action('SEARCH_TEXT', {'path': 'results/笔记.md', 'keyword': 'a+b'})
        self.assertEqual(matches['count'], 2)
        self.assertEqual(matches['line_numbers'], [2, 4])

    def test_search_counts_all_matches_but_limits_list(self):
        (self.cwd / 'many.txt').write_text('repeat\n' * 205, encoding='utf-8')
        matches = self.run_action('SEARCH_TEXT', {'path': 'many.txt', 'keyword': 'repeat'})
        self.assertEqual(matches['count'], 205)
        self.assertEqual(matches['line_numbers'], list(range(1, 201)))
        matches = self.run_action('SEARCH_TEXT', {'path': 'many.txt', 'keyword': 'absent'})
        self.assertEqual(matches['count'], 0)
        self.assertEqual(matches['line_numbers'], [])

    def test_no_overwrite_and_no_mtime_changes(self):
        source = self.cwd / 'alpha.txt'
        before = source.stat().st_mtime_ns
        for action, params in [('CREATE_FILE', {'path': 'alpha.txt'}),
                              ('CREATE_DIRECTORY', {'path': 'alpha.txt'}),
                              ('CREATE_TEXT', {'path': 'alpha.txt', 'text': 'replaced'}),
                              ('COPY_FILE', {'source': 'hello.py', 'destination': 'alpha.txt'})]:
            with self.subTest(action=action), self.assertRaises(AIShellError):
                execute_plan(self.plan(action, params), confirmed=True)
        self.assertEqual(source.read_text(), 'a\nb\nc\n')
        self.assertEqual(source.stat().st_mtime_ns, before)

    def test_target_created_after_preview(self):
        cases = [('COPY_FILE', {'source': 'alpha.txt', 'destination': 'copy.txt'}, 'copy.txt'),
                 ('CREATE_TEXT', {'path': 'new.txt', 'text': 'new'}, 'new.txt')]
        for action, params, name in cases:
            with self.subTest(action=action):
                plan = self.plan(action, params)
                self.assertFalse(check_risks(plan))
                (self.cwd / name).write_text('KEEP')
                with self.assertRaises(AIShellError):
                    execute_plan(plan, confirmed=True)
                self.assertEqual((self.cwd / name).read_text(), 'KEEP')

    def test_paths_and_injection_are_data(self):
        for path in ['/etc/passwd', '../outside', 'a/../../outside', '.env', 'config.local.json', 'a\x00b']:
            with self.subTest(path=path), self.assertRaises(AIShellError):
                self.plan('READ_TEXT', {'path': path})
        name = 'a; touch HACKED'
        self.run_action('CREATE_DIRECTORY', {'path': name})
        self.assertTrue((self.cwd / name).is_dir())
        self.assertFalse((self.cwd / 'HACKED').exists())
        self.run_action('CREATE_FILE', {'path': '含 空格.txt'})
        self.assertTrue((self.cwd / '含 空格.txt').exists())

    def test_symlinks_and_hardlinks_blocked(self):
        (self.cwd / 'link').symlink_to(self.cwd / 'alpha.txt')
        (self.cwd / 'dirlink').symlink_to(self.cwd, target_is_directory=True)
        os.link(self.cwd / 'alpha.txt', self.cwd / 'hard')
        for action, params in [('READ_TEXT', {'path': 'link'}), ('READ_TEXT', {'path': 'hard'}),
                              ('CREATE_FILE', {'path': 'dirlink/new'}), ('LIST_FILES', {'path': 'dirlink'}),
                              ('SEARCH_TEXT', {'path': 'link', 'keyword': 'a'}),
                              ('CREATE_TEXT', {'path': 'dirlink/new.txt', 'text': 'note'})]:
            with self.subTest(params=params), self.assertRaises(AIShellError):
                execute_plan(self.plan(action, params), confirmed=True)
        self.assertFalse((self.cwd / 'new').exists())
        self.assertFalse((self.cwd / 'new.txt').exists())

    def test_unknown_operation_parameters_and_raw_command_rejected(self):
        for action in ['DELETE_FILE', 'RUN', 'BASH', 'LIST_FILES; rm -rf .']:
            with self.subTest(action=action), self.assertRaises(AIShellError):
                self.plan(action)
        for action, params in [('LIST_FILES', {'path': '.', 'command': 'pwd'}),
                              ('READ_TEXT', {'path': 'alpha.txt', 'lines': True}),
                              ('COPY_FILE', {'source': 'alpha.txt', 'destination': 'x', 'overwrite': True}),
                              ('FIND_FILES', {'path': '.', 'pattern': '../*'}),
                              ('SEARCH_TEXT', {'path': 'alpha.txt', 'keyword': 'a\nb'}),
                              ('SEARCH_TEXT', {'path': 'alpha.txt', 'keyword': ''}),
                              ('CREATE_TEXT', {'path': 'out.json', 'text': 'text'}),
                              ('CREATE_TEXT', {'path': 'out.txt', 'text': '中' * 4096}),
                              ('CREATE_TEXT', {'path': 'out.txt', 'text': 'bad\x00text'})]:
            with self.subTest(params=params), self.assertRaises(AIShellError):
                self.plan(action, params)
        with self.assertRaises(AIShellError):
            parse_plan(json.dumps({'status': 'ready', 'command': 'pwd', 'explanation': '旧格式', 'risks': []}), self.cwd)
        for malformed in ['', '{}', '[]', '```json\n{}\n```']:
            with self.assertRaises(AIShellError):
                parse_plan(malformed, self.cwd)

    def test_no_confirmation_and_cancel(self):
        p = self.plan('CREATE_FILE', {'path': 'new'})
        with self.assertRaises(AIShellError):
            execute_plan(p)
        event = threading.Event(); event.set()
        self.assertEqual(execute_plan(p, confirmed=True, cancel_event=event).status, 'cancelled')
        self.assertFalse((self.cwd / 'new').exists())

    def test_output_limit_and_timeout(self):
        self.assertEqual(execute_plan(self.plan(), confirmed=True, output_limit=4).status, 'output_limit')
        self.assertEqual(execute_plan(self.plan(), confirmed=True, timeout=0.000001).status, 'timeout')

    def test_missing_binary_large_files(self):
        for name, data in [('binary', b'\x00\xff'), ('large', b'x' * (1024 * 1024 + 1))]:
            (self.cwd / name).write_bytes(data)
            r = execute_plan(self.plan('READ_TEXT', {'path': name}), confirmed=True)
            self.assertNotEqual(r.exit_code, 0)
        with self.assertRaises(AIShellError):
            execute_plan(self.plan('READ_TEXT', {'path': 'missing'}), confirmed=True)

    def test_fixed_command_and_no_key_in_child_environment(self):
        with patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'SECRET'}), patch('aishell.core.subprocess.Popen', wraps=__import__('subprocess').Popen) as popen:
            execute_plan(self.plan(), confirmed=True)
        self.assertEqual(popen.call_args.args[0], compile_plan(self.plan()))
        self.assertNotIn('SECRET', str(popen.call_args.kwargs['env']))
        self.assertEqual(popen.call_args.args[0][4], 'exec "$@"')
        self.assertEqual(popen.call_args.args[0][0], '/bin/bash')

    def test_api_generation_and_errors(self):
        with patch('aishell.core._post_json', return_value=response()) as api:
            self.assertEqual(generate_plan('列出文件', self.cwd, Config()).action, 'LIST_FILES')
            self.assertIn('LIST_FILES', api.call_args.args[1]['messages'][0]['content'])
        with patch('aishell.core._post_json', return_value={'choices': []}), self.assertRaises(AIShellError):
            generate_plan('测试', self.cwd, Config())
        opener = MagicMock()
        with patch('urllib.request.build_opener', return_value=opener):
            for code in [401, 402, 429, 500]:
                opener.open.side_effect = urllib.error.HTTPError('https://api.deepseek.com', code, 'SECRET', {}, None)
                with self.assertRaises(AIShellError) as e:
                    _post_json(Config(api_key='SECRET'), {})
                self.assertNotIn('SECRET', str(e.exception))

    def test_single_mode_retries_malformed_json_once(self):
        malformed = response()
        malformed['choices'][0]['message']['content'] += '}'
        with patch('aishell.core._post_json', side_effect=[malformed, response()]) as api:
            self.assertEqual(generate_plan('列出文件', self.cwd, Config()).action, 'LIST_FILES')
            self.assertEqual(api.call_count, 2)
        with patch('aishell.core._post_json', return_value=malformed) as api:
            with self.assertRaisesRegex(AIShellError, '有效 JSON'):
                generate_plan('列出文件', self.cwd, Config())
            self.assertEqual(api.call_count, 2)

    def test_incomplete_http_body_is_a_recoverable_connection_error(self):
        with patch('urllib.request.build_opener') as builder:
            response = builder.return_value.open.return_value.__enter__.return_value
            response.read.side_effect = IncompleteRead(b'SECRET')
            with self.assertRaisesRegex(RetryableModelError, '连接中断') as raised:
                _post_json(Config(api_key='SECRET'), {})
            self.assertNotIn('SECRET', str(raised.exception))

    def test_cli_preview_cancel_execute(self):
        cases = [(True, '1', False), (False, '2', False), (False, '', False), (False, '1', True)]
        for preview, answer, exists in cases:
            with self.subTest(preview=preview, answer=answer), patch(
                    'aishell.core._post_json', return_value=response('CREATE_FILE', {'path': 'new'})), patch(
                    'sys.stdin', io.StringIO(answer + '\n')), patch('sys.stdout', new_callable=io.StringIO):
                self.assertEqual(main(['创建文件', '--cwd', str(self.cwd)] + (['--preview'] if preview else [])), 0)
                self.assertEqual((self.cwd / 'new').exists(), exists)


if __name__ == '__main__':
    unittest.main()
