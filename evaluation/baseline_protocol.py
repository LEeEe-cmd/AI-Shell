"""Task selection and message checks that do not inspect solutions or verifiers."""

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re


def table_value(text, section, key, default=None):
    table = re.search(r'^\[' + re.escape(section) + r'\]\s*\n(.*?)(?=^\[|\Z)',
                      text, re.MULTILINE | re.DOTALL)
    match = re.search(r'^' + re.escape(key) + r'\s*=\s*("[^"\n]*"|\d+(?:\.\d+)?)',
                      table[1], re.MULTILINE) if table else None
    return json.loads(match[1]) if match else default


def known_tasks(results, registered):
    names = set(registered)
    for path in results.rglob('result.json'):
        try:
            name = json.loads(path.read_text()).get('task_name')
            if isinstance(name, str):
                names.add(name.split('/')[-1])
        except (OSError, ValueError, AttributeError):
            continue
    return names


def task_record(task):
    return {'manifest_sha256': hashlib.sha256((task / 'task.toml').read_bytes()).hexdigest(),
            'instruction_sha256': hashlib.sha256((task / 'instruction.md').read_bytes()).hexdigest()}


def select_holdout(dataset, excluded, count=3, seed='AI-Shell-holdout-v1-20261210'):
    """Select by public metadata and a fixed hash, never by achieved scores."""
    candidates = []
    for path in sorted(dataset.glob('*/task.toml')):
        text = path.read_text()
        if path.parent.name in excluded or table_value(text, 'metadata', 'category') != 'Software':
            continue
        if any(table_value(text, section, 'memory_mb', 10**9) > 4096 or
               table_value(text, section, 'gpus', 0) != 0
               for section in ('environment', 'verifier.environment')):
            continue
        if table_value(text, 'verifier', 'timeout_sec', 10**9) > 900:
            continue
        candidates.append(path.parent.name)
    ordered = sorted(candidates, key=lambda name: hashlib.sha256((seed + ':' + name).encode()).hexdigest())
    if len(ordered) < count:
        raise ValueError('Not enough eligible new tasks; do not silently substitute practiced tasks.')
    selected = ordered[:count]
    return {'schema': 1, 'created_at': datetime.now(timezone.utc).isoformat(), 'seed': seed,
            'selection': 'Software; agent/verifier <=4096MB; no GPU; verifier <=900s; SHA256(seed:name)',
            'scope': 'new to the recorded local project, not guaranteed unseen in model training',
            'excluded_development_tasks': sorted(excluded), 'candidate_pool': sorted(candidates),
            'selected': selected, 'tasks': {name: task_record(dataset / name) for name in selected},
            'agent_seconds': 900, 'max_decision_rounds': 20, 'attempts': 1,
            'ai_shell_policy': 'existing discovery solver; /app only; no registered per-task checks or file lists; internal ceiling 10 calls'}


def reasoning_messages(messages):
    """Recover actual response fields; preserve empty strings without inventing text."""
    result = []
    for original in messages:
        message = dict(original)
        if message.get('role') == 'assistant' and not isinstance(message.get('reasoning_content'), str):
            stored = (message.get('provider_specific_fields') or {}).get('reasoning_content')
            if not isinstance(stored, str):
                response = (message.get('extra') or {}).get('response') or {}
                choices = response.get('choices') or []
                stored = (choices[0].get('message') or {}).get('reasoning_content') if choices else None
            if not isinstance(stored, str):
                raise ValueError('Assistant history has no original reasoning field; refusing fabricated history.')
            message['reasoning_content'] = stored
        result.append(message)
    return result


def reasoning_audit(messages):
    assistants = [message for message in messages if message.get('role') == 'assistant']
    return {'assistant_messages': len(assistants),
            'missing_reasoning': sum(not isinstance(message.get('reasoning_content'), str) for message in assistants),
            'empty_reasoning': sum(message.get('reasoning_content') == '' for message in assistants)}
