"""Opt-in Harbor adapter for the shared container task loop; no task registry."""

import asyncio
from dataclasses import replace
import json
import os
import shlex

from harbor.agents.base import BaseAgent

from aishell.core import AIShellError, load_config
from aishell.terminal import Observation, run_task
from evaluation.run_harbor import CONFIG_PATH_ENV, BENCHMARK_MODEL, BENCHMARK_API_TIMEOUT


class HarborTerminal:
    container_only = True

    def __init__(self, environment):
        self.environment = environment

    async def execute(self, command, cwd, timeout):
        # GNU/BusyBox timeout supplies a process-group deadline without Python.
        wrapped = shlex.join(('timeout', '-k', '2', str(timeout), '/bin/sh', '-c', command))
        result = await self.environment.exec(wrapped, cwd=cwd, timeout_sec=timeout + 5)
        stdout, stderr = result.stdout or '', result.stderr or ''
        truncated = len(stdout.encode()) > 12000 or len(stderr.encode()) > 4000
        stdout = stdout.encode()[:12000].decode(errors='replace')
        stderr = stderr.encode()[:4000].decode(errors='replace')
        status = 'timeout' if result.return_code in (124, 137) else 'output_limit' if truncated else 'completed'
        return Observation(stdout, stderr, result.return_code, status, truncated)


class TerminalAIShellAgent(BaseAgent):
    @staticmethod
    def name():
        return 'ai-shell-terminal'

    def version(self):
        return 'container-loop-v1'

    async def setup(self, environment):
        # This adapter is for Harbor's isolated Docker task environments only.
        if environment.__class__.__module__ != 'harbor.environments.docker.docker':
            raise AIShellError('此执行入口只接受 Harbor Docker 环境。')
        if getattr(environment, '_host_mounts', None):
            raise AIShellError('此执行入口不接受额外的主机挂载。')
        result = await environment.exec('command -v sh && command -v timeout', timeout_sec=10)
        if result.return_code:
            raise AIShellError('任务镜像需要 POSIX sh 和 timeout；不要求 Python。')

    async def run(self, instruction, environment, context):
        config = load_config(os.environ.get(CONFIG_PATH_ENV))
        if not config.api_key or config.base_url.rstrip('/') != 'https://api.deepseek.com':
            raise AIShellError('需要本地 DeepSeek 配置。')
        config = replace(config, model=(self.model_name or BENCHMARK_MODEL).split('/', 1)[-1],
                         api_timeout=BENCHMARK_API_TIMEOUT, reasoning=True)
        progress = {'variant': self.version(), 'policy': 'container commands; no task-specific checks or registry'}
        context.metadata = progress
        try:
            await run_task(config, instruction, HarborTerminal(environment), cwd='/app', progress=progress,
                           max_steps=20, seconds=900)
        finally:
            context.n_input_tokens = progress.get('usage', {}).get('prompt_tokens')
            context.n_output_tokens = progress.get('usage', {}).get('completion_tokens')
            (self.logs_dir / 'ai-shell-terminal.json').write_text(json.dumps(progress, ensure_ascii=False, indent=2))
