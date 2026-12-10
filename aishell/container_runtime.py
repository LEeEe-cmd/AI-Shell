"""Disposable Docker backend: no host mounts, no network, no API credential."""

import asyncio
import json
import shutil
from uuid import uuid4

from .core import AIShellError
from .terminal import Observation


class DockerRuntime:
    container_only = True

    def __init__(self, image, output_limit=16384):
        if not isinstance(image, str) or not image or image.startswith('-'):
            raise AIShellError('需要明确指定本地 Docker 镜像。')
        if type(output_limit) is not int or not 1024 <= output_limit <= 1048576:
            raise AIShellError('容器输出上限须为 1024–1048576 字节。')
        self.image, self.output_limit = image, output_limit
        self.name = 'aishell-task-' + uuid4().hex[:16]
        self.docker = shutil.which('docker')
        self.running = False
        self._removed = False
        self._close_lock = asyncio.Lock()

    async def _control(self, *args):
        process = await asyncio.create_subprocess_exec(self.docker, *args,
                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(process.communicate(), 30)
        except BaseException:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise
        if process.returncode:
            raise AIShellError('Docker 操作失败：' + err.decode(errors='replace')[-1000:])
        return out.decode(errors='replace')

    async def __aenter__(self):
        if not self.docker:
            raise AIShellError('未找到 Docker，请先安装并启动 Docker。')
        data = json.loads(await self._control('image', 'inspect', self.image))
        if data[0]['Config'].get('Volumes'):
            raise AIShellError('此模式不使用声明了自动挂载卷的镜像。')
        self.image_id = data[0]['Id']
        try:
            await self._control('run', '-d', '--name', self.name, '--pull=never', '--network', 'none',
                                '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                                '--pids-limit', '128', '--memory', '512m', '--cpus', '1', '--user', '65534:65534',
                                '--tmpfs', '/workspace:rw,nosuid,nodev,size=64m,mode=1777',
                                '--tmpfs', '/tmp:rw,nosuid,nodev,size=64m,mode=1777', '--workdir', '/workspace',
                                '--entrypoint', '/bin/sh', self.image_id, '-c', 'exec sleep 2147483647')
        except BaseException:
            await self.close()
            raise
        self.running = True
        return self

    async def close(self):
        async with self._close_lock:
            if self._removed:
                return
            try:
                await self._control('rm', '-f', '-v', self.name)
            except AIShellError as exc:
                if 'No such container' not in str(exc):
                    raise
            self.running = False
            self._removed = True

    async def __aexit__(self, *exc):
        await self.close()

    async def execute(self, command, cwd, timeout):
        if not self.running:
            return Observation(status='backend_stopped', exit_code=-1)
        process = await asyncio.create_subprocess_exec(self.docker, 'exec', '--workdir', cwd, self.name,
                         '/bin/sh', '-c', command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        output = [bytearray(), bytearray()]
        truncated = False
        limit = asyncio.Event()

        async def read(stream, index):
            nonlocal truncated
            while True:
                chunk = await stream.read(4096)
                if not chunk:
                    return
                available = self.output_limit - sum(map(len, output))
                output[index].extend(chunk[:available])
                if len(chunk) > available:
                    truncated = True
                    limit.set()

        tasks = [asyncio.create_task(read(process.stdout, 0)), asyncio.create_task(read(process.stderr, 1))]
        completion = asyncio.gather(*tasks, process.wait())
        limit_waiter = asyncio.create_task(limit.wait())
        status = 'completed'
        try:
            done, _ = await asyncio.wait((completion, limit_waiter), timeout=timeout,
                                         return_when=asyncio.FIRST_COMPLETED)
            if truncated or limit_waiter in done:
                status = 'output_limit'
                await self.close()
            elif completion not in done:
                status = 'timeout'
                await self.close()
            if completion in done:
                await completion
            else:
                await asyncio.wait_for(asyncio.shield(completion), 10)
        except BaseException:
            await self.close()
            raise
        finally:
            limit_waiter.cancel()
            await asyncio.gather(limit_waiter, return_exceptions=True)
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if process.returncode is None:
                process.kill()
                await process.communicate()
            if not completion.done():
                completion.cancel()
            await asyncio.gather(completion, return_exceptions=True)
        return Observation(*(part.decode(errors='replace') for part in output),
                           process.returncode, status, truncated)
