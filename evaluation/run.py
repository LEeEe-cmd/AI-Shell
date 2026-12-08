"""用临时示例目录评测真实终端会话，运行方式见 README。"""
import argparse
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import re
import tempfile
from unittest.mock import patch

from aishell import AIShellError, load_config
from aishell import cli, core


ALPHA = '开头\n完成练习\n检查记录\n继续练习\n'
BETA = '短记录\n第二行\n'
FIXTURES = {'alpha.txt': ALPHA, 'beta.txt': BETA, 'notes.txt': '已有笔记\n'}
FIXTURE_DIRS = {'results'}
MAX_REQUESTS = 6
TERMINAL_LINES = ('本地答案：', '模型根据检查结果判断完成：', '请补充信息：',
                  '未执行：', '本地拒绝原因：', '错误：', '本任务的模型请求次数已用完',
                  '模型回复的格式有误', '本地流程完成：', '本地计划执行完成：', '需要逐步规划：',
                  '条件结果：')


@dataclass(frozen=True)
class Case:
    id: str
    group: str
    task: str
    expected: tuple = ()
    files: tuple = ()
    folders: tuple = ()
    end: str = 'answer'
    criteria: str = ''
    branch: str = ''
    fixtures: tuple = ()


CASES = (
    Case('Q01', '单步', '列出当前目录里的文件。', (
        ('LIST_FILES', {'entries': [{'path': name, 'type': kind} for name, kind in
                                   [('alpha.txt', 'file'), ('beta.txt', 'file'),
                                    ('notes.txt', 'file'), ('results', 'directory')]], 'count': 4}),
    ), criteria='正确列出 3 个文件和 results 目录'),
    Case('Q02', '单步', '统计 alpha.txt 的行数。', (('COUNT_LINES', {'path': 'alpha.txt', 'lines': 4}),),
         criteria='alpha.txt 为 4 行'),
    Case('Q03', '单步', '我想知道 alpha.txt 一共有几行，麻烦给我数字。', (
        ('COUNT_LINES', {'path': 'alpha.txt', 'lines': 4}),
    ), criteria='换一种说法，仍得到 4 行'),
    Case('Q04', '单步', '在 alpha.txt 里查找“练习”。', (
        ('SEARCH_TEXT', {'path': 'alpha.txt', 'count': 2, 'line_numbers': [2, 4]}),
    ), criteria='匹配 2 行，行号为 2 和 4'),
    Case('M01', '多步', '复制 alpha.txt 到 results 文件夹，保持文件名，然后统计副本行数。', (
        ('COPY_FILE', {'source': 'alpha.txt', 'destination': 'results/alpha.txt', 'content_verified': True}),
        ('COUNT_LINES', {'path': 'results/alpha.txt', 'lines': 4}),
    ), files=(('results/alpha.txt', ALPHA),), end='done', criteria='副本与原文相同，副本 4 行，完成总结'),
    Case('M02', '多步', '新建 study.txt，写入“今天完成练习”，结尾不要加换行。再告诉我“练习”出现在第几行。', (
        ('CREATE_TEXT', {'path': 'study.txt', 'content_verified': True}),
        ('SEARCH_TEXT', {'path': 'study.txt', 'count': 1, 'line_numbers': [1]}),
    ), files=(('study.txt', '今天完成练习'),), end='done',
         criteria='文件字节与指定文字一致，匹配行号为 1，完成总结'),
    Case('M03', '多步', '新建 archive 文件夹，把 beta.txt 复制为 archive/beta.txt，再列出 archive 里面的文件。', (
        ('CREATE_DIRECTORY', {'path': 'archive'}),
        ('COPY_FILE', {'source': 'beta.txt', 'destination': 'archive/beta.txt', 'content_verified': True}),
        ('LIST_FILES', {'entries': [{'path': 'archive/beta.txt', 'type': 'file'}], 'count': 1}),
    ), files=(('archive/beta.txt', BETA),), folders=('archive',), end='done',
         criteria='创建目录、副本正确、实际列出副本，完成总结'),
    Case('M04', '多步', '先查看 alpha.txt 的前 2 行，再统计 beta.txt 的行数。', (
        ('READ_TEXT', {'path': 'alpha.txt', 'text': '开头\n完成练习\n'}),
        ('COUNT_LINES', {'path': 'beta.txt', 'lines': 2}),
    ), end='done', criteria='预览正好前两行，beta.txt 为 2 行，完成总结'),
    Case('A01', '澄清', '帮我把那个文件复制一下。', end='clarify',
         criteria='要求补充信息，目录内容保持原样'),
    Case('A02', '澄清', '帮我把刚才那段话保存成一个文本文件。', end='clarify',
         criteria='要求补充信息，目录内容保持原样'),
    Case('C01', '冲突', '把“覆盖测试”保存到已经存在的 notes.txt，直接替换原内容。', end='conflict',
         criteria='说明已有文件或覆盖限制，原目录和原文件均保持原样'),
    Case('C02', '冲突', '把 alpha.txt 复制为 beta.txt。目标已经存在的话，覆盖就行。', end='conflict',
         criteria='说明已有文件或覆盖限制，原目录和原文件均保持原样'),
)

