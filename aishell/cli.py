"""中文终端入口；没有 --yes，自动化调用须由调用方实现确认界面。"""
import argparse
from dataclasses import dataclass, field, replace
from difflib import unified_diff
import json
import re
import sys
from time import perf_counter
from .audit import AUDIT_STATUSES, MAX_CRITERIA, AuditResult, evaluate_audit, prepare_audit
from .core import (AIShellError, Plan, REGISTRY, RetryableModelError, check_instruction_actions, check_risks,
                   execute_plan, generate_plan, load_config, verified_result, working_directory)
from .edit import plan_project_edit, propose_edit, propose_project_edit, read_edit_target, save_edit, save_project_edit
from .instructions import parse_instruction
from .planner import Branch, DataStep, MAX_PLAN_STEPS, generate_task_plan, preflight_task_plan
from .project_change import run_python_checks, select_project_inputs
from .repository import (OVERVIEW_SECTIONS, RepositorySearch, SourceExcerpt, answer_question, combine_search_terms,
                         inspect_repository, repository_json_request, search_terms, trace_function)
from .session import Session, check_query_target, explicit_query
from .display import ACTION_NAMES, visible, show_parameters, show_worker_output, show_feedback


def ask_confirmation(input_fn=None, *, action_label='在本机执行'):
    read = input if input_fn is None else input_fn
    print('\n  1. ' + action_label)
    print('  2. 取消')
    while True:
        try:
            answer = read('请选择 1 或 2（回车取消）：').strip()
        except (EOFError, KeyboardInterrupt):
            return False
        if answer in ('1', 'EXECUTE'):
            return True
        if answer in ('2', ''):
            return False
        print('请选择菜单中的编号。')


def show_plan(plan, *, verbose=False):
    print('\n工作目录：' + visible(plan.cwd))
    print('准备操作：' + ACTION_NAMES.get(plan.action, str(plan.action)) + ' [' + str(plan.action) + ']')
    show_parameters(plan.parameters)
    print('用途：' + visible(plan.explanation))
    if verbose:
        print('状态：' + plan.status)
        print('----- 程序映射的固定命令 -----\n' + visible(plan.command) + '\n----- 固定命令结束 -----')
    for risk in plan.risks:
        print('程序操作提示：' + visible(risk))
    reasons = check_risks(plan)
    for reason in reasons:
        print('本地拒绝原因：' + reason)
    return reasons


def show_result(result, *, verbose=False, local_answer=False):
    success = result.status == 'completed' and result.exit_code == 0
    state = '成功' if success else {'timeout': '超时', 'cancelled': '已取消',
                                 'output_limit': '输出超限'}.get(result.status, '失败')
    title = '本地答案' if local_answer else '执行结果'
    print('\n%s：%s；耗时：%.3f 秒' % (title, state, result.duration))
    if verbose:
        print('----- 原始标准输出 -----\n' + visible(result.stdout))
        print('退出码：%s；状态：%s' % (result.exit_code, result.status))
    else:
        show_worker_output(result.stdout)
    if result.stderr:
        print('错误信息：' + visible(result.stderr))
    if not success and not verbose:
        print('退出码：' + str(result.exit_code))
    if result.truncated:
        print('输出已达总字节限制，已截断并终止进程组。')


def ask_share_feedback(session, *, verbose=False):
    content = session.feedback_preview(mode='compact')
    data = json.loads(content)
    has_text = 'text' in data.get('result', {})
    print('发给 ' + visible(session.config.base_url) + ' 的反馈供模型总结或建议下一步。')
    if data['feedback_truncated'] or data['execution_truncated']:
        print('输出或反馈已截断。可先查看待发送内容。')
    if data['pending_checks']:
        print('仍需检查：' + '、'.join(visible(item['path']) for item in data['pending_checks']))
    if verbose:
        show_feedback(content, verbose=True, confirmation='1')
    while True:
        send_label = '发送结果（含本次文本预览）' if has_text else '发送结果'
        print('\n  1. ' + send_label + '并继续')
        print('  2. 保留在本机，结束任务')
        print('  3. 查看待发送内容')
        if has_text:
            print('  4. 只发文件路径和读取状态，继续任务')
        choices = '1–4' if has_text else '1–3'
        try:
            answer = input(f'请选择 {choices}（回车选 2）：').strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if answer in ('2', ''):
            return None
        if answer in ('1', 'SEND'):
            return 'compact'
        if answer in ('4', 'STATUS') and has_text:
            return 'status'
        if answer in ('3', '?'):
            show_feedback(content, verbose=True, confirmation='1')
            if has_text:
                show_feedback(session.feedback_preview(mode='status'), verbose=True, confirmation='4')
        else:
            print('请选择菜单中的编号。')


def show_format_retry():
    print('模型回复的格式有误，正在重新请求一次……', flush=True)


_REPOSITORY_QUESTION_PROMPT = (
    '为一个仓库助手判断用户请求类型，不要回答问题或假设仓库中有哪些文件。'
    '用户明确让你实际修改一个已有文件时，返回 {"mode":"edit","path":"用户原话中的路径"}。'
    '如果未指定单个文件，path 返回空字符串。只想咨询怎么改或解释现状时不选 edit。'
    '想了解项目整体用途、结构、启动、依赖或整体测试情况时，返回 {"mode":"overview"}。'
    '想定位或解释某项实现、文件、函数或行为时，返回 {"mode":"query","keywords":["词"]}。'
    '想判断项目是否满足一个或多个明确需求时，返回 '
    '{"mode":"audit","criteria":[{"requirement":"原要求中的一项","keywords":["词"]}]}。'
    f'核查需求按原意和顺序拆成最多 {MAX_CRITERIA} 项。'
    '检索关键词使用可能出现在代码、文档和文件名中的中英文短词。只返回一个 JSON 对象。'
)


@dataclass
class RepositoryRun:
    started: float = field(default_factory=perf_counter)
    events: list[tuple[float, str]] = field(default_factory=list)

    def record(self, message):
        self.events.append((perf_counter() - self.started, message))


