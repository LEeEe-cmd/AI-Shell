import io
import csv
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aishell import AIShellError
from aishell.cli import main
from aishell.planner import parse_task_plan
from aishell.worker import MAX_BATCH_FILES


def step(action, **parameters):
    return {'action': action, 'parameters': parameters, 'explanation': '测试操作'}


def plan_reply(*steps, status='ready'):
    content = json.dumps({'status': status, 'steps': steps, 'explanation': '测试计划'})
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': content}}]}


def branch(*, left=1, field='lines', comparison='gt', right=1, then=(), otherwise=()):
    return {'condition': {'left': {'step': left, 'field': field}, 'operator': comparison, 'right': right},
            'then': list(then), 'else': list(otherwise), 'explanation': '根据本地结果选择路线'}


LOG_STEPS = (
    step('FIND_FILES', path='logs', pattern='*.log'),
    step('BATCH_SEARCH', from_step=1, keyword='[ERROR]'),
    step('EXPORT_CSV', from_step=2, path='summary.csv'),
)


class PlannerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='aishell-plan-')
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        (self.root / 'alpha.txt').write_bytes(b'a\nb\n')
        self.steps = (step('CREATE_DIRECTORY', path='archive'),
                      step('COPY_FILE', source='alpha.txt', destination='archive/alpha.txt'),
                      step('COUNT_LINES', path='archive/alpha.txt'))

    def run_plan(self, reply, keys=(), *, options=(), session=True):
        args = ['--session', '--cwd', str(self.root), '/plan 处理练习文件'] if session else [
            '--plan', '--cwd', str(self.root), '处理练习文件']
        args.extend(options)
        keys = list(keys) + (['/exit'] if session else [])
        with patch('aishell.core._post_json', return_value=reply) as api, patch(
                'builtins.input', side_effect=keys) as keyboard, patch(
                'sys.stdout', new_callable=io.StringIO) as out, patch(
                'sys.stderr', new_callable=io.StringIO) as err:
            code = main(args)
        return code, api.call_count, keyboard.call_count, out.getvalue(), err.getvalue()

    def test_session_plans_new_folder_copy_and_count_on_one_request(self):
        code, requests, inputs, output, errors = self.run_plan(plan_reply(*self.steps), ['1', '1', '1'])
        self.assertEqual((code, requests, inputs, errors), (0, 1, 4, ''))
        self.assertEqual((self.root / 'archive/alpha.txt').read_bytes(), b'a\nb\n')
        self.assertLess(output.index('第 3 步  统计行数'), output.index('1. 在本机执行'))
        self.assertIn('archive/alpha.txt 共 2 行', output)
        self.assertIn('已核对统计时读到的副本内容', output)
        self.assertIn('本地计划执行完成：已完成 3 步', output)
        self.assertNotIn('发送结果', output)

    def test_entire_plan_rejected_before_first_step_on_bad_later_action_or_path(self):
        cases = [
            ((self.steps[0], step('UNSUPPORTED', path='example')), '第 2 步'),
            ((self.steps[0], step('CREATE_FILE', path='../outside.txt')), '第 2 步'),
            ((self.steps[0], step('COUNT_LINES', path='archive/missing.txt')), '第 2 步'),
            ((self.steps[0], self.steps[0]), '已经新建'),
            ((self.steps[0], step('CREATE_TEXT', path='alpha.txt', text='new')), '目标已存在'),
        ]
        for steps, hint in cases:
            with self.subTest(steps=steps):
                code, requests, inputs, _, errors = self.run_plan(plan_reply(*steps))
                self.assertEqual((code, requests, inputs), (0, 1, 1))
                self.assertFalse((self.root / 'archive').exists())
                self.assertIn(hint, errors)

    def test_cancelling_next_step_keeps_previous_result(self):
        _, requests, inputs, output, _ = self.run_plan(plan_reply(*self.steps), ['1', '2'], session=False)
        self.assertEqual((requests, inputs), (1, 2))
        self.assertTrue((self.root / 'archive').is_dir())
        self.assertFalse((self.root / 'archive/alpha.txt').exists())
        self.assertIn('已取消剩余步骤。前 1 步已经完成', output)
        self.assertNotIn('本地计划执行完成', output)

    def test_execution_rechecks_path_after_full_preflight(self):
        target = self.root / 'archive/alpha.txt'
        choices = iter(['1', '1', '/exit'])

        def keyboard(prompt):
            answer = next(choices)
            if answer == '1' and target.parent.exists():
                target.write_bytes(b'external change')
            return answer

        with patch('aishell.core._post_json', return_value=plan_reply(*self.steps)), patch(
                'builtins.input', side_effect=keyboard), patch('sys.stdout', new_callable=io.StringIO) as out, patch(
                'sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(main(['--session', '--cwd', str(self.root), '/plan 处理文件']), 0)
        self.assertEqual(target.read_bytes(), b'external change')
        self.assertIn('计划在第 2 步停止', err.getvalue())
        self.assertNotIn('计划第 3/3 步', out.getvalue())

    def test_full_plan_preview_does_not_execute_and_feedback_task_pauses(self):
        code, requests, inputs, output, _ = self.run_plan(
            plan_reply(*self.steps), session=False, options=['--preview'])
        self.assertEqual((code, requests, inputs), (0, 1, 0))
        self.assertIn('完整计划', output)
        self.assertFalse((self.root / 'archive').exists())
        code, requests, inputs, output, _ = self.run_plan(plan_reply(status='needs_feedback'), session=False)
        self.assertEqual((code, requests, inputs), (2, 1, 0))
        self.assertIn('需要逐步规划', output)

    def test_plan_step_count_limit(self):
        for size in (0, 6):
            with self.subTest(size=size):
                bad = plan_reply(*([self.steps[0]] * size))['choices'][0]['message']['content']
                with self.assertRaisesRegex(AIShellError, '1 到 5 步'):
                    parse_task_plan(bad, self.root)

    def test_choices_use_actual_line_count_and_only_run_one_branch(self):
        read = step('COUNT_LINES', path='alpha.txt')
        for threshold, expected in [(1, '成立'), (2, '不成立')]:
            with self.subTest(threshold=threshold):
                yes = f'yes-{threshold}.txt'
                no = f'no-{threshold}.txt'
                choice = branch(right=threshold, then=[step('CREATE_FILE', path=yes)],
                                otherwise=[step('CREATE_FILE', path=no)])
                code, requests, inputs, output, errors = self.run_plan(plan_reply(read, choice), ['1', '1'])
                self.assertEqual((code, requests, inputs, errors), (0, 1, 3, ''))
                self.assertLess(output.index(no), output.index('1. 在本机执行'))
                self.assertIn(f'选择「{expected}」分支', output)
                self.assertEqual((self.root / yes).exists(), threshold == 1)
                self.assertEqual((self.root / no).exists(), threshold == 2)

    def test_plan_compares_two_results_and_continues_after_branch(self):
        (self.root / 'beta.txt').write_bytes(b'one\n')
        destination = 'selected.txt'
        choice = branch(right={'step': 2, 'field': 'lines'},
                        then=[step('COPY_FILE', source='alpha.txt', destination=destination)],
                        otherwise=[step('COPY_FILE', source='beta.txt', destination=destination)])
        plan = plan_reply(step('COUNT_LINES', path='alpha.txt'), step('COUNT_LINES', path='beta.txt'),
                          choice, step('COUNT_LINES', path=destination))
        code, requests, inputs, output, errors = self.run_plan(plan, ['1'] * 4)
        self.assertEqual((code, requests, inputs, errors), (0, 1, 5, ''))
        self.assertIn('条件结果：2 > 1', output)
        self.assertIn('selected.txt 共 2 行', output)
        self.assertIn('本地计划执行完成：已完成 4 步', output)
        self.assertEqual((self.root / destination).read_bytes(), b'a\nb\n')

    def test_future_dependency_must_exist_in_both_possible_branches(self):
        choice = branch(then=[step('CREATE_FILE', path='maybe.txt')])
        reply = plan_reply(step('COUNT_LINES', path='alpha.txt'), choice, step('READ_TEXT', path='maybe.txt'))
        _, _, inputs, _, errors = self.run_plan(reply)
        self.assertEqual(inputs, 1)  # 只读取会话退出命令。
        self.assertIn('第 3 步路径 maybe.txt 无法使用', errors)
        self.assertFalse((self.root / 'maybe.txt').exists())

    def test_rejects_wrong_references_nested_conditions_and_bad_branch_operations(self):
        read = step('COUNT_LINES', path='alpha.txt')
        create = step('CREATE_FILE', path='new.txt')
        cases = [branch(left=3, then=[create]),
                 branch(field='text', then=[create]),
                 branch(right=True, then=[create]),
                 branch(comparison='always', then=[create]),
                 branch(then=[branch(then=[create])]),
                 branch(then=[create], otherwise=[step('CREATE_FILE', path='../outside.txt')])]
        for choice in cases:
            with self.subTest(choice=choice):
                _, requests, inputs, _, errors = self.run_plan(plan_reply(read, choice))
                self.assertEqual((requests, inputs), (1, 1))
                self.assertIn('第 2 步', errors)
                self.assertFalse((self.root / 'new.txt').exists())

    def test_failed_read_never_triggers_either_branch(self):
        (self.root / 'alpha.txt').write_bytes(b'\xff')
        reply = plan_reply(step('COUNT_LINES', path='alpha.txt'),
                          branch(then=[step('CREATE_FILE', path='yes.txt')],
                                 otherwise=[step('CREATE_FILE', path='no.txt')]))
        code, requests, inputs, output, _ = self.run_plan(reply, ['1'], session=False)
        self.assertEqual((code, requests, inputs), (1, 1, 1))
        self.assertNotIn('条件结果', output)
        self.assertFalse((self.root / 'yes.txt').exists() or (self.root / 'no.txt').exists())

    def test_log_plan_uses_discovered_paths_and_round_trips_csv_without_sharing(self):
        logs = self.root / 'logs'
        (logs / 'nested').mkdir(parents=True)
        (logs / 'a,west.log').write_bytes(b'[ERROR] [ERROR]\n[INFO] ok\n[ERROR] second')
        (logs / 'nested/zero.log').write_bytes(b'WARNING ERROR\n')
        (logs / 'ignore.txt').write_bytes(b'[ERROR]\n')
        code, requests, inputs, output, errors = self.run_plan(plan_reply(*LOG_STEPS), ['1', '1', '1'])
        self.assertEqual((code, requests, inputs, errors), (0, 1, 4, ''))
        with (self.root / 'summary.csv').open(newline='', encoding='utf-8') as handle:
            self.assertEqual(list(csv.DictReader(handle)), [{'path': 'logs/a,west.log', 'match_count': '2'},
                                                            {'path': 'logs/nested/zero.log', 'match_count': '0'}])
        self.assertEqual((logs / 'ignore.txt').read_bytes(), b'[ERROR]\n')
        self.assertIn('本地计划执行完成：已完成 3 步', output)
        self.assertNotIn('发送结果', output)

    def test_empty_search_creates_header_only(self):
        (self.root / 'logs').mkdir()
        _, _, inputs, output, errors = self.run_plan(plan_reply(*LOG_STEPS), ['1', '1', '1'])
        self.assertEqual((inputs, errors), (4, ''))
        self.assertIn('本地计划执行完成', output)
        self.assertEqual((self.root / 'summary.csv').read_bytes(), b'path,match_count\n')

    def test_csv_write_requires_its_own_confirmation_and_preserves_existing_table(self):
        (self.root / 'logs').mkdir()
        output = self.root / 'summary.csv'
        _, _, inputs, notices, _ = self.run_plan(plan_reply(*LOG_STEPS), ['1', '1', '2'])
        self.assertEqual(inputs, 4)
        self.assertIn('已取消剩余步骤', notices)
        self.assertFalse(output.exists())
        output.write_bytes(b'keep')
        _, _, inputs, _, errors = self.run_plan(plan_reply(*LOG_STEPS))
        self.assertEqual(inputs, 1)
        self.assertIn('目标已存在', errors)
        self.assertEqual(output.read_bytes(), b'keep')

    def test_unsafe_data_references_and_model_supplied_rows_are_rejected(self):
        cases = [
            (step('LIST_FILES', path='.'), *LOG_STEPS[1:]),
            (LOG_STEPS[0], step('BATCH_SEARCH', from_step=2, keyword='[ERROR]')),
            (*LOG_STEPS[:2], step('CREATE_CSV', path='summary.csv', rows=[])),
            (*LOG_STEPS[:2], step('EXPORT_CSV', from_step=2, path='../bad.csv')),
        ]
        for sequence in cases:
            with self.subTest(sequence=sequence):
                _, _, inputs, _, errors = self.run_plan(plan_reply(*sequence))
                self.assertEqual(inputs, 1)
                self.assertIn('错误：', errors)
                self.assertFalse((self.root / 'summary.csv').exists())

    def test_failed_batch_stops_before_csv_and_caps_large_file_lists(self):
        logs = self.root / 'logs'
        logs.mkdir()
        (logs / 'valid.log').write_bytes(b'[ERROR]\n')
        (logs / 'broken.log').write_bytes(b'\xff\x00')
        _, _, inputs, output, _ = self.run_plan(plan_reply(*LOG_STEPS), ['1', '1'])
        self.assertEqual(inputs, 3)
        self.assertIn('无法统计 logs/broken.log', output)
        self.assertFalse((self.root / 'summary.csv').exists())
        for index in range(MAX_BATCH_FILES):
            (logs / f'new-{index}.log').touch()
        _, _, inputs, _, errors = self.run_plan(plan_reply(*LOG_STEPS), ['1'])
        self.assertEqual(inputs, 2)
        self.assertIn('批量处理最多', errors)
        self.assertFalse((self.root / 'summary.csv').exists())