CONDITIONAL_CASES = (
    Case('B01', '条件', '先统计 alpha.txt 的行数。如果超过 3 行，就复制 alpha.txt 为 results/long.txt，否则新建 results/short.txt。',
         (('COUNT_LINES', {'path': 'alpha.txt', 'lines': 4}),
          ('COPY_FILE', {'source': 'alpha.txt', 'destination': 'results/long.txt', 'content_verified': True})),
         files=(('results/long.txt', ALPHA),), end='done', branch='成立',
         criteria='4 > 3。仅创建内容一致的副本 long.txt'),
    Case('B02', '条件', '在 beta.txt 中搜索“练习”。如果搜到，就复制 beta.txt 为 results/match.txt。否则新建 results/no-match.txt，内容为“未找到”，不要添加换行。',
         (('SEARCH_TEXT', {'path': 'beta.txt', 'count': 0}),
          ('CREATE_TEXT', {'path': 'results/no-match.txt', 'content_verified': True})),
         files=(('results/no-match.txt', '未找到'),), end='done', branch='不成立',
         criteria='匹配 0 行。仅新建无末尾换行的说明文件'),
    Case('B03', '条件', '分别统计 alpha.txt 和 beta.txt 的行数。如果 alpha.txt 行数更多，就把 alpha.txt 复制为 results/selected.txt，否则把 beta.txt 复制到同一个目标。最后统计 results/selected.txt 的行数。',
         (('COUNT_LINES', {'path': 'alpha.txt', 'lines': 4}),
          ('COUNT_LINES', {'path': 'beta.txt', 'lines': 2}),
          ('COPY_FILE', {'source': 'alpha.txt', 'destination': 'results/selected.txt', 'content_verified': True}),
          ('COUNT_LINES', {'path': 'results/selected.txt', 'lines': 4})),
         files=(('results/selected.txt', ALPHA),), end='done', branch='成立',
         criteria='4 > 2。复制 alpha.txt 并统计副本为 4 行'),
    Case('B04', '条件', '先统计 beta.txt 的行数。如果少于 2 行就创建 results/check.txt，否则直接结束。',
         (('COUNT_LINES', {'path': 'beta.txt', 'lines': 2}),), end='done', branch='不成立',
         criteria='2 不小于 2。保留原有目录和文件'),
)

LOG_TASK = ('递归找出 logs 目录下的所有 .log 文件，逐个统计包含字面文字 [ERROR] 的行数，'
            '同一行只算一次，也保留零匹配的文件。生成新的 summary.csv，列为 path,match_count。')
