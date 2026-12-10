"""Opt-in real Docker checks: set AISHELL_TEST_IMAGE to a cached POSIX image."""

import json
import os
import subprocess
import unittest

from aishell.container_runtime import DockerRuntime


@unittest.skipUnless(os.environ.get('AISHELL_TEST_IMAGE'), 'Set AISHELL_TEST_IMAGE for real Docker checks')
class ContainerRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, output_limit=1024):
        runtime = await DockerRuntime(os.environ['AISHELL_TEST_IMAGE'], output_limit).__aenter__()
        self.addAsyncCleanup(runtime.close)
        return runtime

    def assert_removed(self, runtime):
        self.assertNotEqual(subprocess.run([runtime.docker, 'inspect', runtime.name],
                                          capture_output=True).returncode, 0)

    async def test_container_files_and_isolation(self):
        runtime = await self.start()
        info = json.loads(await runtime._control('inspect', runtime.name))[0]
        self.assertEqual(info['HostConfig']['NetworkMode'], 'none')
        self.assertTrue(info['HostConfig']['ReadonlyRootfs'])
        self.assertFalse(any(mount['Type'] == 'bind' for mount in info['Mounts']))
        self.assertFalse(any(item.startswith('DEEPSEEK_API_KEY=') for item in info['Config']['Env']))
        result = await runtime.execute('mkdir data; printf sample > data/new.txt; cat data/new.txt', '/workspace', 5)
        self.assertEqual(result.stdout, 'sample')
        self.assertEqual(result.exit_code, 0)
        rejected = await runtime.execute('touch /outside-workspace', '/workspace', 5)
        self.assertNotEqual(rejected.exit_code, 0)
        await runtime.close()
        self.assert_removed(runtime)

    async def test_deadline_removes_background_processes(self):
        runtime = await self.start()
        result = await runtime.execute('sleep 30 & wait', '/workspace', .3)
        self.assertEqual(result.status, 'timeout')
        self.assert_removed(runtime)

    async def test_output_overflow_drains_and_removes_container(self):
        runtime = await self.start()
        result = await runtime.execute('yes flood', '/workspace', 10)
        self.assertEqual(result.status, 'output_limit')
        self.assertTrue(result.truncated)
        self.assertLessEqual(len(result.stdout.encode()) + len(result.stderr.encode()), 1024)
        self.assert_removed(runtime)
