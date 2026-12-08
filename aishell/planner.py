"""固定步骤计划的生成、校验和路径预检。"""
from dataclasses import dataclass
import json
import os
import operator
from pathlib import PurePosixPath
import platform
from typing import Union

from . import core
from .instructions import parse_instruction
from .core import AIShellError, Plan, parse_plan, working_directory
from .worker import MAX_BATCH_FILES, csv_path, inspect, validate, validate_keyword


MAX_PLAN_STEPS = 5
MAX_PLAN_NODES = 8
MAX_BRANCH_STEPS = 3
METRICS = {'COUNT_LINES': 'lines', 'SEARCH_TEXT': 'count', 'FIND_FILES': 'count', 'LIST_FILES': 'count'}
METRIC_LABELS = {'lines': '行数', 'count': '结果数'}
COMPARISONS = {'gt': ('>', operator.gt), 'gte': ('≥', operator.ge),
               'eq': ('=', operator.eq), 'ne': ('≠', operator.ne),
               'lt': ('<', operator.lt), 'lte': ('≤', operator.le)}
PLAN_PROMPT = core.OPERATION_GUIDE + (
    '\n当前是完整计划模式。输出一个 JSON 对象，严格只有 status、steps、explanation。'
    f'\nstatus=ready 时，steps 是 1 到 {MAX_PLAN_STEPS} 个主步骤。'
    '操作步骤严格只有 action、parameters、explanation。使用操作字典中的固定操作。'
    '\n例如：{"status":"ready","steps":[{"action":"LIST_FILES","parameters":{"path":"."},'
    '"explanation":"查看当前工作目录"}],"explanation":"列出文件"}。'
    '\n后续操作可以指向前面要创建的文件或目录。保持用户要求的顺序。'
    '\n可按运行结果选择分支。条件步骤示例：'
    '{"condition":{"left":{"step":1,"field":"lines"},"operator":"gt","right":3},'
    '"then":[{"action":"CREATE_FILE","parameters":{"path":"match.txt"},"explanation":"创建记录"}],'
    '"else":[],"explanation":"行数大于 3 时创建记录"}。'
    '\nstep 从 1 开始，只能引用较早、位于主步骤中的查询。'
    'COUNT_LINES 对应 lines，SEARCH_TEXT、FIND_FILES 和 LIST_FILES 对应 count。'
    'left 须为查询引用，right 为非负整数或同类型的查询引用。'
    '允许 gt、gte、eq、ne、lt、lte。then 和 else 是固定操作列表，分别对应条件成立和不成立。'
    f'每边最多 {MAX_BRANCH_STEPS} 步，可为空。分支内不能嵌套条件，主步骤与两边的操作合计最多 {MAX_PLAN_NODES}。'
    '遇到用户明确给出的数量条件，应该用条件步骤，不能假定查询结果或只提供一条路线。'
    '\n需要按关键词逐个统计一批未知文件并生成 CSV 时，用三个主步骤：'
    'FIND_FILES 按目录和通配符查找文件，BATCH_SEARCH 批量统计，EXPORT_CSV 写入表格。'
    '\n批量统计步骤：{"action":"BATCH_SEARCH","parameters":{"from_step":1,"keyword":"[ERROR]"},"explanation":"逐个统计匹配行数"}。'
    '\n输出步骤：{"action":"EXPORT_CSV","parameters":{"from_step":2,"path":"summary.csv"},"explanation":"保存每文件匹配行数"}。'
    'from_step 必须指向较早的主步骤，BATCH_SEARCH 引用 FIND_FILES，EXPORT_CSV 引用 BATCH_SEARCH。'
    f'批量统计最多处理 {MAX_BATCH_FILES} 个文件，按字面匹配，每行只算一次。'
    '汇总表固定为 path,match_count 两列，并保留零匹配的文件。不要枚举猜测的文件名。'
    '如果仍需要解读正文、从结果中选出未指定路径或处理其他运行时决策，使用 status=needs_feedback。'
    '如果缺少文件、目录或内容等关键信息，使用 status=needs_clarification。'
    '如果操作超出字典支持范围，使用 status=refused。'
    '以上三种非执行状态的 steps 必须为空列表，并在 explanation 说明原因。'
    '操作结果会直接显示给用户，无需额外总结步骤。不添加用户没有要求的操作。'
)


