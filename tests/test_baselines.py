import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from subprocess import CompletedProcess

from evaluation.baseline_protocol import known_tasks, reasoning_audit, reasoning_messages, select_holdout
from evaluation.baseline_tools import prepare_terminal_tools
from evaluation.run_baselines import refresh_comparison, summarize_run
from evaluation import run_baselines


class BaselineMetricsTests(unittest.TestCase):
    def test_native_terminus_metrics_and_compatibility_warning(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            result = root / 'result.json'
            result.write_text(json.dumps({
                'agent_result': {'n_input_tokens': 100, 'n_output_tokens': 20, 'cost_usd': .01,
                                 'metadata': {'api_request_times_msec': [100, 200]}},
                'agent_execution': {'started_at': '2026-12-10T01:00:00Z',
                                    'finished_at': '2026-12-10T01:00:03Z'}}))
            (root / 'terminus-2-demo.log').write_text('assistant message is missing `reasoning_content`')
            row = summarize_run(root, {'agent': 'terminus-2', 'task': 'demo', 'reward': 0.,
                                       'status': 'scored', 'trial_result': str(result)})
            self.assertEqual(row['model_requests'], 2)
            self.assertEqual(row['tokens']['prompt_tokens'], 100)
            self.assertEqual(row['agent_seconds'], 3)
            self.assertTrue(row['reasoning_history_warning'])
            self.assertEqual(row['reward'], 0.)

    def test_mini_limit_retains_official_score_and_unknown_usage(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'agent').mkdir()
            result = root / 'result.json'
            result.write_text('{}')
            (root / 'agent/mini-trajectory.json').write_text(json.dumps({
                'info': {'exit_status': 'LimitsExceeded', 'model_stats': {'instance_cost': .03}}}))
            row = summarize_run(root, {'agent': 'mini-swe-agent', 'task': 'demo', 'reward': 1.,
                                       'status': 'scored', 'trial_result': str(result), 'model_requests': 10})
            self.assertEqual(row['reward'], 1.)
            self.assertEqual(row['status'], 'scored')
            self.assertEqual(row['model_requests'], 10)
            self.assertEqual(row['agent_exit_status'], 'LimitsExceeded')
            self.assertEqual(row['estimated_cost_usd'], .03)
            self.assertIsNone(row.get('tokens'))

    def test_refresh_refuses_to_overwrite_running_batch(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'comparison.json'
            original = '{"state": "running", "runs": []}'
            path.write_text(original)
            with self.assertRaises(ValueError):
                refresh_comparison(root)
            self.assertEqual(path.read_text(), original)


class HoldoutProtocolTests(unittest.TestCase):
    def test_freeze_and_resume_unregistered_task_without_task_specific_checks(self):
        from evaluation.baseline_protocol import task_record
        import io
        with TemporaryDirectory() as directory:
            root = Path(directory)
            install, dataset, output = root / 'install', root / 'dataset', root / 'batch'
            (install / 'aishell').mkdir(parents=True)
            (install / 'aishell/core.py').write_text('# snapshot\n')
            task = dataset / 'unregistered'
            task.mkdir(parents=True)
            (task / 'instruction.md').write_text('Synthetic task')
            (task / 'task.toml').write_text('[agent]\ntimeout_sec = 1800\n')
            plan = {'selected': ['unregistered'], 'candidate_pool': ['unregistered'],
                    'tasks': {'unregistered': task_record(task)}, 'agent_seconds': 900, 'max_decision_rounds': 20}
            plan_path = root / 'plan.json'
            plan_path.write_text(json.dumps(plan))
            image = 'harborframework/terminal-bench@sha256:' + 'a' * 64

            def prepare(images, env, report, **kwargs):
                report.write_text(json.dumps({'images': {name: {'ready': True} for name in images}}))
                return True

            def run(command, *, cwd, env, stdout, stderr, check):
                self.assertEqual(env['AISHELL_BASELINE_ROUNDS'], '20')
                name = command[command.index('--agent') + 1]
                if 'PreparedTerminus' in name:
                    self.assertIn('interleaved_thinking=true', command)
                    self.assertIn('max_turns=20', command)
                elif 'BlindAIShellAgent' in name:
                    self.assertIn('variant=discovery', command)
                else:
                    self.assertIn('UpstreamMiniAgent', name)
                    self.assertNotIn('--ak', command)
                job = output / command[command.index('--job-name') + 1] / 'trial'
                job.mkdir(parents=True)
                (job / 'result.json').write_text(json.dumps({'task_name': 'unregistered', 'reward_valid': True,
                                                           'verifier_result': {'rewards': {'reward': 0}}}))
                return CompletedProcess(command, 0)

            with patch.object(run_baselines, 'PROJECT', install), patch.object(run_baselines, 'load_config',
                    return_value=SimpleNamespace(api_key='test-key', base_url='https://api.deepseek.com')), patch.object(
                    run_baselines, 'official_images', return_value={'agent': image, 'verifier': image}), patch.object(
                    run_baselines, 'prepare_images', side_effect=prepare), patch.object(run_baselines,
                    'prepare_terminal_tools', return_value={'ready': True}), patch('subprocess.check_output',
                    side_effect=[run_baselines.MINI_COMMIT, '', run_baselines.MINI_COMMIT, '']), patch(
                    'sys.stdout', new_callable=io.StringIO):
                self.assertEqual(run_baselines.main(['--plan', str(plan_path), '--dataset-dir', str(dataset),
                                                     '--output', str(output), '--prepare-only']), 0)
                prepared = json.loads((output / 'comparison.json').read_text())
                self.assertEqual(prepared['state'], 'prepared')
                self.assertEqual(prepared['tasks']['unregistered']['aishell_public_checks'], [])
                with patch('subprocess.run', side_effect=run) as process:
                    self.assertEqual(run_baselines.main(['--resume', str(output), '--dataset-dir', str(dataset)]), 0)
                    self.assertEqual(process.call_count, 3)
            report = json.loads((output / 'comparison.json').read_text())
            self.assertEqual(report['state'], 'finished')
            self.assertTrue(all(row['reward'] == 0 for row in report['runs']))
            self.assertNotIn('test-key', json.dumps(report))

    def test_selects_before_scores_without_reading_private_files(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('one', 'two', 'three', 'known', 'large', 'gpu'):
                task = root / name
                task.mkdir()
                memory = 8192 if name == 'large' else 4096
                gpu = 1 if name == 'gpu' else 0
                (task / 'task.toml').write_text(
                    '[metadata]\ncategory = "Software"\n[environment]\n'
                    f'memory_mb = {memory}\ngpus = {gpu}\n[verifier.environment]\nmemory_mb = 4096\n'
                    '[verifier]\ntimeout_sec = 300\n')
                (task / 'instruction.md').write_text('Public task')
                (task / 'solution').mkdir()
                (task / 'solution/solve.sh').write_bytes(b'\xff')
            first = select_holdout(root, {'known'})
            second = select_holdout(root, {'known'})
            self.assertEqual(first['selected'], second['selected'])
            self.assertEqual(set(first['selected']), {'one', 'two', 'three'})
            self.assertEqual(first['candidate_pool'], ['one', 'three', 'two'])
            with self.assertRaises(ValueError):
                select_holdout(root, {'known', 'one'})

    def test_history_excludes_successes_and_failures(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for index, score in enumerate((0, 1)):
                path = root / str(index)
                path.mkdir()
                (path / 'result.json').write_text(json.dumps({'task_name': f'terminal-bench/task{index}',
                                                             'reward': score}))
            self.assertEqual(known_tasks(root, {'registered'}), {'task0', 'task1', 'registered'})

    def test_recovers_real_reasoning_and_preserves_empty_response(self):
        originals = [{'role': 'assistant', 'provider_specific_fields': {'reasoning_content': 'actual'}},
                     {'role': 'assistant', 'extra': {'response': {'choices': [{'message': {'reasoning_content': ''}}]}}}]
        restored = reasoning_messages(originals)
        self.assertEqual([m['reasoning_content'] for m in restored], ['actual', ''])
        self.assertNotIn('reasoning_content', originals[0])
        self.assertEqual(reasoning_audit(restored), {'assistant_messages': 2, 'missing_reasoning': 0,
                                                     'empty_reasoning': 1})
        with self.assertRaises(ValueError):
            reasoning_messages([{'role': 'assistant', 'content': 'No original field'}])

    def test_terminal_packages_are_not_reused_across_images(self):
        from subprocess import CompletedProcess
        with TemporaryDirectory() as directory:
            root = Path(directory)
            first = 'harborframework/terminal-bench@sha256:' + 'a' * 64
            second = 'harborframework/terminal-bench@sha256:' + 'b' * 64

            def download(command, **kwargs):
                mount = command[command.index('--mount') + 1]
                target = Path(mount.split('source=', 1)[1].split(',target=', 1)[0])
                (target / 'tmux.deb').write_bytes(b'package')
                return CompletedProcess(command, 0, stdout='', stderr='')

            with patch('evaluation.baseline_tools.subprocess.run', side_effect=download) as process:
                self.assertTrue(prepare_terminal_tools(first, root, {})['ready'])
                self.assertTrue(prepare_terminal_tools(first, root, {})['ready'])
                self.assertTrue(prepare_terminal_tools(second, root, {})['ready'])
                self.assertEqual(process.call_count, 2)


if __name__ == '__main__':
    unittest.main()