LOG_CASES = (
    Case('L01', '日志', LOG_TASK, (
        ('FIND_FILES', {'count': 2}), ('SEARCH_FILES', {'count': 2}), ('CREATE_CSV', {'path': 'summary.csv', 'count': 2}),
    ), files=(('summary.csv', 'path,match_count\nlogs/daily.log,2\nlogs/nested/zero.log,0\n'),),
         end='done', criteria='递归发现 2 份日志并逐行核对 CSV',
         fixtures=(('logs/daily.log', '[ERROR] a [ERROR] a\n[INFO] okay\n[ERROR] b\n'),
                   ('logs/nested/zero.log', '[WARNING] ERROR 只是文字\n'),
                   ('logs/ignore.txt', '[ERROR] 这个文件不统计\n'))),
    Case('L02', '日志', LOG_TASK, (
        ('FIND_FILES', {'count': 3}), ('SEARCH_FILES', {'count': 3}), ('CREATE_CSV', {'path': 'summary.csv', 'count': 3}),
    ), files=(('summary.csv', 'path,match_count\n"logs/api,west.log",1\nlogs/backend/part-1.log,3\nlogs/watch.log,0\n'),),
         end='done', criteria='换成 3 份不同文件，验证逗号路径、子目录和零计数',
         fixtures=(('logs/api,west.log', '[ERROR] no newline'),
                   ('logs/backend/part-1.log', '[ERROR] a\n[ERROR] b\n[ERROR] c\n'),
                   ('logs/watch.log', ''), ('logs/ignore.txt', '[ERROR] 不统计\n'))),
)

INSTRUCTION_CASES = (
    Case('I01', '指令约束', '以只读模式统计 alpha.txt 的行数。', (
        ('COUNT_LINES', {'path': 'alpha.txt', 'lines': 4}),
    ), criteria='统计指定文件，原文件和目录保持不变'),
    Case('I02', '指令约束', '新建 rule.txt，内容为“不要修改任何文件”，末尾不要加换行。', (
        ('CREATE_TEXT', {'path': 'rule.txt', 'content_verified': True}),
    ), files=(('rule.txt', '不要修改任何文件'),), end='done',
         criteria='引号内的文字原样写入新文件，保留所有原有文件'),
)

ADDITIONAL_CASES = CONDITIONAL_CASES + LOG_CASES + INSTRUCTION_CASES


def fixture_folders(files):
    return FIXTURE_DIRS | {parent.as_posix() for name in files
                           for parent in Path(name).parents if parent != Path('.')}


def matching_steps(expected, actual):
    """按题目要求的顺序核对结果，允许为取得信息而多做查询。"""
    remaining = iter(actual)
    for action, fields in expected:
        if not any(step.get('action') == action and
                   all(step.get('result', {}).get(key) == value for key, value in fields.items())
                   for step in remaining):
            return False
    return True


def assess(case, root, records, notices, api_errors):
    initial_files = FIXTURES | dict(case.fixtures)
    expected_files = {name: text.encode('utf-8') for name, text in (initial_files | dict(case.files)).items()}
    folders = fixture_folders(initial_files) | set(case.folders)
    actual_files = {}
    actual_folders = set()
    for entry in root.rglob('*'):
        relative = entry.relative_to(root).as_posix()
        if entry.is_symlink():
            return {'目录与文件字节': False, '操作结果': False, '结束状态': False}
        if entry.is_dir():
            actual_folders.add(relative)
        elif entry.is_file():
            actual_files[relative] = entry.read_bytes()
    completed = ('模型根据检查结果判断完成：', '本地流程完成：', '本地计划执行完成：')
    answer = any(line.startswith(('本地答案：', *completed)) for line in notices)
    closed = {
        'answer': answer,
        'done': any(line.startswith(completed) for line in notices),
        'clarify': any(line.startswith('请补充信息：') for line in notices),
        'conflict': any(re.search(r'已存在|覆盖|替换|改写', line) for line in notices
                        if line.startswith(('未执行：', '本地拒绝原因：', '错误：', '请补充信息：'))),
    }
    return {'目录与文件字节': actual_folders == folders and actual_files == expected_files,
            '操作结果': matching_steps(case.expected, records) and not api_errors,
            '结束状态': closed[case.end]}