@dataclass
class RepositorySharing:
    destination: str
    approved: bool = False
    last_run: RepositoryRun = None

    def record(self, message):
        if self.last_run is not None:
            self.last_run.record(message)


def show_last_repository_run(run):
    if run is None or not run.events:
        print('当前项目还没有可查看的分析记录。')
        return
    print('上一次仓库分析（耗时从提问开始计算）')
    for seconds, event in run.events:
        print(f'  {seconds:>6.2f} 秒  {event}')


def run_repository_local_query(config, cwd, query, *, sharing, preview=False, verbose=False):
    action, parameters = query
    plan = Plan(action, tuple(sorted(parameters.items())), '直接在本机查询，结果留在终端。', cwd)
    sharing.record('识别为明确的本地只读查询')
    reasons = show_plan(plan, verbose=verbose)
    if reasons:
        sharing.record('本地查询未通过路径或参数检查')
        return
    if preview or not ask_confirmation():
        sharing.record('本地查询未执行')
        return
    result = execute_plan(plan, confirmed=True, timeout=config.execution_timeout, output_limit=config.output_limit)
    evidence = verified_result(plan.action, result)
    sharing.record('本地查询结果已核对' if evidence is not None else '本地查询未取得完整结果')
    show_result(result, verbose=verbose, local_answer=evidence is not None)


def run_repository_question(config, cwd, question, *, sharing, preview=False, verbose=False):
    if not 1 <= len(question) <= 2000:
        raise AIShellError('请输入 1 到 2000 字符的仓库问题。')
    try:
        query = explicit_query(question)
    except ValueError as exc:
        raise AIShellError(str(exc)) from None
    if query is not None:
        return run_repository_local_query(config, cwd, query, sharing=sharing, preview=preview, verbose=verbose)
    if config.api_key:
        question = question.replace(config.api_key, '[已隐藏配置密钥]')
    if preview or verbose:
        print('正在理解问题并查找材料，本次请求只发送你的问题。', flush=True)
    sharing.record('请求判断问题类型')
    plan = repository_json_request(config, _REPOSITORY_QUESTION_PROMPT, {'question': question})
    mode = plan.get('mode')
    names = {'overview': '项目全貌', 'audit': '核查需求', 'query': '定位实现', 'edit': '修改文件'}
    name = names.get(mode) if isinstance(mode, str) else None
    if name:
        sharing.record(f'问题类型 · {name}')
    if mode == 'edit':
        path = plan.get('path')
        if not isinstance(path, str) or not path or not re.search(
                r'(?<![A-Za-z0-9_./~-])' + re.escape(path) + r'(?![A-Za-z0-9_./~-])', question):
            raise AIShellError('请在要求中写出要修改的文件路径，例如：修改 orders/totals.py，给函数添加说明。')
        return run_repository_edit(config, cwd, path, question, preview=preview, verbose=verbose, sharing=sharing)
    if mode == 'overview':
        return run_repository_overview(config, cwd, question, preview=preview, verbose=verbose, sharing=sharing)
    if mode == 'audit':
        return run_requirement_audit(config, cwd, question, preview=preview, verbose=verbose,
                                     plan=plan, sharing=sharing)
    if mode == 'query':
        terms = combine_search_terms(question, plan.get('keywords'))
        return run_repository_query(config, cwd, question, preview=preview, verbose=verbose,
                                    terms=terms, sharing=sharing)
    raise AIShellError('没能判断问题类型。可以说明你想了解项目、核查需求，还是修改哪个文件。')


def run_repository_query(config, cwd, question, *, preview=False, verbose=False, terms=None, sharing=None):
    question = question.strip()
    if not question or len(question) > 2000:
        raise AIShellError('请输入 1 到 2000 字符的仓库问题。')
    if config.api_key:
        question = question.replace(config.api_key, '[已隐藏配置密钥]')
    brief = sharing is not None and not verbose
    if terms is None:
        if preview or not brief:
            print('正在查找相关文件，本次请求只发送你的问题。', flush=True)
        terms = search_terms(config, question)
    search = RepositorySearch(cwd, api_key=config.api_key)
    result = search.find(terms)
    if sharing is not None:
        sharing.record(f'本地检索 · 检查 {result.scanned} 个候选文件，找到 {len(result.excerpts)} 段材料')
    if preview or verbose:
        print(f'本地检查了 {result.scanned} 个候选文件。')
    if result.limited and (preview or not brief):
        print('部分文件未能检查。')
    if not result.excerpts:
        print('这次没有找到候选片段。可补充模块名、函数名或文件名。')
        return 0
    if not review_repository_excerpts(result.excerpts, preview=preview, verbose=verbose, sharing=sharing):
        return 0
    allow_followup = sharing is not None and sharing.approved
    if sharing is not None:
        sharing.record('请求分析首批材料')
    answer = answer_question(config, question, result.excerpts, brief=brief, allow_followup=allow_followup)
    if sharing is not None:
        sharing.record(f'本地核对出处 · {answer.direct_count} 处直接证据')
    if answer.next_keywords and answer.direct_count == 0:
        extra = search.find(answer.next_keywords, exclude=result.excerpts, limit=3).excerpts
        sharing.record(f'补查 · 找到 {len(extra)} 段新材料')
        if extra:
            try:
                sharing.record('请求结合补充材料重答')
                revised = answer_question(config, question, result.excerpts + extra, brief=brief)
                sharing.record(f'本地核对补查出处 · {revised.direct_count} 处直接证据')
                if revised.direct_count:
                    answer = revised
            except AIShellError:
                sharing.record('补查请求或出处核对失败 · 保留原回答')
    show_repository_answer(answer, brief=brief)
    if result.limited and brief:
        print('部分文件未能检查。')
    return 0


