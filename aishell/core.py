"""自然语言到固定操作字典。"""
import json
import math
import os
import platform
import selectors
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import shlex
from dataclasses import dataclass, field
from http.client import IncompleteRead
from pathlib import Path
from typing import Optional
from .instructions import parse_instruction
from .worker import DATA_ACTIONS, REGISTRY, READ_ACTIONS, validate, preflight

class AIShellError(Exception):
    """可安全展示的程序错误。"""


class RetryableModelError(AIShellError):
    """暂时无法获得模型回复，调用方可在用户确认后重试。"""


class MalformedPlanJSON(AIShellError):
    """模型返回的方案正文无法解析为 JSON。"""


@dataclass(frozen=True)
class Config:
    api_key: str = field(default='', repr=False)
    base_url: str = 'https://api.deepseek.com'
    model: str = 'deepseek-flash'
    api_timeout: float = 60
    execution_timeout: float = 30
    output_limit: int = 65536
    reasoning: bool = False

    def __post_init__(self):
        if type(self.reasoning) is not bool:
            raise AIShellError('reasoning 必须为布尔值。')
        if not isinstance(self.base_url, str):
            raise AIShellError('base_url 必须为 HTTPS 地址字符串。')
        try:
            url = urllib.parse.urlsplit(self.base_url)
        except ValueError:
            raise AIShellError('base_url 格式无效。') from None
        if (url.scheme != 'https' or not url.hostname or url.username
                or url.password or url.query or url.fragment):
            raise AIShellError('base_url 必须为不含账号、查询参数的 HTTPS 地址。')
        if not isinstance(self.api_key, str) or not isinstance(self.model, str) or not self.model.strip():
            raise AIShellError('密钥和模型名称必须为字符串，模型名称不能为空。')
        for value in (self.api_timeout, self.execution_timeout):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise AIShellError('超时必须是大于 0 的有限秒数。')
        if type(self.output_limit) is not int or not 1 <= self.output_limit <= 10 * 1024 * 1024:
            raise AIShellError('output_limit 必须为 1 到 10485760 的整数字节数。')


