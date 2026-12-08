"""Map approved Harbor files and checks to the generic Docker runner."""

import re

from aishell.check_sandbox import run_sandbox_checks
from evaluation.docker_images import image_digest


def failed_checks(profile, report):
    return {check.name: {'command': check.argv, **({'behavior': check.description} if check.description else {}),
                         **report['checks'][check.name]}
            for check in profile.public_checks
            if report.get('checks', {}).get(check.name, {}).get('status') in ('failed', 'timeout')}


def traceback_targets(profile, failures):
    prefix = profile.workspace.relative_to('/app')
    traces = {
        name for row in failures.values()
        for name in re.findall(r'^\s*File "/work/project/([^"\n]+)", line \d+', row['stderr'], flags=re.MULTILINE)
    }
    return tuple(name for name in profile.editable if str(prefix / name) in traces)


def run_public_checks(profile, image, updates):
    if any(path not in profile.editable for path in updates):
        raise ValueError('Public checks received a file outside the editable scope.')
    prefix = profile.workspace.relative_to('/app')
    candidate = {str(prefix / path): data for path, data in updates.items()}
    return run_sandbox_checks(image_digest(image), profile.public_checks, candidate, platform='linux/amd64')