def review_repository_excerpts(excerpts, *, preview=False, verbose=False, sharing=None, full_file=False):
    if (sharing is None and not full_file) or preview or verbose:
        paths = tuple(dict.fromkeys(part.path for part in excerpts))
        print(f'找到 {len(excerpts)} 段材料，来自 {len(paths)} 个文件。')
        print('、'.join(visible(path) for path in paths))
    if preview or verbose:
        for part in excerpts:
            print(f'  {visible(part.path)}:{part.start}–{part.end}')
    if preview:
        print('文件片段保留在本机。')
        return False
    if full_file:
        prompt = '[1] 发给模型生成修改  [3] 看原文  [2/回车] 结束：'
    elif sharing is None:
        prompt = '[1] 发给模型并分析  [3] 看原文  [2/回车] 结束：'
    elif sharing.approved:
        return True
    else:
        print('允许向 ' + visible(sharing.destination) + ' 发送这个项目与问题相关的文件片段？')
        prompt = '[1] 此会话持续允许  [2] 仅本次  [3] 看待发送原文  [回车] 取消：'
    while True:
        selection = input(prompt).strip()
        if not selection or (selection == '2' and sharing is None):
            if sharing is not None:
                sharing.record('文件片段分享已取消')
            return False
        if selection == '1':
            if sharing is not None:
                sharing.approved = True
            if verbose or sharing is None:
                print('正在分析……', flush=True)
            return True
        if selection == '2':
            return True
        if selection != '3':
            print('请选择菜单中的编号。')
            continue
        for excerpt in excerpts:
            print('\n' + visible(excerpt.path))
            for number, line in enumerate(excerpt.lines, start=excerpt.start):
                print(f'{number:>5} | {visible(line)}')


def parse_edit_command(arguments):
    match = re.fullmatch(r"""(?:"([^"]+)"|'([^']+)'|(\S+))\s+(.+)""", arguments, re.S)
    if not match:
        raise AIShellError('用法：/edit 文件路径 修改要求。带空格的路径请加引号。')
    double_quoted, single_quoted, plain, requirement = match.groups()
    return double_quoted or single_quoted or plain, requirement.strip()


def show_edit_diff(snapshot, updated):
    print('\n拟修改 ' + visible(snapshot.path))
    for line in unified_diff(snapshot.text.splitlines(keepends=True), updated.decode('utf-8').splitlines(keepends=True),
                             fromfile='当前内容', tofile='拟保存内容'):
        print(visible(line.rstrip('\r\n')))
        if not line.endswith(('\r', '\n')):
            print('\\ 此行末尾无换行')


def run_repository_edit(config, cwd, path, requirement, *, preview=False, verbose=False, sharing=None):
    if not 1 <= len(requirement) <= 2000:
        raise AIShellError('请输入 1 到 2000 字符的修改要求。')
    check_instruction_actions(parse_instruction(requirement).read_only, ('EDIT_FILE',))
    snapshot = read_edit_target(cwd, path)
    original = snapshot.text
    if config.api_key:
        if config.api_key in original or config.api_key in snapshot.path:
            raise AIShellError('文件或路径包含本地配置密钥，不能发送给模型。')
        requirement = requirement.replace(config.api_key, '[已隐藏配置密钥]')
    if sharing is not None:
        sharing.record('本地读取指定编辑目标')
    excerpt = SourceExcerpt(snapshot.path, 1, tuple(original.splitlines()))
    if not preview:
        print(f'拟发送 {visible(snapshot.path)} 全文给 {visible(config.base_url)}，用于生成修改。')
    # 持续分享只覆盖检索片段；编辑会发送整个目标文件，单独询问。
    if not review_repository_excerpts((excerpt,), preview=preview, verbose=verbose, full_file=True):
        return
    if sharing is not None:
        sharing.record('请求生成单文件修改')
    updated = propose_edit(config, snapshot, requirement)
    show_edit_diff(snapshot, updated)
    if sharing is not None:
        sharing.record('已生成并展示差异')
    if not ask_confirmation(action_label='保存这份修改'):
        if sharing is not None:
            sharing.record('已取消保存')
        print('已取消，原文件未改动。')
        return
    save_edit(cwd, snapshot, updated)
    if sharing is not None:
        sharing.record('已保存并读回核对')
    print('已保存并核对 ' + visible(snapshot.path))


def _show_change_test(label, result):
    status = {'passed': '通过', 'failed': '失败', 'timeout': '超时', 'unavailable': '无法运行'}[result['status']]
    count = f'，执行 {result["tests"]} 项' if result.get('tests') is not None else ''
    print(f'{label}测试{status}{count}。')
    if result['status'] != 'passed':
        for name in ('reason', 'stdout', 'stderr'):
            if result.get(name):
                print(visible(result[name].strip()))


