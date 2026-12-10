import asyncio
import unittest

from aishell.core import AIShellError, Config, MalformedPlanJSON
from aishell.terminal import Observation, action, run_task


class Backend:
    container_only = True

    def __init__(self, results=()):
        self.calls = []
        self.results = iter(results)

    async def execute(self, *arguments):
        self.calls.append(arguments)
        return next(self.results, Observation(stdout='ok'))


class TerminalTests(unittest.IsolatedAsyncioTestCase):
    async def run_script(self, steps, results=(), config=None):
        backend = Backend(results)
        iterator = iter(steps)
        payloads = []

        async def model(data):
            payloads.append(str(data))
            return next(iterator)

        result = await run_task(config or Config(), 'Synthetic file task', backend,
                                max_steps=len(steps), model=model)
        return result, backend, payloads

    async def test_cannot_finish_without_check(self):
        result, backend, _ = await self.run_script([
            {'action': 'finish', 'summary': 'Unsupported claim'},
            {'action': 'exec', 'command': 'create artifact'},
            {'action': 'check', 'command': 'inspect artifact'},
            {'action': 'finish', 'summary': 'Checked actual output'}])
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['completion_evidence'], 2)
        self.assertEqual(len(backend.calls), 2)

    async def test_write_invalidates_successful_check(self):
        result, _, _ = await self.run_script([
            {'action': 'check', 'command': 'check'},
            {'action': 'exec', 'command': 'change'},
            {'action': 'finish', 'summary': 'Stale check'}])
        self.assertEqual(result['status'], 'budget_exhausted')
        self.assertIsNone(result['completion_evidence'])

    async def test_failed_check_requires_repair_and_new_check(self):
        result, _, _ = await self.run_script([
            {'action': 'check', 'command': 'test'},
            {'action': 'finish', 'summary': 'Cannot finish'},
            {'action': 'exec', 'command': 'repair'},
            {'action': 'check', 'command': 'test'},
            {'action': 'finish', 'summary': 'Now checked'}],
            [Observation(stderr='broken', exit_code=1), Observation(), Observation()])
        self.assertEqual(result['status'], 'completed')

    async def test_execution_limits_stop_loop(self):
        for status in ('timeout', 'output_limit'):
            result, backend, _ = await self.run_script([
                {'action': 'check', 'command': 'run'},
                {'action': 'finish', 'summary': 'Must not run'}], [Observation(status=status)])
            self.assertEqual(result['status'], status)
            self.assertEqual(result['model_requests'], 1)
            self.assertEqual(len(backend.calls), 1)

    async def test_redacts_observations_before_next_model_call(self):
        secret = 'a-test-credential'
        result, _, payloads = await self.run_script([
            {'action': 'check', 'command': 'inspect'}, {'action': 'finish', 'summary': 'Checked'}],
            [Observation(stdout=secret)], Config(api_key=secret))
        self.assertNotIn(secret, str(result))
        self.assertNotIn(secret, str(payloads))

    async def test_rejects_host_backend_and_invalid_limits(self):
        with self.assertRaises(AIShellError):
            await run_task(Config(), 'task', object())
        with self.assertRaises(AIShellError):
            await run_task(Config(), 'task', Backend(), seconds=float('inf'))

    async def test_model_failure_is_not_reported_as_success(self):
        progress = {}

        async def failed_model(data):
            raise AIShellError('provider unavailable')

        with self.assertRaises(AIShellError):
            await run_task(Config(), 'task', Backend(), model=failed_model, progress=progress)
        self.assertEqual(progress['status'], 'interrupted_or_error')

    async def test_malformed_json_is_bounded_and_never_executed(self):
        backend = Backend()

        async def invalid(data):
            raise MalformedPlanJSON('invalid response')

        result = await run_task(Config(), 'task', backend, model=invalid, max_steps=2)
        self.assertEqual(result['status'], 'budget_exhausted')
        self.assertEqual(result['model_requests'], 2)
        self.assertEqual(len(result['rejections']), 2)
        self.assertEqual(backend.calls, [])

    def test_action_validation(self):
        self.assertEqual(action({'action': 'exec', 'command': 'ls', 'timeout': 999}, '/workspace', 30)['timeout'], 30)
        for value in ({'action': 'exec', 'command': 'ls', 'cwd': '/app/../etc'},
                      {'action': 'exec', 'command': 'ls', 'timeout': True},
                      {'action': 'exec', 'command': 'ls', 'timeout': float('nan')},
                      {'action': 'exec', 'command': 'ls\0'}, {'action': 'unknown'}):
            with self.assertRaises(AIShellError):
                action(value, '/workspace', 30)
