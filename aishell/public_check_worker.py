"""Run approved public checks against a private copy of the project in Docker."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryFile
from time import monotonic
from zipfile import ZipFile


def run_check(root, check):
    started = monotonic()
    code = None
    with TemporaryFile() as stdout, TemporaryFile() as stderr:
        try:
            code = subprocess.run(check['argv'], cwd=root, stdout=stdout, stderr=stderr,
                                  timeout=check['timeout'], check=False).returncode
            status = 'finished'
        except subprocess.TimeoutExpired:
            status = 'timeout'
        except OSError:
            status = 'unavailable'
        stdout.seek(0)
        expected = check['expected_stdout']
        output_matches = expected is None or expected.encode('utf-8') in stdout.read(65536)
        if status == 'finished':
            status = 'passed' if code == check['expected_exit'] and output_matches else 'failed'
        return {'status': status, 'exit_code': code, 'expected_exit': check['expected_exit'],
                'expected_stdout': expected, 'seconds': round(monotonic() - started, 3),
                'stdout': tail(stdout), 'stderr': tail(stderr)}


def tail(stream):
    end = stream.seek(0, 2)
    stream.seek(max(0, end - 1200))
    return stream.read().decode('utf-8', errors='replace')


def main():
    root = Path('/work/project')
    shutil.copytree(sys.argv[1], root, symlinks=True,
                    ignore=shutil.ignore_patterns('__pycache__', '.git', 'build', 'node_modules'))
    with ZipFile('/inputs/changes.zip') as patch:
        for name in patch.namelist():
            target = root / name
            if target != target.resolve() or root not in target.parents or not target.is_file():
                raise ValueError('Candidate path must be an existing regular file inside the project.')
            target.write_bytes(patch.read(name))
    checks = json.loads(Path('/inputs/checks.json').read_text(encoding='utf-8'))
    print(json.dumps({check['name']: run_check(root, check) for check in checks}))


if __name__ == '__main__':
    main()
