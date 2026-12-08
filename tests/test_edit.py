import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aishell.cli import main
from aishell.core import AIShellError, Config
from aishell.edit import propose_edit, propose_project_edit, read_edit_target, save_edit


def reply(content):
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(content)}}]}


class EditTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='aishell-edit-test-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.target = self.root / 'total.py'
        self.target.write_bytes(b'def total(items):\r\n    return sum(items)\r\n')
        self.target.chmod(0o640)

    def test_repository_edits_one_file_after_separate_share_and_save_confirmations(self):
        plan = reply({'mode': 'edit', 'path': 'total.py'})
        change = reply({'edits': [{'old': '    return sum(items)', 'new': '    return sum(items, 0)'}]})
        with patch('aishell.core._post_json', side_effect=[plan, change]) as post, patch(
                'builtins.input', side_effect=['1', '1', '/exit']), patch(
                'sys.stdout', new_callable=io.StringIO) as out:
            status = main(['--repository-session', '--cwd', str(self.root), '请修改 total.py，明确从零开始累计。'])
        self.assertEqual(status, 0)
        self.assertEqual(self.target.read_bytes(), b'def total(items):\r\n    return sum(items, 0)\r\n')
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o640)
        first, second = [json.loads(call.args[1]['messages'][-1]['content']) for call in post.call_args_list]
        self.assertEqual(set(first), {'question'})
        self.assertEqual(second['path'], 'total.py')
        self.assertIn('-    return sum(items)', out.getvalue())
        self.assertIn('+    return sum(items, 0)', out.getvalue())
        self.assertIn('已保存并核对 total.py', out.getvalue())

    def test_edit_command_in_file_session_can_cancel_either_phase(self):
        self.target.rename(self.root / 'total notes.py')
        self.target = self.root / 'total notes.py'
        old = self.target.read_bytes()
        change = reply({'edits': [{'old': 'return sum(items)', 'new': 'return sum(items, 0)'}]})
        for keys, calls in ((['', '/exit'], 0), (['1', '', '/exit'], 1)):
            with self.subTest(keys=keys), patch('aishell.core._post_json', return_value=change) as post, patch(
                    'builtins.input', side_effect=keys), patch('sys.stdout', new_callable=io.StringIO):
                status = main(['--session', '--cwd', str(self.root), '/edit "total notes.py" 检查修改'])
            self.assertEqual(status, 0)
            self.assertEqual(post.call_count, calls)
            self.assertEqual(self.target.read_bytes(), old)

    def test_changed_file_after_diff_is_not_overwritten(self):
        change = reply({'edits': [{'old': 'return sum(items)', 'new': 'return sum(items, 0)'}]})
        edited_elsewhere = b'def total(items):\n    return 17\n'

        def keyboard(prompt):
            if prompt.startswith('[1] 发给模型'):
                return '1'
            if prompt.startswith('请选择 1 或 2'):
                self.target.write_bytes(edited_elsewhere)
                return '1'
            return '/exit'

        with patch('aishell.core._post_json', return_value=change), patch(
                'builtins.input', side_effect=keyboard), patch('sys.stdout', new_callable=io.StringIO), patch(
                'sys.stderr', new_callable=io.StringIO) as errors:
            status = main(['--session', '--cwd', str(self.root), '/edit total.py 修改累计起点'])
        self.assertEqual(status, 0)
        self.assertIn('文件在预览后已变化', errors.getvalue())
        self.assertEqual(self.target.read_bytes(), edited_elsewhere)
        self.assertEqual(list(self.root.iterdir()), [self.target])

    def test_bad_replacement_and_invalid_python_never_reach_save(self):
        snapshot = read_edit_target(self.root, 'total.py')
        cases = [('sum(', 'x(', None), ('t', 'T', '出现多次'), ('sum(items)', '(', '未能通过 Python 语法检查')]
        for old, new, error in cases:
            with self.subTest(old=old, new=new), patch(
                    'aishell.core._post_json', return_value=reply({'edits': [{'old': old, 'new': new}]})):
                if error is None:
                    self.assertIn(b'return x(items)', propose_edit(Config(), snapshot, '替换调用'))
                else:
                    with self.assertRaisesRegex(AIShellError, error):
                        propose_edit(Config(), snapshot, '替换调用')
        self.assertEqual(self.target.read_bytes(), snapshot.data)

    def test_an_existing_empty_file_can_be_filled(self):
        empty = self.root / 'notes.txt'
        empty.touch()
        snapshot = read_edit_target(self.root, 'notes.txt')
        with patch('aishell.core._post_json', return_value=reply({'edits': [{'old': '', 'new': 'example'}]})):
            self.assertEqual(propose_edit(Config(), snapshot, '填写 example'), b'example')

    def test_explicit_larger_scope_applies_to_staging_and_rereading(self):
        payload = '# ' + 'x' * (20 * 1024) + '\n'
        response = reply({'edits': [{'old': 'return sum(items)', 'new': payload + '    return sum(items)'}]})
        with patch('aishell.core._post_json', return_value=response):
            with self.assertRaisesRegex(AIShellError, '16 KiB'):
                propose_edit(Config(), read_edit_target(self.root, 'total.py'), 'Add a note.')
            expanded = read_edit_target(self.root, 'total.py', max_bytes=32 * 1024)
            updated = propose_edit(Config(), expanded, 'Add a note.')
        save_edit(self.root, expanded, updated)
        self.assertEqual(read_edit_target(self.root, 'total.py', max_bytes=32 * 1024).data, updated)
        with self.assertRaisesRegex(AIShellError, '16 KiB'):
            read_edit_target(self.root, 'total.py')

    def test_edit_refuses_unsafe_targets_before_sharing(self):
        (self.root / 'link.py').symlink_to(self.target)
        (self.root / 'credentials.json').write_text('{}', encoding='utf-8')
        (self.root / 'config.local.json').write_text('{}', encoding='utf-8')
        os.link(self.target, self.root / 'hard.py')
        for name in ('link.py', 'hard.py', 'credentials.json', 'config.local.json', '../outside.py'):
            with self.subTest(name=name), self.assertRaises(AIShellError):
                read_edit_target(self.root, name)

    def test_model_cannot_select_a_file_user_did_not_name(self):
        plan = reply({'mode': 'edit', 'path': 'total.py'})
        with patch('aishell.core._post_json', return_value=plan) as post, patch(
                'builtins.input', side_effect=['/exit']), patch('sys.stdout', new_callable=io.StringIO), patch(
                'sys.stderr', new_callable=io.StringIO) as errors:
            status = main(['--repository-session', '--cwd', str(self.root), '帮我修改另一个文件。'])
        self.assertEqual(status, 0)
        self.assertEqual(post.call_count, 1)
        self.assertIn('请在要求中写出要修改的文件路径', errors.getvalue())

    def test_project_edit_validates_every_file_and_accepts_only_named_targets(self):
        notes = self.root / 'notes.md'
        spec = self.root / 'spec.md'
        notes.write_text('Before', encoding='utf-8')
        spec.write_text('Read only', encoding='utf-8')
        editable = (read_edit_target(self.root, 'total.py'), read_edit_target(self.root, 'notes.md'))
        reference = (read_edit_target(self.root, 'spec.md'),)
        patch_notes = {'path': 'notes.md', 'edits': [{'old': 'Before', 'new': 'After'}]}
        patch_total = {'path': 'total.py', 'edits': [{'old': 'sum(items)', 'new': 'sum(items, 0)'}]}
        touch_spec = {'path': 'spec.md', 'edits': [{'old': 'Read only', 'new': 'overwrite'}]}
        wrong_total = {'path': 'total.py', 'edits': [{'old': 'missing()', 'new': 'sum(items, 0)'}]}

        for files, error in (([patch_notes, patch_total], None), ([patch_notes, touch_spec], '未授权'),
                             ([patch_notes, wrong_total], '无法唯一定位')):
            with self.subTest(error=error), patch(
                    'aishell.core._post_json', return_value=reply({'files': files})) as post:
                if error:
                    with self.assertRaisesRegex(AIShellError, error):
                        propose_project_edit(Config(), editable, reference, 'Coordinate the changes.')
                else:
                    result = propose_project_edit(Config(), editable, reference, 'Coordinate the changes.')
                    self.assertEqual(result, {'notes.md': b'After',
                                              'total.py': b'def total(items):\r\n    return sum(items, 0)\r\n'})
                    request = json.loads(post.call_args.args[1]['messages'][-1]['content'])
                    self.assertEqual(request['read_only'], {'spec.md': 'Read only'})
            self.assertEqual(notes.read_bytes(), b'Before')
            self.assertEqual(spec.read_bytes(), b'Read only')

    def test_project_review_can_keep_the_valid_staged_patch(self):
        editable = (read_edit_target(self.root, 'total.py'),)
        with patch('aishell.core._post_json', return_value=reply({'files': []})):
            self.assertEqual(propose_project_edit(Config(), editable, (), 'Review behavior.', review=True), {})
            with self.assertRaisesRegex(AIShellError, '没有给出可用'):
                propose_project_edit(Config(), editable, (), 'Produce a patch.')

    def test_numbered_edits_address_repeated_source_and_preserve_line_endings(self):
        self.target.write_bytes(b'def a():\r\n    return 1\r\n\r\ndef b():\r\n    return 1\r\n')
        snapshot = read_edit_target(self.root, 'total.py')
        edit = {'lines': [5, 5], 'new': '    return 2'}
        with patch('aishell.core._post_json', return_value=reply({'files': [{'path': 'total.py', 'edits': [edit]}]})) as post:
            updates = propose_project_edit(Config(), (snapshot,), (), 'Change function b.', numbered=True)
        self.assertEqual(updates['total.py'], b'def a():\r\n    return 1\r\n\r\ndef b():\r\n    return 2\r\n')
        request = json.loads(post.call_args.args[1]['messages'][-1]['content'])
        self.assertIn('5 |     return 1', request['editable']['total.py'])
        self.assertEqual(self.target.read_bytes(), snapshot.data)
        for span in ([0, 1], [5, 6], [True, 2]):
            bad = {'files': [{'path': 'total.py', 'edits': [{'lines': span, 'new': 'pass'}]}]}
            with self.subTest(span=span), patch('aishell.core._post_json', return_value=reply(bad)):
                with self.assertRaisesRegex(AIShellError, '当前快照'):
                    propose_project_edit(Config(), (snapshot,), (), 'Change function b.', numbered=True)

    def test_numbered_edits_merge_identical_entries_and_insert_without_touching_neighbors(self):
        self.target.write_bytes(b'def total(items):\r\n    return sum(items)\r\n')
        notes = self.root / 'notes.md'
        notes.write_text('Read-only notes.')
        target = read_edit_target(self.root, 'total.py')
        reference = read_edit_target(self.root, 'notes.md')
        replacement = {'lines': [2, 2], 'new': '    return sum(items, 0)'}
        reply_data = {'files': [
            {'path': 'notes.md', 'edits': [], 'reason': 'reference only'},
            {'path': 'total.py', 'edits': [replacement], 'summary': 'Explicit zero.'},
            {'path': 'total.py', 'edits': [replacement, {'after': 1, 'new': '    # Total the items.'}]},
        ]}
        with patch('aishell.core._post_json', return_value=reply(reply_data)):
            updates = propose_project_edit(Config(), (target,), (reference,), 'Explain and adjust total.', numbered=True)
        self.assertEqual(updates['total.py'], b'def total(items):\r\n    # Total the items.\r\n    return sum(items, 0)\r\n')
        self.assertEqual(self.target.read_bytes(), target.data)

    def test_numbered_edits_still_reject_conflicts_and_unauthorized_paths(self):
        target = read_edit_target(self.root, 'total.py')
        cases = (
            ([{'path': 'total.py', 'edits': [{'after': 1, 'new': '    # A'}, {'after': 1, 'new': '    # B'}]}], '相互重叠'),
            ([{'path': 'total.py', 'edits': [{'lines': [1, 2], 'new': 'pass'},
                                             {'lines': [2, 2], 'new': '    return 2'}]}], '相互重叠'),
            ([{'path': '../other.py', 'edits': [{'after': 0, 'new': '# unrelated'}]}], '未授权'),
        )
        for files, error in cases:
            with self.subTest(error=error), patch('aishell.core._post_json', return_value=reply({'files': files})):
                with self.assertRaisesRegex(AIShellError, error):
                    propose_project_edit(Config(), (target,), (), 'Change total.', numbered=True)
        self.assertEqual(self.target.read_bytes(), target.data)

    def test_method_edit_targets_one_class_even_when_the_bodies_are_identical(self):
        original = (b'class First:\r\n    @staticmethod\r\n'
                    b'    def total(items):\r\n        return sum(items)\r\n\r\n'
                    b'class Second:\r\n    @staticmethod\r\n'
                    b'    def total(items):\r\n        return sum(items)\r\n')
        self.target.write_bytes(original)
        snapshot = read_edit_target(self.root, 'total.py')
        answer = reply({'files': [{'path': 'total.py', 'edits': [
            {'class': 'First', 'method': 'total', 'body': '\n        if items:\n            return sum(items, 1)\n        return 0\n'},
        ]}]})
        with patch('aishell.core._post_json', return_value=answer):
            changed = propose_project_edit(Config(), (snapshot,), (), 'Modify First.total.', method_bodies=True)
        expected = original.replace(b'        return sum(items)', b'        if items:\r\n            return sum(items, 1)\r\n        return 0', 1)
        self.assertEqual(changed['total.py'], expected)
        self.assertEqual(self.target.read_bytes(), original)

    def test_method_edit_rejects_missing_duplicate_and_invalid_bodies(self):
        original = b'class First:\n    def total(self, items):\n        return sum(items)\n'
        self.target.write_bytes(original)
        snapshot = read_edit_target(self.root, 'total.py')
        valid = {'class': 'First', 'method': 'total', 'body': 'return 0'}
        cases = (([{**valid, 'method': 'missing'}], '唯一定位'), ([valid, valid], '只能编辑一次'),
                 ([{**valid, 'body': 'return ('}], '完整的 Python 方法体'),
                 ([{**valid, 'body': 'return 0\n\fescape = True'}], '普通缩进'))
        for edits, error in cases:
            answer = reply({'files': [{'path': 'total.py', 'edits': edits}]})
            with self.subTest(edits=edits), patch('aishell.core._post_json', return_value=answer):
                with self.assertRaisesRegex(AIShellError, error):
                    propose_project_edit(Config(), (snapshot,), (), 'Modify First.total.', method_bodies=True)
            self.assertEqual(self.target.read_bytes(), original)

    def test_python_repair_can_replace_a_module_function_by_name(self):
        snapshot = read_edit_target(self.root, 'total.py')
        change = {'path': 'total.py', 'edits': [{'class': '', 'method': 'total', 'body': 'return sum(items, 1)'}]}
        with patch('aishell.core._post_json', return_value=reply({'files': [change]})):
            updates = propose_project_edit(Config(), (snapshot,), (), 'Change total.', method_bodies=True)
        self.assertEqual(updates['total.py'], b'def total(items):\r\n    return sum(items, 1)\r\n')

    def test_coordinated_edit_ignores_an_exact_noop_alongside_real_edits(self):
        notes = self.root / 'notes.md'
        notes.write_text('Before', encoding='utf-8')
        editable = (read_edit_target(self.root, 'total.py'), read_edit_target(self.root, 'notes.md'))
        answer = reply({'files': [
            {'path': 'total.py', 'edits': [{'old': 'sum(items)', 'new': 'sum(items)'}]},
            {'path': 'notes.md', 'edits': [{'old': 'Before', 'new': 'After'}]},
        ]})
        with patch('aishell.core._post_json', return_value=answer):
            self.assertEqual(propose_project_edit(Config(), editable, (), 'Coordinate changes.'), {'notes.md': b'After'})