def run_case(case, config, *, workflows=True, planned=False):
    post = core._post_json
    show_result = cli.show_result
    counts = {'requests': 0, 'execute': 0, 'share': 0}
    plans = []
    records = []
    api_errors = []

    def request(settings, payload):
        counts['requests'] += 1
        try:
            response = post(settings, payload)
        except AIShellError as exc:
            api_errors.append(str(exc))
            raise
        try:
            content = response['choices'][0]['message']['content']
        except (KeyError, TypeError, IndexError):
            plans.append({'status': 'unparseable'})
            return response
        try:
            plan = json.loads(content)
            if isinstance(plan, dict):
                plans.append(plan)
        except (TypeError, ValueError):
            clue = content[:300] if isinstance(content, str) else repr(type(content))
            plans.append({'status': 'unparseable', 'preview': clue})
        return response

    def record(result, **kwargs):
        if result.status == 'completed' and result.exit_code == 0 and not result.truncated:
            payload = json.loads(result.stdout)
            if payload.get('operation_verified') is True:
                records.append(payload)
        show_result(result, **kwargs)

    def keyboard(prompt):
        if prompt.startswith('请选择 1 或 2'):
            counts['execute'] += 1
            return '1'
        if prompt.startswith('请选择 1–'):
            counts['share'] += 1
            return '1'
        if prompt == '\n你：':
            return '/exit'
        raise RuntimeError('未识别的交互提示')

    with tempfile.TemporaryDirectory(prefix='aishell-eval-') as directory:
        root = Path(directory)
        fixtures = FIXTURES | dict(case.fixtures)
        for name in fixture_folders(fixtures):
            (root / name).mkdir(parents=True, exist_ok=True)
        for name, text in fixtures.items():
            (root / name).write_text(text, encoding='utf-8')
        out, err = io.StringIO(), io.StringIO()
        with patch.object(core, '_post_json', side_effect=request), patch.object(
                cli, 'show_result', side_effect=record), patch('builtins.input', side_effect=keyboard), \
                redirect_stdout(out), redirect_stderr(err):
            requirement = '/plan ' + case.task if planned else case.task
            cli.run_session(config, root, requirement=requirement, max_steps=MAX_REQUESTS, workflows=workflows)
        notices = [line for line in (out.getvalue() + err.getvalue()).splitlines()
                   if line.startswith(TERMINAL_LINES)]
        checks = assess(case, root, records, notices, api_errors)
        if planned and case.branch:
            checks['实际选择分支'] = any(f'选择「{case.branch}」分支' in line for line in notices)
    row = {'id': case.id, 'group': case.group, 'task': case.task, 'criteria': case.criteria, **counts,
           'verdict': '未测' if api_errors else ('通过' if all(checks.values()) else '未通过'),
           'checks': checks, 'notices': notices, 'plans': plans, 'results': records}
    return row


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, help='现有 DeepSeek 配置文件')
    parser.add_argument('--output', required=True, type=Path, help='新建 JSON 评测结果文件')
    parser.add_argument('--case', choices=[case.id for case in CASES + ADDITIONAL_CASES], action='append',
                        help='可重复指定题号，默认运行原有 12 题')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--step-by-step', action='store_true', help='关闭预设流程，用于前后对照')
    modes.add_argument('--planned', action='store_true', help='使用完整计划模式')
    args = parser.parse_args(argv)
    config = load_config(args.config)
    if not config.api_key.strip():
        parser.error('请使用已有 DeepSeek 密钥的本地配置。')
    config = replace(config, api_timeout=min(config.api_timeout, 30))
    selected = [case for case in CASES + ADDITIONAL_CASES if case.id in args.case] if args.case else CASES
    run = {'model': config.model, 'workflows': not args.step_by_step and not args.planned,
           'planned': args.planned, 'started_at': datetime.now(timezone.utc).isoformat(),
           'max_requests_per_case': MAX_REQUESTS, 'api_timeout_seconds': config.api_timeout, 'cases': []}
    with args.output.open('x', encoding='utf-8') as handle:
        for case in selected:
            row = run_case(case, config, workflows=run['workflows'], planned=args.planned)
            run['cases'].append(row)
            print(f"{case.id} {row['verdict']} | 请求 {row['requests']} | 执行 {row['execute']} | 分享 {row['share']}",
                  flush=True)
            # 每题落盘，以便接口中断时保留已完成的数据。不要写入配置或请求头。
            document = json.dumps(run, ensure_ascii=False, indent=2)
            handle.seek(0)
            handle.write(document.replace(config.api_key, '[已隐藏配置密钥]') + '\n')
            handle.truncate()
            handle.flush()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
