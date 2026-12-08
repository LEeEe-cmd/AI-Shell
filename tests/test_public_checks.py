from pathlib import Path
import sys
import unittest

from evaluation.harbor_tasks import TASKS
from evaluation.public_checks import traceback_targets
from aishell.public_check_worker import run_check


class PublicCheckTests(unittest.TestCase):
    def test_alert_exit_does_not_confuse_a_crash_for_success(self):
        check = {'timeout': 2, 'expected_exit': 1, 'expected_stdout': '"in_alert": true'}
        for program, expected in (
            ('print(\'{"in_alert": true}\'); raise SystemExit(1)', 'passed'),
            ('raise RuntimeError("crashed")', 'failed'),
        ):
            with self.subTest(expected=expected):
                result = run_check(Path.cwd(), {**check, 'argv': [sys.executable, '-c', program]})
                self.assertEqual(result['exit_code'], 1)
                self.assertEqual(result['status'], expected)

    def test_traceback_points_only_to_editable_project_files(self):
        profile = TASKS['batched-eval-parity']
        trace = ('  File "/work/project/evalbench/evaluate.py", line 7, in evaluate\n'
                 '  File "/work/project/data/public_eval.jsonl", line 2, in trace\n'
                 '  File "/elsewhere/evalbench/generation.py", line 3, in foreign\n')
        self.assertEqual(traceback_targets(profile, {'packed': {'stderr': trace}}), ('evalbench/evaluate.py',))