def load_config(path=None):
    """只读取明确指定的 JSON 配置，以及本程序的 DEEPSEEK_API_KEY 环境变量。"""
    data = {}
    if path is not None:
        try:
            data = json.loads(Path(path).expanduser().read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raise AIShellError('无法读取配置，请检查文件路径和 JSON 格式。') from None
        allowed = set(Config.__dataclass_fields__)
        if not isinstance(data, dict) or set(data) - allowed:
            raise AIShellError('配置包含未知字段，或不是 JSON 对象。')
    if os.environ.get('DEEPSEEK_API_KEY'):
        data['api_key'] = os.environ['DEEPSEEK_API_KEY']
    try:
        return Config(**data)
    except (TypeError, ValueError):
        raise AIShellError('配置字段类型不正确。') from None


@dataclass(frozen=True)
class Plan:
    action: Optional[str]
    _parameters: tuple
    explanation: str
    cwd: str
    status: str = 'ready'

    @property
    def parameters(self):
        return dict(self._parameters)

    @property
    def risks(self):
        return () if self.action in READ_ACTIONS or self.action is None else ('将在工作目录中创建新文件或目录；禁止覆盖。',)

    @property
    def command(self):
        return shlex.join(compile_plan(self)) if self.action else ''


def compile_plan(plan):
    try:
        params = validate(plan.action, plan.parameters)
    except ValueError as exc:
        raise AIShellError(str(exc)) from None
    # Shell 只执行程序自带的固定转发语句，模型参数始终是独立 argv 数据。
    return ['/bin/bash', '--noprofile', '--norc', '-c', 'exec "$@"', 'aishell',
            sys.executable, '-I', str(Path(__file__).with_name('worker.py').resolve()),
            working_directory(plan.cwd), plan.action, json.dumps(params, ensure_ascii=False)]


@dataclass(frozen=True)
class ExecutionResult:
    stdout: str
    stderr: str
    exit_code: Optional[int]
    duration: float
    status: str  # completed / timeout / cancelled / output_limit
    truncated: bool = False


def verified_result(action, result):
    if result.status != 'completed' or result.exit_code != 0 or result.truncated:
        return None
    try:
        evidence = json.loads(result.stdout)
    except (ValueError, TypeError):
        return None
    if (not isinstance(evidence, dict) or evidence.get('action') != action
            or evidence.get('operation_verified') is not True
            or not isinstance(evidence.get('result'), dict)):
        return None
    return evidence['result']


def working_directory(cwd):
    try:
        path = Path(cwd).expanduser().resolve(strict=True)
        if not path.is_dir():
            raise OSError()
        return str(path)
    except (OSError, RuntimeError, TypeError):
        raise AIShellError('工作目录不存在或不是目录。') from None


def parse_plan(content, cwd, *, session=False, internal=False):
    try:
        obj = json.loads(content)
    except (ValueError, TypeError):
        raise MalformedPlanJSON('模型未返回有效 JSON，本次方案未执行。') from None
    if not isinstance(obj, dict) or set(obj) != {'status', 'action', 'parameters', 'explanation'}:
        raise AIShellError('只接受 status/action/parameters/explanation；不接受 command 或脚本。')
    statuses = ('ready', 'needs_clarification', 'refused', 'verify', 'done') if session else ('ready', 'needs_clarification', 'refused')
    if obj['status'] not in statuses:
        raise AIShellError('方案状态无效。')
    explanation = obj['explanation']
    if not isinstance(explanation, str) or not explanation.strip() or len(explanation) > 4000:
        raise AIShellError('操作说明为空或格式不正确。')
    if obj['status'] in ('ready', 'verify'):
        if isinstance(obj['action'], str) and obj['action'] in DATA_ACTIONS and not internal:
            raise AIShellError('批量操作须由完整计划中的本地结果生成。')
        try:
            params = validate(obj['action'], obj['parameters'])
        except ValueError as exc:
            raise AIShellError(str(exc)) from None
        if obj['status'] == 'verify' and obj['action'] not in READ_ACTIONS:
            raise AIShellError('检查步骤只允许只读操作。')
    else:
        if obj['action'] is not None or obj['parameters'] != {}:
            raise AIShellError('非执行状态必须 action=null、parameters={}。')
        params = {}
    return Plan(obj['action'], tuple(sorted(params.items())), explanation,
                working_directory(cwd), obj['status'])


OPERATION_GUIDE = '你是自然语言到固定操作字典的解析器，只负责选择操作和提取参数，不编写 Shell。\n操作及参数示例如下（description 是说明，不是参数）：' + json.dumps(REGISTRY, ensure_ascii=False) + '\nLIST_FILES 不递归；FIND_FILES 递归按文件名通配符查找；COUNT_LINES 只统计一个文件的换行符数（与 wc -l 一致）。\nREAD_TEXT 仅 UTF-8 文本，lines为1到200，默认20；CREATE_DIRECTORY 只创建一级，父目录须存在。\nCREATE_FILE 仅创建空文件；COPY_FILE 的 destination 必须包含目标文件名，父目录须存在。\n创建和复制一律不覆盖已有目标；只支持不超过1MiB的普通文件。\n所有路径相对工作目录，不允许绝对路径、..、隐藏路径、符号链接、硬链接或本地密钥配置。\n不清楚就询问。删除、覆盖、改写已有文件、运行脚本、任意命令等不支持，必须 refused。\n不能增加操作、参数或用脚本绕过范围。\n不假定看过目录。说明使用中文。'

OPERATION_GUIDE += (
    '\nSEARCH_TEXT 区分大小写，按单行原样匹配关键词，不用正则。count 是匹配行总数，'
    'line_numbers 最多列出前 200 个匹配行号，每行只算一次。'
    '\nCREATE_TEXT 仅新建 UTF-8 的 .txt 或 .md 文件。text 是要保存的完整内容，最多 8 KiB，'
    '保留用户明确指定的内容和换行，不补写未要求的文字。目标已存在时不能使用该操作。'
)

OPERATION_PROMPT = OPERATION_GUIDE + (
    '\n只输出 JSON 对象，严格只有四个字段。例如：'
    '\n{"status":"ready","action":"CREATE_DIRECTORY","parameters":{"path":"results"},"explanation":"创建目录"}'
)

SYSTEM_PROMPT = OPERATION_PROMPT + (
    '\nstatus 仅允许 ready、needs_clarification、refused。后两者必须 action=null、parameters={}。'
    '\n本次是单次模式。多操作任务请先询问如何拆分，或建议使用会话模式。'
)


def _post_json(config, payload):
    if not config.api_key.strip():
        raise AIShellError('未配置 DeepSeek 密钥。请在本地配置 api_key 或 DEEPSEEK_API_KEY。')
    request = urllib.request.Request(
        config.base_url.rstrip('/') + '/chat/completions',
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + config.api_key},
        method='POST')
    # 禁止重定向，以免自定义端点将认证头转发至另一站点。
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=config.api_timeout) as response:
            raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise AIShellError('模型响应超过 1 MiB，已拒绝。')
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        hints = {401: '密钥无效', 402: '余额不足', 429: '请求限流', 400: '参数或模型不受支持'}
        # 不输出服务端正文或请求对象，避免回显认证信息或用户内容。
        error = RetryableModelError if exc.code == 429 or 500 <= exc.code < 600 else AIShellError
        raise error('DeepSeek HTTP %s：%s；本次未获得新方案。' %
                    (exc.code, hints.get(exc.code, '接口请求失败'))) from None
    except (urllib.error.URLError, IncompleteRead, TimeoutError, OSError):
        raise RetryableModelError('DeepSeek 连接中断或请求超时，本次未获得新方案。') from None
    except (ValueError, UnicodeError):
        raise AIShellError('DeepSeek 响应不是有效 JSON；未执行。') from None


