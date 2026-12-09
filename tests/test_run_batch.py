import hashlib
import io
import json
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from evaluation import run_batch, run_harbor


class BatchRunTests(unittest.TestCase):
    def test_prepare_skip_and_valid_zero_score_are_reported_separately(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            dataset = directory / 'dataset'
            jobs = directory / 'jobs'
            install = directory / 'install'
            (install / 'aishell').mkdir(parents=True)
            (install / 'aishell' / 'core.py').write_text('# frozen code\n')
            names = ('cargo-flight-dispatch', 'coq-block-bound')
            profiles = {}
            for name in names:
                task = dataset / name
                task.mkdir(parents=True)
                manifest = b'[agent]\ntimeout_sec = 900.0\n'
                instruction = b'Update a simple project.\n'
                (task / 'task.toml').write_bytes(manifest)
                (task / 'instruction.md').write_bytes(instruction)
                profiles[name] = SimpleNamespace(manifest_sha256=hashlib.sha256(manifest).hexdigest(),
                                                 instruction_file_sha256=hashlib.sha256(instruction).hexdigest(),
                                                 public_checks=(), supported_variants=('discovery',))

            def images(manifest):
                return {'agent': manifest.parent.name + '-agent', 'verifier': 'shared-verifier'}

            def prepare(images, env, report, **kwargs):
                report.write_text(json.dumps({'images': {name: {'ready': not name.startswith('coq-')}
                                                          for name in images}}))
                return False

            def harbor(command, *, cwd, env, check):
                self.assertIn('variant=discovery', command)
                self.assertFalse((cwd / 'config.local.json').exists())
                self.assertEqual(env[run_harbor.CONFIG_PATH_ENV], str(install / 'config.local.json'))
                self.assertNotIn('DOCKER_DEFAULT_PLATFORM', env)
                job = Path(command[command.index('--jobs-dir') + 1]) / names[0]
                trial = job / 'trial-1'
                trial.mkdir(parents=True)
                (trial / 'result.json').write_text(json.dumps({'task_name': names[0], 'reward_valid': True,
                                                                'verifier_result': {'rewards': {'reward': 0.0}}}))
                (trial / 'verifier').mkdir()
                (trial / 'verifier' / 'ctrf.json').write_text(json.dumps({'results': {'summary': {
                    'tests': 3, 'passed': 2, 'failed': 1,
                }}}))
                return CompletedProcess(command, 0)

            args = ['--dataset-dir', str(dataset), '--jobs-dir', str(jobs), '--run', '--cached-only']
            for name in names:
                args.extend(('--task', name))
            with patch.object(run_harbor, 'TASKS', profiles), patch.object(run_batch, 'PROJECT', install), patch.object(
                    run_batch, 'official_images', images), patch.object(run_batch, 'prepare_images', prepare), patch.object(
                    run_batch, 'load_config', return_value=SimpleNamespace(api_key='test-key',
                                                                            base_url='https://api.deepseek.com')), patch(
                    'shutil.which', return_value='/test/uvx'), patch('subprocess.run', side_effect=harbor) as process, patch.dict(
                    'os.environ', {'DOCKER_DEFAULT_PLATFORM': 'linux/amd64'}), patch(
                    'sys.stdout', new_callable=io.StringIO):
                self.assertEqual(run_batch.main(args), 2)
            process.assert_called_once()
            report = json.loads(next(jobs.glob('*/batch-summary.json')).read_text())
            self.assertEqual(report['totals'], {'selected': 2, 'valid_rewards': 1, 'mean_reward': 0.0})
            self.assertEqual([row['status'] for row in report['tasks']], ['scored', 'images_unavailable'])
            self.assertEqual(report['tasks'][0]['official_checks'], {'tests': 3, 'passed': 2, 'failed': 1})
            self.assertEqual(report['runner_sha256'], run_batch.runner_digest(install))
            self.assertEqual(report['protocol']['dataset'], 'terminal-bench/terminal-bench@5')
            self.assertEqual(report['protocol']['reasoning_effort'], 'low')
            self.assertEqual(report['protocol']['max_output_tokens'], 65536)
            self.assertEqual(report['protocol']['api_timeout_seconds'], 180)
            self.assertEqual(report['protocol']['attempts_per_task'], 1)
            self.assertNotIn('test-key', json.dumps(report))