@dataclass(frozen=True)
class ResultRef:
    step: int
    field: str

    def label(self):
        return f'第 {self.step} 步的{METRIC_LABELS[self.field]}'

    def read(self, observations):
        value = observations.get(self.step, {}).get(self.field)
        if type(value) is not int or value < 0:
            raise AIShellError(f'{self.label()}没有可用于判断的有效本地结果。')
        return value


@dataclass(frozen=True)
class Branch:
    left: ResultRef
    comparison: str
    right: Union[ResultRef, int]
    then: tuple[Plan, ...]
    otherwise: tuple[Plan, ...]
    explanation: str

    def condition_label(self):
        right = self.right.label() if isinstance(self.right, ResultRef) else str(self.right)
        return f'{self.left.label()} {COMPARISONS[self.comparison][0]} {right}'

    def evaluate(self, observations):
        left = self.left.read(observations)
        right = self.right.read(observations) if isinstance(self.right, ResultRef) else self.right
        symbol, compare = COMPARISONS[self.comparison]
        return compare(left, right), f'{left} {symbol} {right}'


@dataclass(frozen=True)
class DataStep:
    action: str
    from_step: int
    argument: str
    explanation: str

    def materialize(self, observations, cwd):
        source = observations.get(self.from_step, {})
        is_search = self.action == 'SEARCH_FILES'
        values = source.get('entries' if is_search else 'rows')
        if not isinstance(values, list) or source.get('count') != len(values):
            raise AIShellError(f'第 {self.from_step} 步没有完整的本地结果。')
        if is_search:
            parameters = {'paths': values, 'keyword': self.argument}
        else:
            parameters = {'path': self.argument, 'rows': values}
        try:
            checked = validate(self.action, parameters)
        except ValueError as exc:
            raise AIShellError(str(exc)) from None
        return Plan(self.action, tuple(sorted(checked.items())), self.explanation, cwd)


@dataclass(frozen=True)
class TaskPlan:
    status: str
    steps: tuple[Union[Plan, Branch, DataStep], ...]
    explanation: str
    cwd: str


def _parse_operation(step, directory):
    if not isinstance(step, dict) or set(step) != {'action', 'parameters', 'explanation'}:
        raise AIShellError('操作须包含 action、parameters、explanation，分支内仅允许固定操作。')
    return parse_plan(json.dumps({'status': 'ready', **step}, ensure_ascii=False), directory)


def _parse_reference(value, earlier):
    if not isinstance(value, dict) or set(value) != {'step', 'field'}:
        raise AIShellError('条件须引用较早的主步骤查询结果。')
    index, field = value['step'], value['field']
    if type(index) is not int or not 1 <= index <= len(earlier):
        raise AIShellError('条件引用必须指向较早的主步骤。')
    source = earlier[index - 1]
    if not isinstance(source, Plan) or METRICS.get(source.action) != field or field is None:
        raise AIShellError('条件引用的字段与查询结果不匹配。')
    return ResultRef(index, field)