def _response_content(response):
    try:
        choice = response['choices'][0]
        if choice['finish_reason'] != 'stop':
            raise AIShellError('模型响应未正常结束，本次未获得新方案。')
        return choice['message']['content']
    except (KeyError, IndexError, TypeError):
        raise AIShellError('模型返回结构不正确，本次未获得新方案。') from None


def _format_retry_payload(payload):
    system, *history = payload['messages']
    correction = '\n上次回复无法解析。请根据同一要求重新输出一个完整 JSON 对象，检查括号配对，不要附加说明或代码围栏。'
    return {**payload, 'messages': [{**system, 'content': system['content'] + correction}, *history]}


READ_ONLY_PROMPT = (
    '\n本次任务明确要求全程只读。只能提出只读查询，包括批量检索。'
    '如果用户同时要求保存、新建、复制、编辑或导出文件，说明冲突并请用户明确。'
)


def check_instruction_actions(read_only, actions):
    if read_only and any(action is not None and action not in READ_ACTIONS for action in actions):
        raise AIShellError('本次要求全程只读，方案含写入操作，已拦截。请确认只需要查看结果，还是允许写入。')


def generate_plan(requirement, cwd, config, *, on_format_retry=None):
    directory = working_directory(cwd)
    if not isinstance(requirement, str) or not requirement.strip() or len(requirement) > 12000:
        raise AIShellError('要求不能为空，且最多12000字符。')
    read_only = parse_instruction(requirement).read_only
    prompt = SYSTEM_PROMPT + (READ_ONLY_PROMPT if read_only else '')
    payload = {'model': config.model, 'stream': False, 'max_tokens': 4096,
               'thinking': {'type': 'disabled'}, 'response_format': {'type': 'json_object'},
               'messages': [{'role': 'system', 'content': prompt},
                            {'role': 'user', 'content': json.dumps({'requirement': requirement,
                                'os': platform.system(), 'cwd': directory}, ensure_ascii=False)}]}
    try:
        plan = parse_plan(_response_content(_post_json(config, payload)), directory)
    except MalformedPlanJSON:
        if on_format_retry is not None:
            on_format_retry()
        plan = parse_plan(_response_content(_post_json(config, _format_retry_payload(payload))), directory)
    check_instruction_actions(read_only, (plan.action,))
    return plan