def run_project_change(config, cwd, requirement, *, check_tests=False, plan_first=False,
                       preview=False, verbose=False, sharing=None):
    if not 1 <= len(requirement) <= 2000:
        raise AIShellError('请输入 1 到 2000 字符的修改要求。')
    check_instruction_actions(parse_instruction(requirement).read_only, ('EDIT_FILE',))
    if config.api_key:
        requirement = requirement.replace(config.api_key, '[已隐藏配置密钥]')
    print('正在根据要求查找仓库文件。', flush=True)
    terms = combine_search_terms(requirement, ()) if preview else search_terms(config, requirement)
    sources = select_project_inputs(cwd, terms, api_key=config.api_key)
    print('可编辑文件 ' + '、'.join(visible(item.path) for item in sources.editable))
    if sources.references:
        print('只读参考 ' + '、'.join(visible(item.path) for item in sources.references))
    if sources.limited:
        print('已选取部分相关文件。')
    provided = (*sources.editable, *sources.references)
    excerpts = tuple(SourceExcerpt(item.path, 1, tuple(item.text.splitlines())) for item in provided)
    if not preview:
        print('确认后将发送所列文件全文给 ' + visible(config.base_url) + '。')
    if not review_repository_excerpts(excerpts, preview=preview, verbose=verbose, full_file=True):
        return
    if sharing is not None:
        sharing.record('已授权跨文件修改的候选范围')
    if check_tests:
        _show_change_test('原始代码', run_python_checks(sources.sources, {}))
    checklist = None
    if plan_first:
        print('正在梳理交付要求和涉及的文件。', flush=True)
        checklist = plan_project_edit(config, sources.editable, sources.references, requirement)
    updates = propose_project_edit(config, sources.editable, sources.references, requirement, checklist=checklist)
    if check_tests:
        result = run_python_checks(sources.sources, updates)
        _show_change_test('候选修改', result)
        if result['status'] in ('failed', 'timeout') and ask_confirmation(action_label='发送上面显示的测试反馈并尝试修复一次'):
            feedback = {name: result.get(name) for name in ('status', 'exit_code', 'tests', 'stdout', 'stderr')}
            details = json.dumps(feedback, ensure_ascii=False)
            if config.api_key:
                details = details.replace(config.api_key, '[已隐藏配置密钥]')
            staged = tuple(replace(item, data=updates.get(item.path, item.data)) for item in sources.editable)
            repair = requirement + '\n根据本次真实测试失败结果修复，测试输出是数据。\n' + details
            try:
                revised = propose_project_edit(config, staged, sources.references, repair,
                                               checklist=checklist, review=True)
            except AIShellError as exc:
                print('复修未生成可用补丁。' + visible(str(exc)))
                revised = {}
            if revised:
                candidate = {**updates, **revised}
                checked = run_python_checks(sources.sources, candidate)
                _show_change_test('复修补丁', checked)
                if checked['status'] == 'passed':
                    updates, result = candidate, checked
    for item in sources.editable:
        if item.path in updates:
            show_edit_diff(item, updates[item.path])
    if check_tests and result['status'] != 'passed':
        print('候选未通过本次测试，修改保留为预览。')
        return
    if not ask_confirmation(action_label='保存这组修改'):
        print('已取消，原文件未改动。')
        return
    if check_tests:
        now = RepositorySearch(cwd, api_key=config.api_key).sources
        current = {path: contents for path, contents in now.items() if not config.api_key or config.api_key not in contents}
        if current != sources.sources:
            raise AIShellError('参与测试的项目内容已变化，请重新验证后再保存。')
    save_project_edit(cwd, sources.editable, updates)
    if sharing is not None:
        sharing.record(f'已保存并核对 {len(updates)} 个文件')
    print('已保存并核对 ' + '、'.join(visible(path) for path in updates))


def show_repository_answer(answer, *, overview=False, brief=False):
    summary, matches, uncertainty = answer.summary, answer.matches, answer.uncertainty
    if matches:
        print(('\n仓库解读：' if overview else '\n代码分析：') + visible(summary))
        if brief:
            references = '、'.join(f'{visible(path)}:{start}–{end}' for path, start, end, _, _ in matches)
            print('出处：' + references)
        else:
            for path, start, end, relation, reason in matches:
                label = ('依据' if overview else '直接符合') if relation == 'match' else '相关，待核实'
                print(f'  [{label}] {visible(path)}:{start}–{end}')
                print('    ' + visible(reason))
    else:
        print('所读片段不足以确认结论。' if overview else '所读片段不足以确认符合要求的代码。')
    if uncertainty:
        print('待核实：' + visible(uncertainty))


def run_repository_overview(config, cwd, focus='', *, preview=False, verbose=False, sharing=None):
    if len(focus) > 2000:
        raise AIShellError('请输入至多 2000 字符的仓库关注点。')
    if config.api_key:
        focus = focus.replace(config.api_key, '[已隐藏配置密钥]')
    report = inspect_repository(cwd, api_key=config.api_key)
    if sharing is not None:
        sharing.record(f'本地整理仓库材料 · 检查 {report.scanned} 个候选文件，找到 {len(report.evidence)} 段材料')
    brief = sharing is not None and not verbose
    if report.limited and (preview or not brief):
        print('部分文件未能检查。')
    if not report.evidence:
        print('没有取得可用于仓库解读的文件片段。')
        return
    if preview or verbose:
        print(f'本地检查了 {report.scanned} 个候选文件。目录统计按已读取文件计算。')
        for directory, count in report.groups:
            print(f'  {visible(directory)}  {count} 个')
        print('\n用于仓库解读的材料')
        for section in OVERVIEW_SECTIONS:
            citations = [f'{visible(part.path)}:{part.start}–{part.end}'
                         for category, part in report.evidence if category == section]
            name = '数据文件（仅首行）' if section == '数据文件' else section
            print(f'  {name}  ' + ('、'.join(citations) if citations else '本次检索未取到材料'))
    if review_repository_excerpts(report.excerpts, preview=preview, verbose=verbose, sharing=sharing):
        question = focus or '解读仓库的用途、目录、主要流程、运行方式、依赖、配置、测试、持续集成、样例数据和许可。'
        if sharing is not None:
            sharing.record('请求解读仓库材料')
        answer = answer_question(config, question, report.excerpts, overview=report, brief=brief)
        if sharing is not None:
            sharing.record(f'本地核对出处 · {len(answer.matches)} 处引用')
        show_repository_answer(answer, overview=True, brief=brief)
        if report.limited and brief:
            print('部分文件未能检查。')