def _parse_branch(data, directory, earlier):
    if set(data) != {'condition', 'then', 'else', 'explanation'}:
        raise AIShellError('条件步骤须包含 condition、then、else、explanation。')
    condition, then, otherwise, explanation = (data[key] for key in ('condition', 'then', 'else', 'explanation'))
    if not isinstance(explanation, str) or not explanation.strip() or len(explanation) > 4000:
        raise AIShellError('条件步骤说明为空或格式不正确。')
    if not isinstance(condition, dict) or set(condition) != {'left', 'operator', 'right'}:
        raise AIShellError('判断条件须包含 left、operator、right。')
    comparison = condition['operator']
    if not isinstance(comparison, str) or comparison not in COMPARISONS:
        raise AIShellError('条件的比较方式不受支持。')
    left = _parse_reference(condition['left'], earlier)
    right = condition['right']
    if isinstance(right, dict):
        right = _parse_reference(right, earlier)
        if right.field != left.field:
            raise AIShellError('条件两侧须比较同一类查询结果。')
    elif type(right) is not int or not 0 <= right <= 1_048_576:
        raise AIShellError('条件右侧须为查询引用或 0 到 1048576 的整数。')
    for commands in (then, otherwise):
        if not isinstance(commands, list) or len(commands) > MAX_BRANCH_STEPS:
            raise AIShellError(f'每个分支须是最多 {MAX_BRANCH_STEPS} 步的操作列表。')
    if not then and not otherwise:
        raise AIShellError('条件至少须有一个可执行分支。')
    return Branch(left, comparison, right, tuple(_parse_operation(step, directory) for step in then),
                  tuple(_parse_operation(step, directory) for step in otherwise), explanation)


def _parse_data_step(step, earlier):
    name = step['action']
    is_search = name == 'BATCH_SEARCH'
    field = 'keyword' if is_search else 'path'
    options = step.get('parameters')
    if set(step) != {'action', 'parameters', 'explanation'} or not isinstance(options, dict) or set(options) != {'from_step', field}:
        raise AIShellError(f'{name} 须明确指定来源步骤和 {field}。')
    explanation = step['explanation']
    if not isinstance(explanation, str) or not explanation.strip() or len(explanation) > 4000:
        raise AIShellError('批量步骤的说明无效。')
    index = options['from_step']
    if type(index) is not int or not 1 <= index <= len(earlier):
        raise AIShellError('批量操作必须引用较早的主步骤。')
    source = earlier[index - 1]
    try:
        if is_search and isinstance(source, Plan) and source.action == 'FIND_FILES':
            return DataStep('SEARCH_FILES', index, validate_keyword(options[field]), explanation)
        if not is_search and isinstance(source, DataStep) and source.action == 'SEARCH_FILES':
            return DataStep('CREATE_CSV', index, csv_path(options[field]), explanation)
    except ValueError as exc:
        raise AIShellError(str(exc)) from None
    raise AIShellError('来源步骤须提供所需的查找结果或批量统计结果。')


def parse_task_plan(content, cwd):
    try:
        obj = json.loads(content)
    except (ValueError, TypeError):
        raise core.MalformedPlanJSON('模型未返回有效 JSON，计划未执行。') from None
    if not isinstance(obj, dict) or set(obj) != {'status', 'steps', 'explanation'}:
        raise AIShellError('完整计划只接受 status、steps 和 explanation。')
    status, steps, explanation = obj['status'], obj['steps'], obj['explanation']
    if status not in ('ready', 'needs_feedback', 'needs_clarification', 'refused'):
        raise AIShellError('完整计划的状态无效。')
    if not isinstance(explanation, str) or not explanation.strip() or len(explanation) > 4000:
        raise AIShellError('计划说明为空或格式不正确。')
    if not isinstance(steps, list) or (status != 'ready' and steps):
        raise AIShellError('完整计划的步骤须为列表，非执行状态的列表须为空。')
    if status == 'ready' and not 1 <= len(steps) <= MAX_PLAN_STEPS:
        raise AIShellError(f'完整计划须包含 1 到 {MAX_PLAN_STEPS} 步。')
    directory = working_directory(cwd)
    checked = []
    for number, step in enumerate(steps, start=1):
        try:
            if isinstance(step, dict) and 'condition' in step:
                checked.append(_parse_branch(step, directory, checked))
            elif isinstance(step, dict) and step.get('action') in ('BATCH_SEARCH', 'EXPORT_CSV'):
                checked.append(_parse_data_step(step, checked))
            else:
                checked.append(_parse_operation(step, directory))
        except AIShellError as exc:
            raise AIShellError(f'第 {number} 步：{exc}') from None
    total = len(checked) + sum(len(step.then) + len(step.otherwise) for step in checked if isinstance(step, Branch))
    if total > MAX_PLAN_NODES:
        raise AIShellError(f'主步骤和分支操作合计须在 {MAX_PLAN_NODES} 个以内。')
    return TaskPlan(status, tuple(checked), explanation, directory)