def check_risks(plan):
    if plan.action is None:
        return ()
    try:
        params = validate(plan.action, plan.parameters)
        preflight(working_directory(plan.cwd), plan.action, params)
    except (ValueError, OSError) as exc:
        return (str(exc),)
    return ()


def clean_environment():
    # 不继承父进程中的 API key、云凭据、代理、BASH_ENV、PYTHONPATH 等。
    return {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin',
            'LANG': 'en_US.UTF-8', 'LC_CTYPE': 'UTF-8'}


def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def execute_plan(plan, *, confirmed=False, timeout=30, output_limit=65536, cancel_event=None):
    if confirmed is not True:
        raise AIShellError('未明确确认，拒绝执行。')
    if working_directory(plan.cwd) != plan.cwd:
        raise AIShellError('工作目录已改变或变成符号链接，请重新选择目录。')
    plan = parse_plan(json.dumps({'status': plan.status, 'action': plan.action,
                                 'parameters': plan.parameters, 'explanation': plan.explanation}), plan.cwd,
                      session=True, internal=True)
    if plan.status not in ('ready', 'verify'):
        raise AIShellError('方案未就绪。')
    reasons = check_risks(plan)
    if reasons:
        raise AIShellError('拒绝执行：' + '；'.join(reasons))
    Config(execution_timeout=timeout, output_limit=output_limit)
    if cancel_event is not None and cancel_event.is_set():
        return ExecutionResult('', '', None, 0.0, 'cancelled')
    argv = compile_plan(plan)
    started = time.monotonic()
    try:
        proc = subprocess.Popen(argv,
                                cwd=plan.cwd, env=clean_environment(), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except OSError:
        raise AIShellError('无法启动固定操作命令或访问工作目录。') from None
    chunks = {'stdout': bytearray(), 'stderr': bytearray()}
    total = 0
    status = 'completed'
    sel = selectors.DefaultSelector()
    for pipe, name in ((proc.stdout, 'stdout'), (proc.stderr, 'stderr')):
        os.set_blocking(pipe.fileno(), False)
        sel.register(pipe, selectors.EVENT_READ, name)
    try:
        while sel.get_map() or proc.poll() is None:
            if time.monotonic() - started >= timeout:
                status = 'timeout'
                break
            if cancel_event is not None and cancel_event.is_set():
                status = 'cancelled'
                break
            for key, _ in sel.select(timeout=0.05):
                data = os.read(key.fileobj.fileno(), 8192)
                if not data:
                    sel.unregister(key.fileobj)
                    continue
                remaining = output_limit - total
                chunks[key.data].extend(data[:remaining])
                total += min(remaining, len(data))
                if len(data) > remaining:
                    status = 'output_limit'
                    break
            if status != 'completed':
                break
    except KeyboardInterrupt:
        status = 'cancelled'
    finally:
        # 即便主 Shell 已退出，也清理同一进程组中的后台孩子。
        _kill_group(proc)
        proc.wait()
        sel.close()
        proc.stdout.close()
        proc.stderr.close()
    return ExecutionResult(chunks['stdout'].decode('utf-8', errors='replace'),
                           chunks['stderr'].decode('utf-8', errors='replace'), proc.returncode,
                           time.monotonic() - started, status, status == 'output_limit')
