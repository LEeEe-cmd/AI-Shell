"""Prepare the official, digest-pinned images used by a reviewed task."""

import json
import re
import shutil
import subprocess
from time import monotonic, sleep


def image_digest(image):
    if isinstance(image, str):
        match = re.fullmatch(r'(harborframework/terminal-bench)(?::[\w.-]+)?@(sha256:[0-9a-f]{64})', image)
        if match:
            return '@'.join(match.groups())
    return None


def official_images(manifest):
    # The launcher checks the full manifest hash first. These sections in the
    # pinned revisions use one literal docker_image value on its own line.
    images = {}
    section = ''
    for line in manifest.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if line.startswith('['):
            section = line
        match = re.fullmatch(r'docker_image\s*=\s*"([^"]+)"', line)
        if match and section in ('[environment]', '[verifier.environment]'):
            images[section] = image_digest(match[1])
    if not all(images.get(name) for name in ('[environment]', '[verifier.environment]')):
        raise ValueError('Official agent and verifier image digests could not be read from this revision.')
    return {'agent': images['[environment]'], 'verifier': images['[verifier.environment]']}


def _docker(command, env, timeout, expected_stdout=None):
    start = monotonic()
    try:
        result = subprocess.run(command, env=env, capture_output=True, text=True, errors='replace',
                                timeout=timeout, check=False)
        status = 'ok' if result.returncode == 0 else 'error'
        if status == 'error':
            message = result.stderr.casefold()
            if any(part in message for part in ('deadline exceeded', 'timeout', 'eof', 'connection reset')):
                status = 'network_error'
            elif any(part in message for part in ('unauthorized', 'denied', '429', 'rate limit')):
                status = 'registry_error'
        elif expected_stdout is not None and result.stdout.strip() != expected_stdout:
            status = 'platform_mismatch'
    except subprocess.TimeoutExpired:
        status = 'timeout'
    except OSError:
        status = 'unavailable'
    return {'status': status, 'seconds': round(monotonic() - start, 3)}


def prepare_images(images, env, report, *, pull=True, pull_timeout=75):
    docker = shutil.which('docker', path=env.get('PATH'))
    daemon = _docker([docker, 'info', '--format', '{{.ServerVersion}}'], env, 10) if docker else {'status': 'unavailable'}
    report.parent.mkdir(parents=True, exist_ok=True)
    results = {'docker': daemon, 'images': {}}
    if daemon['status'] == 'ok':
        for role, image in images.items():
            inspect = [docker, 'image', 'inspect', image, '--format', '{{.Os}}/{{.Architecture}}']
            cache = _docker(inspect, env, 10, 'linux/amd64')
            row = {'image': image, 'ready': cache['status'] == 'ok', 'cache_check': cache, 'pull_attempts': []}
            results['images'][role] = row
            if not row['ready'] and pull:
                for attempt in range(2):
                    print(f'{role} image is missing. Pull attempt {attempt + 1}/2 (up to {pull_timeout} seconds).',
                          flush=True)
                    fetch = _docker([docker, 'pull', '--platform', 'linux/amd64', image], env, pull_timeout)
                    row['pull_attempts'].append(fetch)
                    row['ready'] = _docker(inspect, env, 10, 'linux/amd64')['status'] == 'ok'
                    if row['ready']:
                        break
                    if attempt == 0:
                        sleep(2)
            print(f'{role} image: ' + ('ready' if row['ready'] else 'not ready'), flush=True)
    ready = daemon['status'] == 'ok' and len(results['images']) == len(images) and all(
        row['ready'] for row in results['images'].values()
    )
    results['ready'] = ready
    report.write_text(json.dumps(results, indent=2) + '\n', encoding='utf-8')
    print(f'Image preparation report: {report}', flush=True)
    return ready
