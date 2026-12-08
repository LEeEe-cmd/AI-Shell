import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aishell.audit import evaluate_audit, prepare_audit
from aishell.cli import main
from aishell.core import Config


def reply(content):
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(content)}}]}


CHECKLIST = reply({'criteria': [
    {'requirement': '生成 CSV', 'keywords': ['csv', 'write_report']},
    {'requirement': '提供自动化测试', 'keywords': ['unittest']},
    {'requirement': '导出 PDF', 'keywords': ['pdf']},
]})


class AuditTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / 'report.py').write_text('import csv\n\ndef write_report(rows, handle):\n    csv.writer(handle).writerows(rows)\n')
        (self.root / 'tests').mkdir()
        (self.root / 'tests/test_report.py').write_text('import unittest\n')

    def test_session_audit_shows_each_outcome_and_ignores_unsupported_claim(self):
        judgement = reply({'results': [
            {'id': 1, 'status': 'supported', 'reason': '调用 CSV 写入器。',
             'citations': [{'source_id': 1, 'start': 3, 'end': 4}], 'next_check': ''},
            {'id': 2, 'status': 'partial', 'reason': '存在 unittest 的测试文件。',
             'citations': [{'source_id': 2, 'start': 1, 'end': 1}], 'next_check': '查看测试用例。'},
            {'id': 3, 'status': 'supported', 'reason': '无来源的声明。',
             'citations': [{'source_id': 1, 'start': 1, 'end': 2}], 'next_check': ''},
        ]})
        with patch('aishell.core._post_json', side_effect=[CHECKLIST, judgement]) as post, patch(
                'builtins.input', side_effect=['3', '1', '/exit']), patch('sys.stdout', new_callable=io.StringIO) as out:
            status = main(['--session', '--cwd', str(self.root), '/audit 生成 CSV、提供自动化测试和导出 PDF'])
        self.assertEqual(status, 0)
        self.assertEqual(post.call_count, 2)
        first, second = [json.loads(call.args[1]['messages'][-1]['content']) for call in post.call_args_list]
        self.assertEqual(set(first), {'requirement'})
        self.assertEqual([item['evidence_ids'] for item in second['criteria']], [[1], [2], []])
        self.assertIn('[有证据支持] 生成 CSV', out.getvalue())
        self.assertIn('report.py:3–4', out.getvalue())
        self.assertIn('[部分支持] 提供自动化测试', out.getvalue())
        self.assertIn('[未能确认] 导出 PDF', out.getvalue())
        self.assertNotIn('无来源的声明', out.getvalue())

    def test_cross_item_and_out_of_range_citations_are_rejected(self):
        with patch('aishell.core._post_json', return_value=CHECKLIST):
            audit = prepare_audit(Config(), self.root, '生成 CSV 并提供测试')
        judgement = reply({'results': [
            {'id': 1, 'status': 'supported', 'reason': '错误来源。',
             'citations': [{'source_id': 2, 'start': 1, 'end': 1}]},
            {'id': 2, 'status': 'supported', 'reason': '错误行号。',
             'citations': [{'source_id': 2, 'start': 10, 'end': 14}]},
        ]})
        with patch('aishell.core._post_json', return_value=judgement):
            result = evaluate_audit(Config(), '生成 CSV 并提供测试', audit)
        self.assertEqual([row.status for row in result], ['unconfirmed'] * 3)
        self.assertTrue(all(not row.citations for row in result))

    def test_cancel_keeps_evidence_local(self):
        with patch('aishell.core._post_json', return_value=CHECKLIST) as post, patch(
                'builtins.input', side_effect=['2']), patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(main(['--audit', '--cwd', str(self.root), '生成 CSV 并提供测试']), 0)
        self.assertEqual(post.call_count, 1)

    def test_local_search_recovers_code_and_test_evidence_when_model_terms_are_missing(self):
        (self.root / 'README.md').write_text('项目支持生成CSV，还提供自动化测试。\n', encoding='utf-8')
        plan = reply({'criteria': [{'requirement': '生成CSV'}, {'requirement': '提供自动化测试'}]})
        with patch('aishell.core._post_json', return_value=plan):
            audit = prepare_audit(Config(), self.root, '生成CSV，还要提供测试')
        paths = [[audit.excerpts[source_id - 1].path for source_id in group] for group in audit.evidence_ids]
        self.assertEqual(paths[0][0], 'report.py')
        self.assertEqual(paths[1][0], 'tests/test_report.py')
