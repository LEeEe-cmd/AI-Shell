"""Host adapters for upstream agents using Harbor's original task environment."""

import asyncio
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shlex

from harbor.agents.base import BaseAgent
from harbor.agents.terminus_2.terminus_2 import Terminus2
from evaluation.baseline_protocol import reasoning_audit, reasoning_messages
from evaluation.harbor_agent import AIShellAgent
from evaluation.harbor_tasks import TaskProfile


def make_mini_model(model_name, configuration):
    from minisweagent.models.litellm_model import LitellmModel

    class DeepSeekModel(LitellmModel):
        def _prepare_messages_for_api(self, messages):
            return super()._prepare_messages_for_api(reasoning_messages(messages))

    kwargs = {**configuration.get('model_kwargs', {}), 'reasoning_effort': 'low',
              'extra_body': {'thinking': {'type': 'enabled'}}, 'max_tokens': 65536,
              'timeout': 180, 'num_retries': 0}
    return DeepSeekModel(**{**configuration, 'model_name': model_name,
                           'model_kwargs': kwargs, 'cost_tracking': 'ignore_errors'})


class BlindAIShellAgent(AIShellAgent):
    """Use the existing discovery solver without consulting the task registry."""

    def version(self):
        return 'blind-discovery-v1'

    def task_profile(self, instruction):
        digest = hashlib.sha256(instruction.strip().encode()).hexdigest()
        return TaskProfile('', digest, '', PurePosixPath('/app'), variants=('discovery',))


class PreparedTerminus(Terminus2):
    """Install pinned terminal tools offline before the upstream setup."""

    async def setup(self, environment):
        installed = await environment.exec('command -v tmux', timeout_sec=10)
        if installed.return_code == 0:
            return await super().setup(environment)
        directory = Path(os.environ['AISHELL_BASELINE_TOOLS'])
        image = environment.task_env_config.docker_image
        scoped = directory / image.rsplit('sha256:', 1)[-1][:16]
        if scoped.is_dir():
            directory = scoped
        packages = sorted((*directory.glob('*.deb'), *directory.glob('*.apk')))
        if not packages:
            raise RuntimeError('Expected offline tmux packages for the task image.')
        remote = []
        for path in packages:
            target = '/tmp/' + path.name
            await environment.upload_file(path, target)
            remote.append(target)
        install = ('apk', 'add', '--no-network', *remote) if packages[0].suffix == '.apk' else ('dpkg', '-i', *remote)
        result = await environment.exec(shlex.join(install), user='root', timeout_sec=60)
        if result.return_code:
            raise RuntimeError('Offline tmux installation failed.')
        await super().setup(environment)

    async def _query_llm(self, chat, *args, **kwargs):
        response = await super()._query_llm(chat, *args, **kwargs)
        # Upstream Chat preserves nonempty reasoning with interleaved_thinking.
        # Also retain a genuinely empty response field, without substituting text.
        if chat.messages and chat.messages[-1].get('role') == 'assistant':
            chat.messages[-1]['reasoning_content'] = response.reasoning_content
        return response

    async def run(self, instruction, environment, context):
        try:
            await super().run(instruction, environment, context)
        finally:
            if getattr(self, '_chat', None) is not None:
                context.metadata = context.metadata or {}
                context.metadata['reasoning_audit'] = reasoning_audit(self._chat.messages)


class UpstreamMiniAgent(BaseAgent):
    """Run unmodified mini-swe-agent with a synchronous Harbor environment bridge."""

    @staticmethod
    def name():
        return 'mini-swe-agent-host'

    def version(self):
        return '2.4.6'

    async def setup(self, environment):
        pass

    async def run(self, instruction, environment, context):
        import yaml
        import minisweagent
        from minisweagent.agents.default import DefaultAgent
        from minisweagent.environments.local import LocalEnvironment

        loop = asyncio.get_running_loop()

        class HarborBridge(LocalEnvironment):
            def execute(self, action, cwd='', *, timeout=None):
                future = asyncio.run_coroutine_threadsafe(
                    environment.exec(action['command'], cwd=cwd or '/app', timeout_sec=timeout or 60), loop)
                try:
                    result = future.result(timeout=70)
                    output = {'output': (result.stdout or '') + (result.stderr or ''),
                              'returncode': result.return_code, 'exception_info': ''}
                except (RuntimeError, TimeoutError) as exc:
                    future.cancel()
                    output = {'output': '', 'returncode': -1, 'exception_info': type(exc).__name__}
                self._check_finished(output)
                return output

            def get_template_vars(self, **kwargs):
                return {'system': 'Linux', 'release': '', 'version': '', 'machine': 'x86_64',
                        'cwd': '/app', **kwargs}

        configuration = yaml.safe_load((Path(minisweagent.__file__).parent / 'config/mini.yaml').read_text())
        model_configuration = configuration['model']
        model = make_mini_model(self.model_name, model_configuration)
        bridge = HarborBridge(cwd='/app', timeout=60)
        agent = DefaultAgent(model, bridge, **{**configuration['agent'],
                                              'step_limit': int(os.environ.get('AISHELL_BASELINE_ROUNDS', '10')),
                                              'cost_limit': 0,
                                              'output_path': self.logs_dir / 'mini-trajectory.json',
                                              'wall_time_limit_seconds': int(os.environ.get('AISHELL_BASELINE_SECONDS', '1500'))})
        outcome = await asyncio.to_thread(agent.run, instruction)
        data = agent.serialize()
        # Model credentials stay in the host environment and are never serialized.
        key = os.environ.get('DEEPSEEK_API_KEY', '')
        serialized = json.dumps(data, ensure_ascii=False, default=str)
        if key:
            serialized = serialized.replace(key, '[redacted]')
        (self.logs_dir / 'mini-trajectory.json').write_text(serialized, encoding='utf-8')
        usage = {'prompt_tokens': 0, 'completion_tokens': 0}
        for message in data['messages']:
            response_usage = message.get('extra', {}).get('response', {}).get('usage') or {}
            for field in usage:
                usage[field] += response_usage.get(field, 0) or 0
        context.n_input_tokens = usage['prompt_tokens']
        context.n_output_tokens = usage['completion_tokens']
        try:
            audited = reasoning_messages(data['messages'])
        except ValueError:
            audited = data['messages']
        context.metadata = {'model_requests': agent.n_calls, 'usage': usage,
                            'reasoning_audit': reasoning_audit(audited),
                            'upstream_version': minisweagent.__version__, 'exit_status': outcome.get('exit_status'),
                            'adapter': 'Harbor exec transport; upstream agent, prompts and model parser'}
