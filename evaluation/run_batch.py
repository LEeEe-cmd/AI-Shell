"""Prepare or run a fixed batch of Terminal-Bench @5 coding tasks."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import platform
import re
import shutil
import subprocess
from time import monotonic
import sys

from aishell.core import AIShellError, load_config
from aishell.repository import REASONING_EFFORT, REASONING_MAX_TOKENS
from evaluation.adaptive import GROUPED_MODEL_CALLS, MODEL_CALLS
from evaluation.docker_images import official_images, prepare_images
from evaluation.harbor_tasks import TRANSFER_TASKS
from evaluation.run_harbor import BENCHMARK_API_TIMEOUT, BENCHMARK_MODEL, CONFIG_PATH_ENV, HARBOR_VERSION, PROJECT, harbor_environment, run_command, validate_task


DEFAULT_TASKS = tuple(sorted(TRANSFER_TASKS))


def base_agent_seconds(manifest):
    content = manifest.read_text(encoding='utf-8')
    agent = re.search(r'^\[agent\][^\n]*\n([^\[]+)', content, flags=re.MULTILINE)
    timeout = re.search(r'^timeout_sec\s*=\s*(\d+(?:\.\d+)?)\s*$', agent[1], flags=re.MULTILINE) if agent else None
    if not timeout or not float(timeout[1]) > 0:
        raise ValueError('Invalid agent timeout in ' + str(manifest))
    return float(timeout[1])


def runner_files(project):
    return sorted(path for directory in ('aishell', 'evaluation') for path in (project / directory).glob('*.py'))


def runner_digest(project):
    digest = hashlib.sha256()
    for path in runner_files(project):
        digest.update(path.relative_to(project).as_posix().encode() + b'\0')
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def freeze_runner(project, destination):
    for path in runner_files(project):
        target = destination / path.relative_to(project)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    return runner_digest(destination)


def save_summary(directory, result):
    scores = [row['reward'] for row in result['tasks'] if row.get('reward') is not None]
    result['totals'] = {
        'selected': len(result['tasks']), 'valid_rewards': len(scores),
        'mean_reward': round(sum(scores) / len(scores), 6) if scores else None,
    }
    pending = directory / '.batch-summary.tmp'
    pending.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    pending.replace(directory / 'batch-summary.json')


def official_check_counts(path):
    try:
        summary = json.loads(path.read_text(encoding='utf-8'))['results']['summary']
        counts = {key: summary[key] for key in ('tests', 'passed', 'failed')}
        if all(type(value) is int and value >= 0 for value in counts.values()):
            return counts
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def trial_summary(job_dir, task_name, exit_code):
    trials = sorted(job_dir.glob('*/result.json'))
    row = {'job_exit': exit_code, 'job_dir': str(job_dir), 'reward': None}
    if len(trials) != 1:
        return {**row, 'status': 'no_trial_result' if not trials else 'unexpected_trial_count'}
    try:
        trial = json.loads(trials[0].read_text(encoding='utf-8'))
        if trial['task_name'].split('/')[-1] != task_name:
            raise ValueError('Wrong task')
        exception = trial.get('exception_info') or {}
        judged = trial.get('verifier_result') or {}
        reward = (judged.get('rewards') or {}).get('reward')
        valid = trial.get('reward_valid') is True and type(reward) in (int, float) and math.isfinite(reward)
        agent = trial.get('agent_result') or {}
        metadata = agent.get('metadata') or {}
        adaptive = metadata.get('adaptive') or {}
        failure = exception.get('exception_type')
        if valid:
            status = 'scored_with_exception' if exception else 'scored'
        elif failure and 'timeout' in failure.lower():
            status = 'timeout'
        else:
            status = 'trial_exception' if exception else 'unscored'
        return {**row, 'trial_result': str(trials[0]), 'status': status, 'exception_type': failure,
                'reward': reward if valid else None,
                'official_checks': official_check_counts(trials[0].parent / 'verifier' / 'ctrf.json'),
                'model_requests': metadata.get('model_requests'),
                'agent_seconds': metadata.get('agent_seconds'), 'tokens': metadata.get('usage'),
                'agent_decision': adaptive.get('decision'), 'written': metadata.get('written'),
                'discovery': metadata.get('discovery'), 'agent_issue': metadata.get('proposal_issue'),
                'work_groups': adaptive.get('groups'), 'draft_review': adaptive.get('draft_review'),
                'final_requirements': adaptive.get('final_requirements'),
                'path_resolution': adaptive.get('path_resolution')}
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return {**row, 'status': 'unreadable_trial_result'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset-dir', type=Path,
                        default=Path.home() / 'Downloads' / 'terminal-bench-4.1.0' / 'terminal-bench')
    parser.add_argument('--jobs-dir', type=Path, default=Path.home() / 'Downloads' / 'terminal-bench-results')
    parser.add_argument('--task', action='append', choices=DEFAULT_TASKS, help='A reviewed task. Repeat to select a subset.')
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--prepare', action='store_true', help='Check or pull Docker images only.')
    actions.add_argument('--run', action='store_true', help='Run once per task with the frozen agent.')
    parser.add_argument('--variant', choices=('discovery', 'adaptive'), default='discovery',
                        help='Discover repository files or reuse the previously registered scope.')
    parser.add_argument('--cached-only', action='store_true', help='Skip image pulls in --prepare or --run.')
    parser.add_argument('--agent-seconds', type=int, help='Agent time budget. Defaults to 720s or 480s in adaptive.')
    parser.add_argument('--image-pull-timeout', type=int, default=75)
    args = parser.parse_args(argv)
    if args.agent_seconds is None:
        args.agent_seconds = 720 if args.variant == 'discovery' else 480
    model_budget = GROUPED_MODEL_CALLS if args.variant == 'discovery' else MODEL_CALLS
    if args.agent_seconds <= 0 or args.image_pull_timeout <= 0:
        parser.error('Time budgets must be positive.')
    if args.cached_only and not (args.prepare or args.run):
        parser.error('--cached-only requires --prepare or --run.')
    names = tuple(args.task or DEFAULT_TASKS)
    if len(set(names)) != len(names):
        parser.error('Each task can enter the batch only once.')
    dataset = args.dataset_dir.resolve()
    rows = []
    try:
        for name in names:
            path = dataset / name
            manifest = path / 'task.toml'
            profile = validate_task(path)
            if args.variant not in profile.supported_variants:
                raise ValueError(f'{name} has no {args.variant} source scope.')
            row = {'task': name, 'path': str(path), 'status': 'selected',
                   'manifest_sha256': profile.manifest_sha256, 'instruction_sha256': profile.instruction_file_sha256,
                   'images': official_images(manifest), 'public_checks': [check.name for check in profile.public_checks],
                   'timeout_multiplier': args.agent_seconds / base_agent_seconds(manifest)}
            rows.append(row)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    print(f'{len(rows)} tasks · {args.variant} · {BENCHMARK_MODEL} · at most {model_budget} model calls/task · '
          f'{args.agent_seconds}s agent budget', flush=True)
    for row in rows:
        print('  ' + row['task'] + ' | public checks: ' + (', '.join(row['public_checks']) or 'none'), flush=True)
    if not (args.prepare or args.run):
        print('Task list verified. Use --prepare to prepare images or --run to start the batch.')
        return 0

    harbor = shutil.which('uvx') if args.run else None
    if args.run:
        if not harbor:
            parser.error('uvx is required to start Harbor.')
        try:
            config = load_config(PROJECT / 'config.local.json')
            if not config.api_key or config.base_url.rstrip('/') != 'https://api.deepseek.com':
                raise AIShellError('Use the local DeepSeek configuration.')
        except AIShellError as exc:
            parser.error(str(exc))
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%fZ')
    directory = args.jobs_dir.resolve() / ('aishell-' + (args.variant if args.run else 'prepare') + '-' + stamp)
    directory.mkdir(parents=True, exist_ok=False)
    project = directory / 'runner' if args.run else PROJECT
    fingerprint = freeze_runner(PROJECT, project) if args.run else runner_digest(PROJECT)
    result = {'mode': 'run' if args.run else 'prepare', 'dataset_dir': str(dataset), 'variant': args.variant,
              'model': BENCHMARK_MODEL, 'harbor_version': HARBOR_VERSION, 'runner_sha256': fingerprint,
              'agent_seconds': args.agent_seconds, 'max_model_calls_per_task': model_budget,
              'protocol': {'dataset': 'terminal-bench/terminal-bench@5',
                           'thinking': 'enabled', 'reasoning_effort': REASONING_EFFORT,
                           'max_output_tokens': REASONING_MAX_TOKENS,
                           'api_timeout_seconds': BENCHMARK_API_TIMEOUT,
                           'task_platform': 'linux/amd64', 'attempts_per_task': 1,
                           'initial_state': 'original_task_environment',
                           'feedback': 'reviewed_public_checks',
                           'launcher_python': sys.version.split()[0],
                           'host_os': platform.system(), 'host_architecture': platform.machine()},
              'tasks': rows, 'state': 'preparing_images'}
    save_summary(directory, result)
    env = harbor_environment(project)
    env[CONFIG_PATH_ENV] = str(PROJECT / 'config.local.json')
    # Official task images are checked separately as amd64. Harbor also uses
    # native helper containers, which inherit this setting if it is present.
    env.pop('DOCKER_DEFAULT_PLATFORM', None)
    spec = {image: image for row in rows for image in row['images'].values()}
    image_report = directory / 'images.json'
    try:
        prepare_images(spec, env, image_report, pull=not args.cached_only, pull_timeout=args.image_pull_timeout)
        readiness = json.loads(image_report.read_text(encoding='utf-8'))['images']
        for row in rows:
            missing = [role for role, image in row['images'].items() if not readiness.get(image, {}).get('ready')]
            row['missing_images'] = missing
            row['status'] = 'images_unavailable' if missing else 'ready'
        result['state'] = 'running' if args.run else 'prepared'
        save_summary(directory, result)
        if args.run:
            prefix = [harbor, '--from', f'harbor=={HARBOR_VERSION}', 'harbor']
            for row in rows:
                if row['status'] != 'ready':
                    continue
                task = Path(row['path'])
                try:
                    validate_task(task)
                except ValueError:
                    row['status'] = 'task_changed_after_preparation'
                    save_summary(directory, result)
                    continue
                row['status'] = 'running'
                save_summary(directory, result)
                command = run_command(prefix, task, directory, task.name, args.variant, row['timeout_multiplier'])
                print('Running ' + task.name, flush=True)
                start = monotonic()
                try:
                    completed = subprocess.run(command, cwd=project, env=env, check=False)
                except OSError:
                    row['status'] = 'harbor_launch_failed'
                else:
                    row.update(trial_summary(directory / task.name, task.name, completed.returncode))
                row['elapsed_seconds'] = round(monotonic() - start, 3)
                save_summary(directory, result)
            result['state'] = 'finished'
    except KeyboardInterrupt:
        result['state'] = 'interrupted'
        for row in rows:
            if row['status'] == 'running':
                row['status'] = 'interrupted'
        save_summary(directory, result)
        print(f'Batch summary: {directory / "batch-summary.json"}', flush=True)
        return 130
    save_summary(directory, result)
    print(f'Batch summary: {directory / "batch-summary.json"}', flush=True)
    if args.run:
        return 0 if all(row['status'] == 'scored' and row['job_exit'] == 0 for row in rows) else 2
    return 0 if all(row['status'] == 'ready' for row in rows) else 2


if __name__ == '__main__':
    raise SystemExit(main())
