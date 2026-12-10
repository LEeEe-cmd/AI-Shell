"""Run a fixed, small same-model baseline comparison using original task images."""

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
from time import monotonic

from aishell.core import load_config
from evaluation.baseline_protocol import known_tasks, select_holdout, task_record
from evaluation.baseline_tools import prepare_terminal_tools
from evaluation.docker_images import official_images, prepare_images
from evaluation.harbor_tasks import TASKS
from evaluation.run_batch import base_agent_seconds, freeze_runner, runner_digest, trial_summary
from evaluation.run_harbor import CONFIG_PATH_ENV, HARBOR_VERSION, PROJECT, harbor_environment, run_command, validate_task


MINI_COMMIT = '04d809ceab9df28f9adaed044884180159172930'
HARBOR_COMMIT = '5e117052dfa4a6262c93fc5d5655473b0ce38969'
TASK_NAMES = ('embedding-drift-monitor', 'mvcc-lsm-compaction')
AGENTS = ('mini-swe-agent', 'terminus-2', 'ai-shell')


def summarize_run(output, row):
    """Read recorded metrics without treating a resource limit as an invalid score."""
    row = dict(row)
    result_path = row.get('trial_result')
    if not result_path:
        return row
    trial = json.loads(Path(result_path).read_text())
    agent = trial.get('agent_result') or {}
    metadata = agent.get('metadata') or {}
    row['reasoning_audit'] = metadata.get('reasoning_audit')
    audit = row['reasoning_audit']
    if audit is not None:
        row['reasoning_history_state'] = ('missing_fields' if audit['missing_reasoning'] else
                                          'preserved_with_empty_outputs' if audit['empty_reasoning'] else 'preserved')
    if row.get('model_requests') is None:
        # Terminus calls its model-decision rounds episodes. Terminal commands
        # and waits within a round are not additional model calls.
        times = metadata.get('api_request_times_msec')
        if isinstance(times, list):
            row['model_requests'] = len(times)
    if row.get('tokens') is None and agent.get('n_input_tokens') is not None:
        row['tokens'] = {'prompt_tokens': agent['n_input_tokens'],
                         'completion_tokens': agent.get('n_output_tokens')}
    row['estimated_cost_usd'] = agent.get('cost_usd')
    execution = trial.get('agent_execution') or {}
    if execution.get('started_at') and execution.get('finished_at'):
        start = datetime.fromisoformat(execution['started_at'].replace('Z', '+00:00'))
        end = datetime.fromisoformat(execution['finished_at'].replace('Z', '+00:00'))
        row['agent_seconds'] = round((end - start).total_seconds(), 3)
    mini = Path(result_path).parent / 'agent/mini-trajectory.json'
    if mini.exists():
        info = json.loads(mini.read_text()).get('info') or {}
        row['agent_exit_status'] = info.get('exit_status')
        row['estimated_cost_usd'] = (info.get('model_stats') or {}).get('instance_cost')
    log = output / (row['agent'] + '-' + row['task'] + '.log')
    if log.exists():
        row['reasoning_history_warning'] = 'assistant message is missing `reasoning_content`' in log.read_text()
    return row