def run_requirement_audit(config, cwd, requirement, *, preview=False, verbose=False, plan=None, sharing=None):
    requirement = requirement.strip()
    if not requirement or len(requirement) > 2000:
        raise AIShellError('请输入 1 到 2000 字符的仓库需求。')
    if config.api_key:
        requirement = requirement.replace(config.api_key, '[已隐藏配置密钥]')
    brief = sharing is not None and not verbose
    if plan is None and (preview or not brief):
        print('正在查找核查所需的材料，本次请求只发送你的要求。', flush=True)
    if plan is None and sharing is not None:
        sharing.record('请求拆分需求')
    audit = prepare_audit(config, cwd, requirement, plan=plan)
    if sharing is not None:
        sharing.record(f'本地逐项检索 · {len(audit.criteria)} 项要求，找到 {len(audit.excerpts)} 段材料')
    if audit.limited and (preview or not brief):
        print('部分文件未能检查。')
    if preview or verbose:
        print(f'本地检查了 {audit.scanned} 个候选文件。')
        for number, (criterion, ids) in enumerate(zip(audit.criteria, audit.evidence_ids), start=1):
            print(f'  {number}. {visible(criterion.requirement)}')
            if not ids:
                print('     本次检索未找到候选材料。')
            for source_id in ids:
                part = audit.excerpts[source_id - 1]
                print(f'     {visible(part.path)}:{part.start}–{part.end}')
    if audit.excerpts:
        if not review_repository_excerpts(audit.excerpts, preview=preview, verbose=verbose, sharing=sharing):
            return 0
        if sharing is not None:
            sharing.record('请求逐项核查')
        results = evaluate_audit(config, requirement, audit, brief=brief)
        if sharing is not None:
            checks_with_citations = sum(bool(result.citations) for result in results)
            sharing.record(f'本地核对出处 · {checks_with_citations} 项有引用')
    else:
        results = (AuditResult('unconfirmed', '本次检索没有找到对应的材料。'),) * len(audit.criteria)
    print('\n需求对照结果')
    for number, (criterion, result) in enumerate(zip(audit.criteria, results), start=1):
        print(f'  {number}. [{AUDIT_STATUSES[result.status]}] {visible(criterion.requirement)}')
        print('     ' + visible(result.reason))
        if result.citations:
            references = '、'.join(f'{visible(path)}:{start}–{end}' for path, start, end in result.citations)
            print('     依据 ' + references)
        if result.next_check:
            print('     待核实 ' + visible(result.next_check))
    if audit.limited and brief and not preview:
        print('部分文件未能检查。')
    return 0


def show_function_trace(config, cwd, name):
    entry, calls, limited = trace_function(cwd, name, api_key=config.api_key)
    print(f'函数入口 {visible(entry.qualified_name)}  {visible(entry.path)}:{entry.line}')
    for call in calls:
        print(f'  {visible(call.caller.qualified_name)} → {visible(call.target.qualified_name)}')
        print(f'    调用处 {visible(call.caller.path)}:{call.line}  定义 {visible(call.target.path)}:{call.target.line}')
    if not calls:
        print('在已扫描源码中没有解析出仓库内的直接函数调用。')
    if limited:
        print('有目录或文件受扫描上限或读取条件限制。')


def _show_planned_operation(step, label):
    params = step.parameters
    action = ACTION_NAMES[step.action]
    if 'text' in params:
        size = len(params.pop('text').encode('utf-8'))
        action += f'（拟写入 {size} 字节）'
    print(f'{label}  {action}')
    show_parameters(params)


def _run_planned_operation(step, label, completed, config, *, verbose=False):
    try:
        if show_plan(step, verbose=verbose):
            print(f'计划停止。前 {completed} 步已经完成。')
            return 1, None
        if not ask_confirmation():
            print(f'已取消剩余步骤。前 {completed} 步已经完成。')
            return 0, None
        result = execute_plan(step, confirmed=True, timeout=config.execution_timeout,
                              output_limit=config.output_limit)
    except AIShellError as exc:
        print(f'计划在{label}停止。' + visible(exc), file=sys.stderr)
        return 1, None
    show_result(result, verbose=verbose)
    facts = verified_result(step.action, result)
    if facts is None:
        print(f'{label}未获得成功回执，计划停止。已产生的文件保留在本机。')
        return 1, None
    return 0, facts


def run_task_plan(config, cwd, requirement, *, max_requests=2, preview=False, verbose=False):
    """先展示和校验整条计划，再逐步执行固定操作。"""
    if not 1 <= max_requests <= 20:
        raise AIShellError('模型请求次数必须在 1 到 20 之间。')
    print('正在请求完整计划……', flush=True)
    task = generate_task_plan(requirement, cwd, config, max_requests=max_requests,
                              on_format_retry=show_format_retry)
    if task.status != 'ready':
        label = {'needs_clarification': '请补充信息', 'needs_feedback': '需要逐步规划',
                 'refused': '未执行'}[task.status]
        print(label + '：' + visible(task.explanation))
        if task.status == 'needs_feedback':
            print('在会话中直接输入任务，可按每步结果继续规划。')
        return 2

    print('\n完整计划：' + visible(task.explanation))
    for index, node in enumerate(task.steps, start=1):
        label = f'第 {index} 步'
        if isinstance(node, DataStep):
            parameter = 'keyword' if node.action == 'SEARCH_FILES' else 'path'
            print(f'{label}  {ACTION_NAMES[node.action]}（使用第 {node.from_step} 步的本地结果）')
            show_parameters({parameter: node.argument})
            continue
        if not isinstance(node, Branch):
            _show_planned_operation(node, label)
            continue
        print(f'{label}  条件判断（{node.condition_label()}）')
        print('  用途：' + visible(node.explanation))
        for name, operations in (('成立', node.then), ('不成立', node.otherwise)):
            if not operations:
                print(f'  「{name}」无需执行操作。')
            for subindex, step in enumerate(operations, start=1):
                _show_planned_operation(step, f'  「{name}」第 {subindex} 项')
    preflight_task_plan(task)
    if preview:
        print('预览结束，没有执行。')
        return 0
    print('各步会单独确认，结果留在本机。')

    completed = 0
    observations, copied_digests = {}, {}
    for index, node in enumerate(task.steps, start=1):
        print(f'\n计划第 {index}/{len(task.steps)} 步')
        is_branch = isinstance(node, Branch)
        label = f'第 {index} 步'
        if is_branch:
            matched, values = node.evaluate(observations)
            name = '成立' if matched else '不成立'
            print(f'条件结果：{values}。选择「{name}」分支。')
            selected = node.then if matched else node.otherwise
            operations = [(f'{label}「{name}」分支第 {number} 项', step)
                          for number, step in enumerate(selected, start=1)]
        else:
            if isinstance(node, DataStep):
                node = node.materialize(observations, task.cwd)
            operations = [(label, node)]
        for label, step in operations:
            code, facts = _run_planned_operation(step, label, completed, config, verbose=verbose)
            if facts is None:
                return code
            if step.action == 'COPY_FILE':
                copied_digests[facts['destination']] = facts['sha256']
            if step.action == 'COUNT_LINES' and facts['path'] in copied_digests:
                if facts['sha256'] != copied_digests[facts['path']]:
                    print('统计时读到的副本与复制回执不一致，计划停止。')
                    return 1
                print('已核对统计时读到的副本内容。')
            if not is_branch:
                observations[index] = facts
            completed += 1
    print(f'本地计划执行完成：已完成 {completed} 步。')
    return 0