def generate_task_plan(requirement, cwd, config, *, max_requests=2, on_format_retry=None):
    if not isinstance(requirement, str) or not requirement.strip() or len(requirement) > 12000:
        raise AIShellError('要求不能为空，且最多 12000 字符。')
    directory = working_directory(cwd)
    metadata = {'requirement': requirement, 'os': platform.system(), 'cwd': directory}
    if config.api_key:
        metadata = {key: value.replace(config.api_key, '[已隐藏配置密钥]') for key, value in metadata.items()}
    read_only = parse_instruction(requirement).read_only
    prompt = PLAN_PROMPT + (core.READ_ONLY_PROMPT if read_only else '')
    payload = {'model': config.model, 'stream': False, 'max_tokens': 4096,
               'thinking': {'type': 'disabled'}, 'response_format': {'type': 'json_object'},
               'messages': [{'role': 'system', 'content': prompt},
                            {'role': 'user', 'content': json.dumps(metadata, ensure_ascii=False)}]}
    try:
        task = parse_task_plan(core._response_content(core._post_json(config, payload)), directory)
    except core.MalformedPlanJSON:
        if max_requests < 2:
            raise
        if on_format_retry is not None:
            on_format_retry()
        retry = core._format_retry_payload(payload)
        task = parse_task_plan(core._response_content(core._post_json(config, retry)), directory)
    actions = (operation.action for step in task.steps
               for operation in (step.then + step.otherwise if isinstance(step, Branch) else (step,)))
    core.check_instruction_actions(read_only, actions)
    return task


def _paths_for_step(step):
    if isinstance(step, DataStep):
        return ((step.argument, 'file', True),) if step.action == 'CREATE_CSV' else ()
    params = step.parameters
    if step.action == 'COPY_FILE':
        return ((params['source'], 'file', False), (params['destination'], 'file', True))
    kind = 'directory' if step.action in ('CREATE_DIRECTORY', 'LIST_FILES', 'FIND_FILES') else 'file'
    return ((params['path'], kind, step.action.startswith('CREATE_')),)


def _check_projected_path(root, projected, path, kind, create):
    if path in projected:
        if create:
            raise FileExistsError('前面的步骤已经新建了这个目标。')
        if projected[path] != kind:
            raise ValueError('前面步骤创建的目标类型与本步要求不同。')
    elif any(str(parent) in projected for parent in PurePosixPath(path).parents):
        parent = str(PurePosixPath(path).parent)
        if not create or projected.get(parent) != 'directory':
            raise FileNotFoundError('该路径在开始时不存在，也没有由前面的步骤准备好。')
    else:
        inspect(root, path, target=create, kind=kind)
    if create:
        projected[path] = kind


def _preflight_operation(root, projected, step, label):
    for path, kind, create in _paths_for_step(step):
        try:
            _check_projected_path(root, projected, path, kind, create)
        except (ValueError, OSError) as exc:
            raise AIShellError(f'{label}路径 {path} 无法使用。{exc}') from None


def preflight_task_plan(task):
    """逐条验证可能执行的路线及其前序产物。"""
    routes = [{}]
    try:
        root = os.open(task.cwd, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise AIShellError('无法打开计划的工作目录，计划未执行。') from None
    try:
        for number, step in enumerate(task.steps, start=1):
            label = f'第 {number} 步'
            if not isinstance(step, Branch):
                for route in routes:
                    _preflight_operation(root, route, step, label)
                continue
            split_routes = []
            for route in routes:
                for name, operations in (('成立', step.then), ('不成立', step.otherwise)):
                    branch_route = dict(route)
                    for subindex, operation in enumerate(operations, start=1):
                        _preflight_operation(root, branch_route, operation, f'{label}「{name}」分支第 {subindex} 项')
                    split_routes.append(branch_route)
            routes = split_routes
    finally:
        os.close(root)
