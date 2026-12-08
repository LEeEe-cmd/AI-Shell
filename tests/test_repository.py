import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aishell.cli import main
from aishell.core import AIShellError, Config
from aishell.repository import SourceExcerpt, answer_question, find_excerpts, inspect_repository, repository_json_request, search_terms, trace_function


def reply(content):
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(content)}}]}


class RepositoryTests(unittest.TestCase):
    def test_reasoning_request_reserves_space_for_reasoning_and_json(self):
        for enabled, tokens in ((False, 2048), (True, 65536)):
            with patch('aishell.core._post_json', return_value=reply({'files': []})) as post:
                result = repository_json_request(Config(reasoning=enabled), 'Review source', {})
            self.assertEqual(result, {'files': []})
            self.assertEqual(post.call_args.args[1]['thinking']['type'], 'enabled' if enabled else 'disabled')
            self.assertEqual(post.call_args.args[1]['max_tokens'], tokens)
            if enabled:
                self.assertEqual(post.call_args.args[1]['reasoning_effort'], 'low')
        with self.assertRaises(AIShellError):
            Config(reasoning='true')

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='aishell-repo-test-')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / 'src').mkdir()
        (self.root / 'src/report.py').write_text(
            'import csv\n\ndef export_report(rows, handle):\n    csv.writer(handle).writerows(rows)\n',
            encoding='utf-8',
        )

    def test_repo_analysis_uses_local_source_and_prints_checked_file_lines(self):
        answers = [
            reply({'keywords': ['csv', 'export_report']}),
            reply({'summary': '导出统计表', 'matches': [
                {'id': 1, 'start': 3, 'end': 4, 'relation': 'match', 'reason': '使用 csv.writer 写出各行。'},
            ], 'uncertainty': ''}),
        ]
        with patch('aishell.core._post_json', side_effect=answers) as request, patch(
                'builtins.input', side_effect=['3', '1', '/exit']), patch('sys.stdout', new_callable=io.StringIO) as out:
            code = main(['--session', '--cwd', str(self.root), '/repo 哪段代码导出 CSV？'])
        self.assertEqual(code, 0)
        self.assertEqual(request.call_count, 2)
        first, second = [json.loads(call.args[1]['messages'][-1]['content'])
                         for call in request.call_args_list]
        self.assertEqual(set(first), {'question'})
        self.assertIn('csv.writer', '\n'.join(second['sources'][0]['lines']))
        self.assertIn('[直接符合] src/report.py:3–4', out.getvalue())

    def test_preview_and_cancel_do_not_send_code(self):
        for options, keys in ((['--preview'], []), ([], ['2'])):
            with self.subTest(options=options), patch(
                    'aishell.core._post_json', return_value=reply({'keywords': ['csv']})) as request, patch(
                    'builtins.input', side_effect=keys), patch('sys.stdout', new_callable=io.StringIO):
                self.assertEqual(main(['--repo', '--cwd', str(self.root), '找 CSV 导出'] + options), 0)
                self.assertEqual(request.call_count, 1)

    def test_skips_private_paths_and_links(self):
        (self.root / 'config.local.json').write_text('csv private config', encoding='utf-8')
        (self.root / '.hidden.py').write_text('csv hidden', encoding='utf-8')
        (self.root / 'src/link.py').symlink_to(self.root / '.hidden.py')
        (self.root / 'secrets').mkdir()
        (self.root / 'secrets/private.py').write_text('csv secret dir', encoding='utf-8')
        result = find_excerpts(self.root, ('csv',))
        self.assertEqual([part.path for part in result.excerpts], ['src/report.py'])

    def test_rejects_references_outside_supplied_source(self):
        with patch('aishell.core._post_json', return_value=reply({
                'summary': '无证据', 'matches': [
                    {'id': 1, 'start': 1, 'end': 900, 'relation': 'match', 'reason': '超出范围'},
                ], 'uncertainty': ''})):
            with self.assertRaisesRegex(AIShellError, '超出了已读片段'):
                answer_question(Config(), '检查导出', [SourceExcerpt('file.py', 1, ('sample',))])

    def test_long_model_keyword_list_does_not_stop_matching(self):
        with patch('aishell.core._post_json', return_value=reply({'keywords': ['export_report'] * 20 + [False]})):
            terms = search_terms(Config(), '生成 CSV')
        self.assertIn('export_report', terms)
        self.assertIn('csv', terms)

    def test_trace_follows_imports_and_does_not_call_model(self):
        (self.root / 'src/main.py').write_text(
            'from .report import export_report as save\n'
            'def build_report(rows, handle):\n'
            '    save(rows, handle)\n', encoding='utf-8')
        with patch('aishell.core._post_json') as request, patch(
                'builtins.input', side_effect=['/exit']), patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(main(['--session', '--cwd', str(self.root), '/trace build_report']), 0)
        request.assert_not_called()
        self.assertIn('main.build_report → report.export_report', out.getvalue())
        self.assertIn('src/main.py:3', out.getvalue())
        self.assertIn('src/report.py:3', out.getvalue())

    def test_repository_search_includes_linked_implementation_without_keyword(self):
        (self.root / 'src/entry.py').write_text(
            'from .report import export_report as save\n'
            'def build_report(rows, handle):\n'
            '    save(rows, handle)\n', encoding='utf-8')
        sources = find_excerpts(self.root, ('build_report',)).excerpts
        self.assertEqual([source.path for source in sources], ['src/entry.py', 'src/report.py'])

    def test_trace_does_not_treat_rebound_name_as_original_import(self):
        (self.root / 'src/main.py').write_text(
            'from .report import export_report as save\n'
            'save = None\n'
            'def build_report(rows, handle):\n'
            '    save(rows, handle)\n', encoding='utf-8')
        _, calls, _ = trace_function(self.root, 'build_report')
        self.assertEqual(calls, ())

    def test_overview_collects_project_evidence_and_keeps_data_rows_local(self):
        fixtures = {
            'README.md': 'Project purpose\n',
            'pyproject.toml': '[project]\nrequires-python = ">=3.9"\n',
            'Dockerfile': 'FROM python:3.12\n',
            'tests/test_app.py': 'def test_total(): pass\n',
            '.github/workflows/test.yml': 'name: tests\n',
            'input.csv': 'column,units\nPRIVATE_ROW,42\n',
            'LICENSE': 'License marker\n',
            '.env': 'PRIVATE_TOKEN\n',
        }
        for path, text in fixtures.items():
            file = self.root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding='utf-8')
        report = inspect_repository(self.root)
        evidence = {label: part for label, part in report.evidence}
        self.assertEqual(evidence['用途与文档'].path, 'README.md')
        self.assertEqual(evidence['依赖与构建'].path, 'pyproject.toml')
        self.assertEqual(evidence['配置与部署'].path, 'Dockerfile')
        self.assertEqual(evidence['测试'].path, 'tests/test_app.py')
        self.assertEqual(evidence['持续集成'].path, '.github/workflows/test.yml')
        self.assertEqual(evidence['数据文件'].lines, ('column,units',))
        self.assertEqual(evidence['许可'].path, 'LICENSE')
        self.assertNotIn('.env', [part.path for part in report.excerpts])

    def test_overview_can_stay_local_or_send_one_confirmed_request(self):
        (self.root / 'README.md').write_text('Report generator\n', encoding='utf-8')
        model = reply({'summary': '生成报表', 'matches': [
            {'id': 1, 'start': 1, 'end': 1, 'relation': 'match', 'reason': 'README 描述了用途。'},
        ], 'uncertainty': ''})
        for response, calls in [('2', 0), ('1', 1)]:
            with self.subTest(response=response), patch('aishell.core._post_json', return_value=model) as request, patch(
                    'builtins.input', side_effect=[response, '/exit']), patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(main(['--session', '--verbose', '--cwd', str(self.root), '/overview 看运行方式']), 0)
            self.assertEqual(request.call_count, calls)
            self.assertIn('用途与文档  README.md:1–1', out.getvalue())
            if calls:
                sent = json.loads(request.call_args.args[1]['messages'][-1]['content'])
                self.assertEqual(sent['question'], '看运行方式')
                self.assertIn('[依据] README.md:1–1', out.getvalue())

    def test_repository_session_routes_plain_questions_with_one_confirmation(self):
        (self.root / 'README.md').write_text('Report generator\n', encoding='utf-8')
        cited_answer = reply({'summary': '生成报表', 'matches': [
            {'id': 1, 'start': 1, 'end': 1, 'relation': 'match', 'reason': '说明了项目用途。'},
        ], 'uncertainty': ''})
        audit_answer = reply({'results': [
            {'id': 1, 'status': 'supported', 'reason': '调用了 CSV 写入器。',
             'citations': [{'source_id': 1, 'start': 3, 'end': 4}]},
        ]})
        cases = [
            ('这是个什么项目？', {'mode': 'overview'}, cited_answer, '仓库解读'),
            ('哪段代码写 CSV？', {'mode': 'query', 'keywords': ['csv']}, cited_answer, '代码分析'),
            ('项目支持生成 CSV 吗？',
             {'mode': 'audit', 'criteria': [{'requirement': '生成 CSV', 'keywords': ['csv']}]},
             audit_answer, '[有证据支持] 生成 CSV'),
        ]
        for question, plan, answer, expected in cases:
            with self.subTest(question=question), patch(
                    'aishell.core._post_json', side_effect=[reply(plan), answer]) as post, patch(
                    'builtins.input', side_effect=[question, '1', '/exit']) as read, patch(
                    'sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(main(['--repository-session', '--cwd', str(self.root)]), 0)
            self.assertEqual(post.call_count, 2)
            self.assertEqual(read.call_count, 3)
            self.assertIn('[1] 此会话持续允许', read.call_args_list[1].args[0])
            first, second = [json.loads(call.args[1]['messages'][-1]['content'])
                             for call in post.call_args_list]
            self.assertEqual(first, {'question': question})
            self.assertTrue(second['sources'])
            self.assertIn(expected, out.getvalue())
            self.assertNotIn('用于仓库解读的材料', out.getvalue())
            self.assertNotIn('找到 ', out.getvalue())
            self.assertNotIn('正在分析', out.getvalue())
            self.assertIn('report.py:' if plan['mode'] != 'overview' else 'README.md:', out.getvalue())

    def test_repository_session_can_review_and_cancel_without_sending_files(self):
        with patch(
                'aishell.core._post_json', return_value=reply({'mode': 'query', 'keywords': ['csv']})) as post, patch(
                'builtins.input', side_effect=['/plan 新建文件', '哪里生成 CSV？', '3', '', '/exit']), patch(
                'sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(main(['--repository-session', '--cwd', str(self.root)]), 0)
        self.assertEqual(post.call_count, 1)
        self.assertIn('仓库分析与文件修改', out.getvalue())
        self.assertIn('4 |     csv.writer(handle).writerows(rows)', out.getvalue())

    def test_repository_sharing_is_reused_then_revoked_for_a_different_directory(self):
        target = self.root / 'next'
        target.mkdir()
        (target / 'index.py').write_text('import csv\n', encoding='utf-8')
        plan = reply({'mode': 'query', 'keywords': ['csv']})
        answer = reply({'summary': '写出 CSV', 'matches': [
            {'id': 1, 'start': 1, 'end': 1, 'relation': 'match', 'reason': '调用了 CSV 模块。'},
        ], 'uncertainty': ''})
        question = '哪些代码用 CSV？'
        for end in (f'/cwd {target}', '/sharing', '/reset'):
            with self.subTest(end=end), patch(
                    'aishell.core._post_json', side_effect=[plan, answer, plan, answer, plan]) as post, patch(
                    'builtins.input', side_effect=[question, '1', question, end, question, '', '/exit']) as read, patch(
                    'sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(main(['--repository-session', '--cwd', str(self.root)]), 0)
            self.assertEqual(post.call_count, 5)
            prompts = [call.args[0] for call in read.call_args_list]
            self.assertEqual(sum('[1] 此会话持续允许' in prompt for prompt in prompts), 2)
            self.assertEqual(out.getvalue().count('代码分析：写出 CSV'), 2)
            self.assertNotIn('找到 ', out.getvalue())

    def test_one_time_repository_sharing_asks_again_and_details_are_optional(self):
        plan = reply({'mode': 'query', 'keywords': ['csv']})
        answer = reply({'summary': '写出 CSV', 'matches': [], 'uncertainty': '片段有限。'})
        with patch('aishell.core._post_json', side_effect=[plan, answer, plan]) as post, patch(
                'builtins.input', side_effect=['哪些地方用到 CSV？', '2', '/details', '哪些地方用到 CSV？', '', '/exit']) as read, patch(
                'sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(main(['--repository-session', '--cwd', str(self.root)]), 0)
        self.assertEqual(post.call_count, 3)
        prompts = [call.args[0] for call in read.call_args_list]
        self.assertEqual(sum('[1] 此会话持续允许' in prompt for prompt in prompts), 2)
        self.assertEqual(out.getvalue().count('正在理解问题'), 1)
        self.assertEqual(out.getvalue().count('找到 1 段材料'), 1)

    def test_repo_search_retries_only_when_authorized_and_adds_new_evidence(self):
        (self.root / 'src/customers.py').write_text(
            'def normalize_customer(value):\n    return value.strip().casefold()\n', encoding='utf-8')
        plan = reply({'mode': 'query', 'keywords': ['csv']})
        revised = reply({'summary': '先去空格再统一大小写。', 'matches': [
            {'id': 2, 'start': 1, 'end': 2, 'relation': 'match', 'reason': '这里标准化客户编号。'},
        ], 'uncertainty': ''})
        cases = [('1', ['normalize_customer'], revised, True, True),
                 ('2', ['normalize_customer'], None, False, False),
                 ('1', ['csv'], None, False, False),
                 ('1', ['normalize_customer'], reply({'matches': 'invalid'}), True, False)]
        for selection, terms, third, searched_model_again, improved in cases:
            with self.subTest(selection=selection, terms=terms, improved=improved):
                initial = reply({'summary': '暂时没有定位到。', 'matches': [],
                                 'uncertainty': '这批材料证据不足。', 'next_keywords': terms})
                model = [plan, initial] + ([third] if searched_model_again else [])
                with patch('aishell.core._post_json', side_effect=model) as post, patch(
                        'builtins.input', side_effect=['哪里标准化客户编号？', selection, '/last', '/exit']), patch(
                        'sys.stdout', new_callable=io.StringIO) as out:
                    self.assertEqual(main(['--repository-session', '--cwd', str(self.root)]), 0)
                self.assertEqual(post.call_count, len(model))
                answer, trace = out.getvalue().split('上一次仓库分析', 1)
                self.assertNotIn('补查', answer)
                self.assertEqual('src/customers.py:1–2' in answer, improved)
                self.assertEqual('请求结合补充材料重答' in trace, searched_model_again)
                self.assertNotIn('normalize_customer', trace)
                if searched_model_again:
                    second = json.loads(post.call_args_list[-1].args[1]['messages'][-1]['content'])
                    self.assertEqual([part['path'] for part in second['sources']],
                                     ['src/report.py', 'src/customers.py'])
                if not improved:
                    self.assertIn('这批材料证据不足。', answer)