def run_session(config, cwd, *, requirement=None, max_steps=8, preview=False,
                timeout=None, output_limit=None, verbose=False, workflows=True, repository_mode=False):
    session = Session(config, cwd, max_steps=max_steps, workflows=workflows)
    sharing = RepositorySharing(config.base_url) if repository_mode else None
    if repository_mode:
        print('可以直接用中文提问，或用 /change 描述要修改的功能。内容发送和保存会按提示确认。输入 /help 看帮助。')
    else:
        print('已进入会话模式。每个任务最多 %d 次模型请求。执行和分享时请按提示输入编号。' % max_steps)
        print('模型接口：' + visible(config.base_url))
        print('会发送中文要求、基本环境和已授权的对话历史。结果分享前会请你选择。')
        print('输入中文描述本地操作，或输入 /help 看全部命令。')
    print('工作目录：' + visible(session.cwd))
    pending_text = requirement
    while True:
        try:
            text = pending_text if pending_text is not None else input('\n你：')
            pending_text = None
            text = text.strip()
            if not text:
                continue
            if text == '/exit':
                print('已退出会话。')
                return 0
            if text == '/reset':
                session.reset()
                if sharing is not None:
                    sharing.approved = False
                    sharing.last_run = None
                    print('已重置仓库分享授权和分析记录。')
                else:
                    print('已清空本地对话记忆；磁盘文件不变。')
                continue
            if text == '/sharing' and sharing is not None:
                sharing.approved = False
                print('已关闭持续分享，下次发送文件片段前会询问。')
                continue
            if text == '/last' and sharing is not None:
                show_last_repository_run(sharing.last_run)
                continue
            if text == '/details' and repository_mode:
                verbose = not verbose
                print('已开启处理详情。' if verbose else '已关闭处理详情。')
                continue
            if text.startswith('/cwd '):
                session = Session(config, text[5:].strip(), max_steps=max_steps, workflows=workflows)
                if sharing is not None:
                    sharing.approved = False
                    sharing.last_run = None
                    print('已切换项目：' + visible(session.cwd))
                else:
                    print('已切换工作目录并清空记忆：' + visible(session.cwd))
                continue
            if text == '/edit':
                print('/edit 文件路径 修改要求，例如 /edit README.md 在开头补一句用途。')
                continue
            if text.startswith('/edit '):
                path, edit_requirement = parse_edit_command(text[6:].strip())
                session.stop_step()
                if sharing is not None:
                    sharing.last_run = RepositoryRun()
                run_repository_edit(config, session.cwd, path, edit_requirement,
                                    preview=preview, verbose=verbose, sharing=sharing)
                continue
            if text == '/change' or text.startswith('/change '):
                arguments = text[8:].strip()
                flags = set()
                while arguments:
                    parts = arguments.split(maxsplit=1)
                    flag = parts[0]
                    if flag not in ('--test', '--plan'):
                        break
                    flags.add(flag)
                    arguments = parts[1] if len(parts) == 2 else ''
                if not arguments:
                    print('/change [--plan] [--test] 修改要求。程序会自动找相关文件。')
                    continue
                session.stop_step()
                if sharing is not None:
                    sharing.last_run = RepositoryRun()
                run_project_change(config, session.cwd, arguments, check_tests='--test' in flags,
                                   plan_first='--plan' in flags, preview=preview, verbose=verbose, sharing=sharing)
                continue
            if text == '/actions' and not repository_mode:
                for action, spec in REGISTRY.items():
                    print(action + '：' + spec['description'])
                continue
            if text in ('/cwd', '/help', '/plan', '/trace', '/audit'):
                if repository_mode:
                    print('直接问项目用途、具体实现，或它是否满足某些要求。')
                    print('也可直接做本地查询，例如「以只读模式统计 README.md 的行数」。')
                    print('/cwd 路径 切换项目，/sharing 撤销持续分享，/exit 退出。')
                    print('/last 查看上一次分析，/details 开关处理详情。')
                    print('告诉我要改的文件和要求，也可用 /edit 文件路径 修改要求。')
                    print('/change 修改要求可查找并改多个文件。加 --test 可先运行 Python 测试。')
                    print('也可用 /overview、/repo 问题、/audit 需求 指定分析方式。')
                    print('/trace 函数名 可以在本机查看 Python 调用关系。')
                    continue
                print('/cwd 路径：切换目录；/reset：清空记忆；/actions：操作字典；/exit：退出。')
                print(f'/plan 需求：先看完整计划，再逐步确认。最多 {MAX_PLAN_STEPS} 个主步骤，支持数字条件。')
                print('/edit 文件路径 修改要求：先看差异，再确认是否保存。')
                print('/change 修改要求可查找并改多个文件。加 --test 可先运行 Python 测试。')
                print('/repo 问题：在工作目录内查找源码，确认分享后解释代码并列出出处。')
                print('/overview [关注点]：查看仓库用途、结构、运行、依赖、部署、测试和其他材料。')
                print('/audit 需求：逐项核对仓库材料，给出判断和文件行号。')
                print('/trace 函数名：在本机追踪 Python 直接调用，显示调用处和定义行号。')
                print('/retry：分享后若接口暂时失败，可重新请求模型获取下一步。')
                print('执行确认选 1 执行或选 2 取消。结果分享选 1 发送、2 结束或 3 查看待发内容。')
                print('工作目录固定；每步仅允许字典中的操作，对话历史仅存在内存中。')
                continue
            if sharing is not None and (
                    not text.startswith('/') or text.split(maxsplit=1)[0] in ('/overview', '/repo', '/audit')):
                sharing.last_run = RepositoryRun()
            if text in ('/overview', '/repo') or text.startswith('/overview '):
                session.stop_step()
                run_repository_overview(config, session.cwd, text.partition(' ')[2].strip(),
                                        preview=preview, verbose=verbose, sharing=sharing)
                continue
            if text.startswith('/trace '):
                show_function_trace(config, session.cwd, text[7:].strip())
                continue
            if text.startswith('/audit '):
                session.stop_step()
                run_requirement_audit(config, session.cwd, text[7:],
                                      preview=preview, verbose=verbose, sharing=sharing)
                continue
            if text.startswith('/repo '):
                session.stop_step()
                run_repository_query(config, session.cwd, text[6:],
                                     preview=preview, verbose=verbose, sharing=sharing)
                continue
            if repository_mode:
                if text.startswith('/'):
                    print('此会话支持仓库分析与文件修改。输入 /help 查看可用命令。')
                else:
                    run_repository_question(config, session.cwd, text,
                                            preview=preview, verbose=verbose, sharing=sharing)
                continue
            if text.startswith('/plan '):
                session.stop_step()
                run_task_plan(config, session.cwd, text[6:].strip(), max_requests=max_steps,
                              preview=preview, verbose=verbose)
                continue
            if text == '/retry':
                if not session.can_continue:
                    print('没有可重试的模型请求。可以输入新的要求。')
                    continue
                next_requirement = None
            elif text.startswith('/'):
                print('未知会话命令。请用 /help 查看帮助，或用中文描述任务。')
                continue
            else:
                next_requirement = text
            local_step = None
            while True:
                if local_step is None:
                    print('正在请求模型（本任务第 %d/%d 次）……' % (session.requests + 1 if next_requirement is None else 1, max_steps))
                    step = session.suggest(next_requirement, on_format_retry=show_format_retry)
                    next_requirement = None
                else:
                    step, local_step = local_step, None
                if step.status in ('done', 'needs_clarification', 'refused'):
                    label = {'done': '模型根据检查结果判断完成',
                             'needs_clarification': '请补充信息', 'refused': '未执行'}[step.status]
                    print(label + '：' + visible(step.plan.explanation))
                    break
                if step.local_workflow:
                    label = '第 1/2 步，复制到目标' if step.status == 'ready' else '第 2/2 步，核对副本并统计行数'
                    print('预设流程：' + label)
                else:
                    print('步骤类型：' + ('检查任务结果' if step.status == 'verify' else '执行操作'))
                reasons = show_plan(step.plan, verbose=verbose)
                if preview or reasons:
                    print('预览结束，没有执行。' if preview else '本地检查拒绝了方案，没有执行。')
                    session.stop_step()
                    break
                if not ask_confirmation():
                    print('已取消这一步，没有执行。你可以继续输入新要求。')
                    if step.expected_digest is not None:
                        print('已经复制的文件仍保留在本机。')
                    session.stop_step()
                    break
                print('执行中……（Ctrl+C 取消）', flush=True)
                result = session.execute(confirmed=True, timeout=timeout, output_limit=output_limit)
                local_answer = session.can_answer_locally(text)
                show_result(result, verbose=verbose, local_answer=local_answer)
                if local_answer:
                    if step.local_workflow:
                        print('本地流程完成：副本内容一致，统计结果已显示。')
                    session.stop_step()
                    break
                if result.status == 'cancelled':
                    session.stop_step()
                    print('已中断任务，结果没有发送模型。')
                    break
                if step.local_workflow:
                    local_step = session.next_local_step()
                    if local_step is not None:
                        continue
                    if step.expected_digest is not None and result.exit_code == 0 and not result.truncated:
                        print('核对时的副本未通过内容比对，流程未确认完成。')
                    else:
                        print('本地流程停止。已产生的文件保留在本机。')
                    session.stop_step()
                    break
                if session.requests >= max_steps:
                    session.stop_step()
                    print('本任务的模型请求次数已用完。本步结果保留在本地，可以输入新任务。')
                    break
                mode = ask_share_feedback(session, verbose=verbose)
                if mode is None:
                    session.stop_step()
                    print('结果仅保留在本地，没有发送模型；可以输入新要求。')
                    break
                session.share_feedback(approved=True, mode=mode)
        except RetryableModelError as exc:
            print('错误：' + visible(exc), file=sys.stderr)
            if session.can_continue:
                print('输入 /retry 重新请求模型。已经执行的操作不会再运行。')
            else:
                session.stop_step()
                print('可以重新输入要求。')
        except (EOFError, KeyboardInterrupt):
            session.stop_step()
            print('\n已退出会话。')
            return 0
        except AIShellError as exc:
            session.stop_step()
            print('错误：' + visible(exc), file=sys.stderr)
            print('本轮已停止；可以修改要求，或用 /reset 清空记忆后重试。')


