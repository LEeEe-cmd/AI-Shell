"""Run the AI Shell editor against a reviewed local Terminal-Bench task."""

import argparse
import hashlib
import json
from pathlib import Path
import os
import shutil
import subprocess

from evaluation.harbor_tasks import TASKS
from evaluation.docker_images import official_images, prepare_images


PROJECT = Path(__file__).resolve().parents[1]
CONFIG_PATH_ENV = 'AISHELL_HARBOR_CONFIG'
BENCHMARK_MODEL = 'deepseek/deepseek-flash'
HARBOR_VERSION = '0.28.0'
BENCHMARK_API_TIMEOUT = 180


def validate_task(task):
    profile = TASKS.get(task.name)
    if profile is None:
        raise ValueError('Choose a reviewed @5 task: ' + ', '.join(TASKS))
    try:
        manifest = (task / 'task.toml').read_bytes()
        instruction = (task / 'instruction.md').read_bytes()
    except OSError:
        raise ValueError(f'Missing or unreadable @5 task: {task}') from None
    # Harbor transforms instructions during loading. Validate the original file here,
    # and the delivered instruction separately in the agent.
    if (hashlib.sha256(manifest).hexdigest() != profile.manifest_sha256
            or hashlib.sha256(instruction).hexdigest() != profile.instruction_file_sha256):
        raise ValueError(f'Task manifest or instruction differs from the reviewed @5 revision: {task.name}')
    return profile


def harbor_environment(project):
    env = dict(os.environ)
    env['PYTHONPATH'] = str(project)
    docker_bin = Path('/Applications/Docker.app/Contents/Resources/bin')
    if (docker_bin / 'docker').is_file():
        env['PATH'] = os.pathsep.join((str(docker_bin), env.get('PATH', '')))
    return env


def run_command(prefix, task, jobs_dir, job_name, variant, timeout_multiplier):
    return [*prefix, 'run', '--path', str(task), '--env', 'docker', '--n-concurrent', '1',
            '--agent', 'evaluation.harbor_agent:AIShellAgent', '--model', BENCHMARK_MODEL, '--max-retries', '0',
            '--jobs-dir', str(jobs_dir), '--job-name', job_name,
            '--agent-timeout-multiplier', str(timeout_multiplier), '--ak', 'variant=' + variant,
            '--ak', 'task_name=' + task.name]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task', required=True, type=Path)
    parser.add_argument('--jobs-dir', required=True, type=Path)
    parser.add_argument('--job-name', required=True)
    parser.add_argument('--variant', choices=('baseline', 'coordinated', 'reviewed', 'probed', 'focused', 'tested'),
                        default='coordinated')
    parser.add_argument('--checkpoint-trial', type=Path)
    parser.add_argument('--prepare-images', action='store_true', help='Pull and verify pinned images before running.')
    parser.add_argument('--cached-only', action='store_true', help='Require cached images and skip image downloads.')
    parser.add_argument('--image-pull-timeout', type=int, default=75, metavar='SECONDS',
                        help='Maximum time for each image pull attempt. Default: 75.')
    preflight = parser.add_mutually_exclusive_group()
    preflight.add_argument('--images-only', action='store_true', help='Prepare images and exit without running AI Shell.')
    preflight.add_argument('--regrade-trial', type=Path, help='Regrade saved artifacts with the official verifier.')
    args = parser.parse_args()

    task = args.task.resolve()
    manifest = task / 'task.toml'
    try:
        profile = validate_task(task)
    except ValueError as exc:
        parser.error(str(exc))
    if args.variant not in profile.supported_variants:
        parser.error(f'{task.name} supports these variants: ' + ', '.join(profile.supported_variants))
    if args.job_name in ('', '.', '..') or Path(args.job_name).name != args.job_name:
        parser.error('--job-name must be a single directory name.')
    if args.image_pull_timeout <= 0:
        parser.error('--image-pull-timeout must be positive.')
    if args.checkpoint_trial and (not profile.checkpoint_checksum or args.variant != 'focused'
                                  or not (args.checkpoint_trial / 'result.json').is_file()
                                  or args.images_only or args.regrade_trial):
        parser.error('--checkpoint-trial requires a supported task, a completed trial and --variant focused.')
    if args.regrade_trial:
        try:
            prior = json.loads((args.regrade_trial / 'result.json').read_text(encoding='utf-8'))
            if prior['task_name'].split('/')[-1] != task.name or not (args.regrade_trial / 'artifacts').is_dir():
                raise ValueError('Expected artifacts for the selected task.')
        except (OSError, TypeError, KeyError, AttributeError, ValueError) as exc:
            parser.error(f'Cannot regrade this saved trial. {exc}')
    env = harbor_environment(PROJECT)
    jobs_dir = args.jobs_dir.resolve()
    if args.images_only or args.prepare_images or args.cached_only or args.regrade_trial or args.variant == 'tested':
        try:
            images = official_images(manifest)
        except ValueError as exc:
            parser.error(str(exc))
        if args.regrade_trial:
            images = {'verifier': images['verifier']}
        if not prepare_images(images, env, jobs_dir / (args.job_name + '-images.json'),
                              pull=not args.cached_only, pull_timeout=args.image_pull_timeout):
            print('Docker images are not ready. No model was called and no benchmark score was recorded.')
            return 2
        if args.images_only:
            return 0
    harbor = shutil.which('uvx')
    if not harbor:
        parser.error('uvx is required to start Harbor.')
    if args.regrade_trial:
        command = [harbor, '--from', f'harbor=={HARBOR_VERSION}', 'harbor', 'trials', 'regrade', str(args.regrade_trial.resolve()), '-p', str(task),
                   '--trial-name', args.job_name, '--trials-dir', str(jobs_dir)]
        return subprocess.run(command, cwd=PROJECT, env=env, check=False).returncode
    command = run_command([harbor, '--from', f'harbor=={HARBOR_VERSION}', 'harbor'], task, jobs_dir, args.job_name, args.variant, 0.015625)
    if args.checkpoint_trial:
        command.extend(('--ak', 'checkpoint_dir=' + str(args.checkpoint_trial.resolve())))
    return subprocess.run(command, cwd=PROJECT, env=env, check=False).returncode


if __name__ == '__main__':
    raise SystemExit(main())
