"""Prepare terminal dependencies separately for each official agent image."""

import hashlib
import json
from pathlib import Path
import subprocess
from uuid import uuid4


_DOWNLOAD = r'''set -eu
if command -v tmux >/dev/null 2>&1; then touch /bundle/preinstalled; exit 0; fi
if command -v apt-get >/dev/null 2>&1; then
  set -- -o Acquire::Retries=0 -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20 -o APT::Update::Error-Mode=any
  if [ -f /run/aishell-ca.pem ]; then set -- "$@" -o Acquire::https::CaInfo=/run/aishell-ca.pem; fi
  if ! apt-get "$@" update -qq; then
    for source in /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do
      if [ -f "$source" ]; then sed -i 's,http://,https://,g' "$source"; fi
    done
    apt-get "$@" update -qq
  fi
  apt-get "$@" -o Dir::Cache::archives=/bundle --download-only --no-install-recommends install -y tmux
elif command -v apk >/dev/null 2>&1; then
  apk fetch --recursive --output /bundle tmux
else
  echo 'No supported tmux package manager in this image' >&2; exit 65
fi
'''


def prepare_terminal_tools(image, directory, env):
    target = directory / image.rsplit('sha256:', 1)[-1][:16]
    target.mkdir(parents=True, exist_ok=True)
    record_path = target / 'preparation.json'
    if record_path.exists():
        recorded = json.loads(record_path.read_text())
        if recorded.get('ready') and all((target / name).is_file() and
                                        hashlib.sha256((target / name).read_bytes()).hexdigest() == digest
                                        for name, digest in recorded['files'].items()):
            return recorded
    container = 'aishell-tools-' + uuid4().hex[:12]
    command = ['docker', 'run', '--rm', '--name', container, '--user', '0', '--pull=never', '--platform', 'linux/amd64',
               '--mount', f'type=bind,source={target},target=/bundle']
    certificates = Path('/etc/ssl/cert.pem')
    if certificates.is_file():
        command.extend(('--mount', f'type=bind,source={certificates},target=/run/aishell-ca.pem,readonly'))
    proxy = env.get('AISHELL_BASELINE_PACKAGE_PROXY')
    if proxy:
        command.extend(('--env', 'https_proxy=' + proxy, '--env', 'http_proxy=' + proxy))
    command.extend(('--entrypoint', '/bin/sh', image, '-c', _DOWNLOAD))
    try:
        result = subprocess.run(command, env=env, capture_output=True, text=True, check=False, timeout=180)
        ready = result.returncode == 0 and bool(list(target.glob('*.deb')) or
                                               list(target.glob('*.apk')) or (target / 'preinstalled').exists())
        record = {'ready': ready, 'image': image, 'exit_code': result.returncode,
                  'output_tail': (result.stdout + result.stderr)[-3000:]}
    except (OSError, subprocess.TimeoutExpired) as exc:
        subprocess.run(['docker', 'rm', '-f', container], env=env, capture_output=True, check=False, timeout=15)
        record = {'ready': False, 'image': image, 'exception': type(exc).__name__}
    record['files'] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                       for p in target.iterdir() if p.suffix in ('.deb', '.apk') or p.name == 'preinstalled'}
    record_path.write_text(json.dumps(record, indent=2) + '\n')
    return record