def refresh_comparison(output):
    """Enrich an already finished comparison from its original trial records."""
    path = output / 'comparison.json'
    report = json.loads(path.read_text())
    if report['state'] != 'finished':
        raise ValueError('Wait until the comparison finishes before refreshing metrics.')
    report['runs'] = [summarize_run(output, row) for row in report['runs']]
    pending = output / 'comparison.tmp'
    pending.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    pending.replace(path)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mini-source', type=Path,
                        default=Path.home() / 'Downloads/AI-Shell-baselines/mini-swe-agent')
    parser.add_argument('--dataset-dir', type=Path,
                        default=Path.home() / 'Downloads/terminal-bench-4.1.0/terminal-bench')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--resume', type=Path)
    parser.add_argument('--summarize', type=Path, help='Refresh metrics from a finished comparison; no API calls.')
    parser.add_argument('--make-holdout-plan', type=Path, help='Select three new tasks by metadata; no model calls.')
    parser.add_argument('--plan', type=Path, help='Run an already selected holdout plan.')
    parser.add_argument('--pull-images', action='store_true', help='Pull missing official images before trials.')
    parser.add_argument('--image-pull-timeout', type=int, default=300)
    parser.add_argument('--prepare-only', action='store_true', help='Freeze code and prepare environments without model calls.')
    parser.add_argument('--allow-partial', action='store_true', help='Keep unavailable tasks in the record and run the ready ones.')
    args = parser.parse_args(argv)
    if args.image_pull_timeout <= 0:
        parser.error('--image-pull-timeout must be positive.')
    if args.summarize:
        refresh_comparison(args.summarize.resolve())
        return 0
    if args.make_holdout_plan:
        excluded = known_tasks(Path.home() / 'Downloads/terminal-bench-results', TASKS)
        plan = select_holdout(args.dataset_dir, excluded)
        args.make_holdout_plan.parent.mkdir(parents=True, exist_ok=True)
        with args.make_holdout_plan.open('x') as handle:
            json.dump(plan, handle, indent=2)
            handle.write('\n')
        print('Selected before task inspection: ' + ', '.join(plan['selected']))
        return 0
    plan = json.loads(args.plan.read_text()) if args.plan else None
    if args.resume:
        previous_report = json.loads((args.resume / 'comparison.json').read_text())
        if previous_report.get('holdout_plan'):
            if plan and plan != previous_report['holdout_plan']:
                parser.error('Use the original holdout plan when resuming.')
            plan = previous_report['holdout_plan']
    task_names = tuple(plan['selected']) if plan else TASK_NAMES
    seconds = plan['agent_seconds'] if plan else 1500
    rounds = plan['max_decision_rounds'] if plan else 10
    if plan:
        for name in task_names:
            if name not in plan['candidate_pool'] or Path(name).name != name or task_record(args.dataset_dir / name) != plan['tasks'][name]:
                parser.error('Task differs from the frozen selection plan: ' + name)
    source = args.mini_source.resolve()
    commit = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip()
    dirty = subprocess.check_output(['git', '-C', str(source), 'status', '--porcelain'], text=True).strip()
    if commit != MINI_COMMIT or dirty:
        parser.error('Use the unmodified mini-swe-agent source at ' + MINI_COMMIT)
    profiles = {} if plan else {name: validate_task(args.dataset_dir / name) for name in task_names}
    images = {name: official_images(args.dataset_dir / name / 'task.toml') for name in task_names}
    config = load_config(PROJECT / 'config.local.json')
    if not config.api_key or config.base_url.rstrip('/') != 'https://api.deepseek.com':
        parser.error('Configure the local DeepSeek API before running.')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    output = (args.resume or args.output or Path.home() / ('Downloads/terminal-bench-results/baselines-' + stamp)).resolve()
    output.mkdir(parents=True, exist_ok=bool(args.resume))
    runner = output / 'runner'
    if args.resume:
        report = json.loads((output / 'comparison.json').read_text())
        if runner_digest(runner) != report['runner_sha256']:
            parser.error('The saved runner snapshot has changed; start a new batch.')
        for name in task_names:
            previous = report['tasks'][name]
            current = task_record(args.dataset_dir / name)
            if (previous['manifest_sha256'] != current['manifest_sha256'] or
                    previous['instruction_sha256'] != current['instruction_sha256'] or
                    previous['images'] != images[name]):
                parser.error('The dataset differs from the saved comparison: ' + name)
    else:
        fingerprint = freeze_runner(PROJECT, runner)
        report = {'state': 'preparing', 'created_at': datetime.now(timezone.utc).isoformat(),
                  'harbor_version': HARBOR_VERSION, 'mini_commit': commit, 'runner_sha256': fingerprint,
                  'upstream_sources': {
                      'mini-swe-agent': {'url': 'https://github.com/SWE-agent/mini-swe-agent', 'commit': commit},
                      'terminus-2': {'url': 'https://github.com/harbor-framework/harbor',
                                     'tag': 'v0.28.0', 'commit': HARBOR_COMMIT}},
                  'protocol': {'dataset': 'terminal-bench/terminal-bench@5', 'model': 'deepseek/deepseek-flash',
                               'thinking': 'enabled', 'reasoning_effort': 'low', 'max_tokens': 65536,
                               'api_timeout_seconds': 180, 'agent_seconds': seconds, 'max_model_calls': rounds,
                               'attempts': 1, 'development_tasks': [] if plan else list(task_names),
                               'test_scope': 'local holdout' if plan else 'development tasks',
                               'ai_shell_internal_call_ceiling': 10,
                               'interleaved_thinking': True,
                               'adapters': {'mini-swe-agent': 'Upstream 2.4.6 DefaultAgent and LiteLLM model on host; Harbor exec bridge',
                                            'terminus-2': 'Harbor upstream Terminus2 with offline tmux setup',
                                            'ai-shell': 'blind /app discovery; no task registry' if plan else 'discovery with preconfigured public checks and reviewed file scope'}},
                  'holdout_plan': plan,
                  'tasks': {name: {**task_record(args.dataset_dir / name),
                                   'images': images[name],
                                   'aishell_public_checks': [] if plan else [asdict(check) for check in profiles[name].public_checks]}
                            for name in task_names},
                  'runs': [{'agent': agent, 'task': name, 'status': 'pending'}
                           for agent in AGENTS for name in task_names]}

    def save():
        pending = output / 'comparison.tmp'
        pending.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
        pending.replace(output / 'comparison.json')

    save()
    print('Comparison directory: ' + str(output), flush=True)
    env = harbor_environment(runner)
    env.pop('DOCKER_DEFAULT_PLATFORM', None)
    env.update(DEEPSEEK_API_KEY=config.api_key, LITELLM_LOCAL_MODEL_COST_MAP='true',
               MSWEA_SILENT_STARTUP='1', MSWEA_GLOBAL_CONFIG_DIR=str(output / 'mini-config'),
               AISHELL_BASELINE_ROUNDS=str(rounds), AISHELL_BASELINE_SECONDS=str(seconds),
               AISHELL_BASELINE_TOOLS=str(output / 'tools'))
    env[CONFIG_PATH_ENV] = str(PROJECT / 'config.local.json')
    env['PYTHONPATH'] = os.pathsep.join((str(runner), str(source / 'src')))
    all_images = {image: image for pair in images.values() for image in pair.values()}
    prepare_images(all_images, env, output / 'images.json', pull=args.pull_images,
                   pull_timeout=args.image_pull_timeout)
    prepared = json.loads((output / 'images.json').read_text())
    available = {image for image, record in prepared['images'].items() if record['ready']}
    tools = output / 'tools'
    report['offline_tools'] = {pair['agent']: prepare_terminal_tools(pair['agent'], tools, env)
                               for pair in images.values() if pair['agent'] in available}
    ready = len(available) == len(all_images) and all(row['ready'] for row in report['offline_tools'].values())
    if args.prepare_only or (plan and not ready and not args.allow_partial):
        report['state'] = 'prepared' if ready else 'preparation_incomplete'
        save()
        return 0 if ready else 2
    prefix = [shutil.which('uvx'), '--offline', '--from', f'harbor=={HARBOR_VERSION}', 'harbor']
    report['state'] = 'running'
    save()
    for row in report['runs']:
        if row['status'] not in ('pending', 'running'):
            continue
        name, agent = row['task'], row['agent']
        if not all(image in available for image in images[name].values()):
            row.update(status='images_unavailable', reward=None)
            save()
            continue
        if agent == 'terminus-2' and not report['offline_tools'][images[name]['agent']]['ready']:
            row.update(status='terminal_setup_unavailable', reward=None)
            save()
            continue
        job_name = agent + '-' + name
        if (output / job_name).exists():
            recovered = trial_summary(output / job_name, name, -1)
            if recovered['status'] in ('no_trial_result', 'unreadable_trial_result'):
                parser.error('An existing trial has no completed result. Check that no other batch is running: '
                             + str(output / job_name))
            row.update(recovered)
            row.update(summarize_run(output, row))
            save()
            continue
        task = args.dataset_dir.resolve() / name
        multiplier = seconds / base_agent_seconds(task / 'task.toml')
        command = run_command(prefix, task, output, job_name, 'discovery', multiplier)
        if agent == 'ai-shell' and plan:
            command[command.index('--agent') + 1] = 'evaluation.baseline_agents:BlindAIShellAgent'
        if agent != 'ai-shell':
            command = command[:command.index('--ak')]
            command[command.index('--agent') + 1] = ('evaluation.baseline_agents:UpstreamMiniAgent'
                                                    if agent == 'mini-swe-agent' else
                                                    'evaluation.baseline_agents:PreparedTerminus')
            if agent == 'terminus-2':
                options = {'max_turns': rounds, 'reasoning_effort': 'low', 'record_terminal_session': False,
                           'interleaved_thinking': True,
                           'enable_summarize': False,
                           'llm_call_kwargs': {'max_tokens': 65536, 'timeout': 180,
                                               'extra_body': {'thinking': {'type': 'enabled'}}}}
                for key, value in options.items():
                    command.extend(('--ak', key + '=' + json.dumps(value)))
        row['status'] = 'running'
        save()
        print('Running ' + agent + ' / ' + name, flush=True)
        started = monotonic()
        with (output / (job_name + '.log')).open('w') as log:
            completed = subprocess.run(command, cwd=runner, env=env, stdout=log, stderr=subprocess.STDOUT, check=False)
        row.update(trial_summary(output / job_name, name, completed.returncode))
        row['elapsed_seconds'] = round(monotonic() - started, 3)
        row.update(summarize_run(output, row))
        save()
        print(agent + ' / ' + name + ': ' + row['status'] + ', reward=' + str(row.get('reward')), flush=True)
    report['state'] = 'finished'
    save()
    return 0 if all(row['status'] == 'scored' for row in report['runs']) else 2


if __name__ == '__main__':
    raise SystemExit(main())