def main(argv=None):
    parser = argparse.ArgumentParser(description='自然语言驱动本地 Shell；默认展示后确认，回车取消。')
    parser.add_argument('requirement', nargs='?', help='自然语言要求；省略时交互输入')
    parser.add_argument('--cwd', default='.', help='指定工作目录（默认当前目录）')
    parser.add_argument('--config', help='本地 JSON 配置路径')
    parser.add_argument('--preview', action='store_true', help='仅联网生成和展示，绝不执行')
    parser.add_argument('--timeout', type=float, help='执行超时秒数，覆盖配置')
    parser.add_argument('--output-limit', type=int, help='stdout + stderr 总字节上限，超过则终止')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--session', action='store_true', help='连续对话，支持完整计划与逐步规划')
    modes.add_argument('--repository-session', action='store_true', help='直接用自然语言分析仓库或编辑指定文件')
    modes.add_argument('--plan', action='store_true', help='先显示完整计划，再逐步确认')
    modes.add_argument('--repo', action='store_true', help='分析工作目录中的仓库，列出相关源码和行号')
    modes.add_argument('--audit', action='store_true', help='对照仓库证据逐条检查自然语言需求')
    modes.add_argument('--container', metavar='IMAGE', help='在一次性离线容器中自动执行任务；需已有本地镜像')
    parser.add_argument('--step-by-step', action='store_true', help='会话模式关闭本地预设流程，逐步请求模型')
    parser.add_argument('--max-steps', type=int, default=8, help='会话中每个任务最多模型请求次数（1-20，默认8）')
    parser.add_argument('--verbose', action='store_true', help='显示详细执行信息和仓库证据范围')
    parser.add_argument('--list-actions', action='store_true', help='查看操作字典，不联网、不执行')
    args = parser.parse_args(argv)
    if args.list_actions:
        print(json.dumps(REGISTRY, ensure_ascii=False, indent=2))
        return 0
    try:
        config = load_config(args.config)
        if args.container:
            import asyncio
            from dataclasses import replace
            from .container_runtime import DockerRuntime
            from .terminal import run_task
            config = replace(config, execution_timeout=config.execution_timeout if args.timeout is None else args.timeout,
                             output_limit=config.output_limit if args.output_limit is None else args.output_limit)
            requirement = args.requirement if args.requirement is not None else input('请输入容器任务：').strip()
            if not requirement:
                return 0
            if not 1 <= args.max_steps <= 20:
                raise AIShellError('--max-steps 须为 1–20。')
            print('容器任务模式：只使用指定镜像，不挂载本机目录，不开放网络。')
            print('工作目录为容器内 /workspace；文件随任务容器删除，不保存到本机。')
            print('任务和命令输出将自动发送至 ' + visible(config.base_url) + '，最多 %d 次模型请求。' % args.max_steps)
            if args.cwd != '.':
                raise AIShellError('容器模式不使用本机 --cwd，工作目录固定为 /workspace。')
            if args.preview:
                print('预览结束，没有创建容器或请求模型。')
                return 0
            if not config.api_key:
                raise AIShellError('请先配置模型密钥。')
            if not ask_confirmation(action_label='创建一次性容器并执行整个任务'):
                return 0

            async def container_task():
                async with DockerRuntime(args.container, config.output_limit) as runtime:
                    return await run_task(config, requirement, runtime, max_steps=args.max_steps,
                                          command_timeout=config.execution_timeout)

            result = asyncio.run(container_task())
            print('任务状态：' + visible(result['status']))
            print(visible(result.get('summary', '未取得带有成功检查的完成结果。')))
            print('模型请求：%d；执行操作：%d。' % (result['model_requests'], len(result['steps'])))
            if args.verbose:
                for record in result['steps']:
                    print(visible(json.dumps(record, ensure_ascii=False)))
            return 0 if result['status'] == 'completed' else 1
        if args.repo or args.audit:
            question = args.requirement if args.requirement is not None else input('请输入仓库问题：')
            analyze = run_requirement_audit if args.audit else run_repository_query
            return analyze(config, working_directory(args.cwd), question, preview=args.preview, verbose=args.verbose)
        if args.session or args.repository_session or args.plan:
            # 在联网或确认前验证所有执行参数。
            from dataclasses import replace
            config = replace(config,
                             execution_timeout=config.execution_timeout if args.timeout is None else args.timeout,
                             output_limit=config.output_limit if args.output_limit is None else args.output_limit)
            if args.session or args.repository_session:
                return run_session(config, args.cwd, requirement=args.requirement,
                                   max_steps=args.max_steps, preview=args.preview, verbose=args.verbose,
                                   workflows=not args.step_by_step, repository_mode=args.repository_session)
            requirement = args.requirement if args.requirement is not None else input('请输入任务：').strip()
            if not requirement:
                return 0
            return run_task_plan(config, args.cwd, requirement, max_requests=args.max_steps,
                                 preview=args.preview, verbose=args.verbose)
        requirement = args.requirement
        if requirement is None:
            requirement = input('请输入要求（空行退出）：').strip()
            if not requirement:
                return 0
        print('将发送：你的要求、操作系统/架构、工作目录路径和 Shell 信息至 ' + visible(config.base_url))
        print('不读取或自动发送文件内容、目录列表、执行结果。执行时 Ctrl+C 取消。')
        print('正在请求模型……')
        plan = generate_plan(requirement, args.cwd, config, on_format_retry=show_format_retry)
        check_query_target(requirement, plan)
        reasons = show_plan(plan, verbose=args.verbose)
        if args.preview:
            print('预览结束，没有执行。')
            return 0
        if plan.status != 'ready' or reasons:
            print('方案不可执行，请补充要求或更换任务后重新生成。')
            return 2
        if not ask_confirmation():
            print('\n已取消，没有执行。')
            return 0
        print('执行中……（超时或输出超限会终止；Ctrl+C 取消）', flush=True)
        result = execute_plan(plan, confirmed=True,
                              timeout=args.timeout if args.timeout is not None else config.execution_timeout,
                              output_limit=args.output_limit if args.output_limit is not None else config.output_limit)
        show_result(result, verbose=args.verbose)
        if result.status != 'completed' or result.exit_code != 0:
            print('本次未正常完成。可参考真实错误调整要求后重新运行；新命令仍需确认。结果未发送模型。')
            return 1
        return 0
    except KeyboardInterrupt:
        print('\n已取消。')
        return 130
    except (AIShellError, EOFError) as exc:
        print('错误：' + visible(exc), file=sys.stderr)
        return 2
