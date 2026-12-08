"""Run explicitly selected checks in a disposable, offline Docker container."""

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Optional
from uuid import uuid4
from zipfile import ZipFile


@dataclass(frozen=True)
class PublicCheck:
    name: str
    argv: tuple[str, ...]
    expected_exit: int = 0
    timeout: int = 25
    expected_stdout: Optional[str] = None
    description: Optional[str] = None


def run_sandbox_checks(image, checks, updates, *, project=None, platform=None):
    started = monotonic()
    docker = shutil.which('docker')
    if not docker:
        mac_docker = Path('/Applications/Docker.app/Contents/Resources/bin/docker')
        docker = str(mac_docker) if mac_docker.is_file() else None
    if not docker or not image:
        return {'status': 'unavailable', 'reason': '需要已启动的 Docker 和本地测试镜像。'}
    name = 'aishell-check-' + uuid4().hex
    with TemporaryDirectory(prefix='aishell-check-') as directory:
        root = Path(directory) / 'inputs'
        root.mkdir()
        root.chmod(0o755)
        with ZipFile(root / 'changes.zip', 'w') as package:
            for path, data in updates.items():
                package.writestr(path, data)
        (root / 'checks.json').write_text(json.dumps([asdict(check) for check in checks]), encoding='utf-8')
        for item in root.iterdir():
            item.chmod(0o644)
        worker = Path(__file__).with_name('public_check_worker.py')
        command = [docker, 'run', '--rm', '--name', name, '--pull=never',
                   '--network', 'none', '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                   '--user', '65534:65534', '--pids-limit', '128', '--cpus', '2', '--memory', '2g',
                   '--tmpfs', '/tmp:rw,exec,size=256m,mode=1777', '--tmpfs', '/work:rw,exec,size=512m,mode=1777',
                   '--env', 'HOME=/tmp', '--env', 'PYTHONDONTWRITEBYTECODE=1', '--env', 'OPENBLAS_NUM_THREADS=1',
                   '--mount', f'type=bind,source={root},target=/inputs,readonly', '--mount',
                   f'type=bind,source={worker},target=/worker.py,readonly']
        source = '/app'
        if project is not None:
            source = '/checked-project'
            command.extend(('--mount', f'type=bind,source={project},target={source},readonly',
                            '--env', 'PYTHONPATH=/work/project:/work/project/src'))
        if platform:
            command.extend(('--platform', platform))
        command.extend(('--entrypoint', 'python3', image, '-I', '/worker.py', source))
        try:
            result = subprocess.run(command, capture_output=True, text=True, errors='replace',
                                    timeout=15 + sum(check.timeout for check in checks), check=False)
        except subprocess.TimeoutExpired:
            try:
                subprocess.run([docker, 'rm', '-f', name], capture_output=True, timeout=8, check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass
            return {'status': 'unavailable', 'reason': '测试容器超过启动及执行时间预算。'}
        except OSError:
            return {'status': 'unavailable', 'reason': '未能启动 Docker。'}
    seconds = round(monotonic() - started, 3)
    try:
        observations = json.loads(result.stdout) if not result.returncode else None
    except ValueError:
        observations = None
    if not isinstance(observations, dict) or set(observations) != {check.name for check in checks}:
        return {'status': 'unavailable', 'seconds': seconds,
                'reason': (result.stderr.strip() or '测试程序未返回结果。')[-900:]}
    return {'status': 'finished', 'seconds': seconds, 'checks': observations}
