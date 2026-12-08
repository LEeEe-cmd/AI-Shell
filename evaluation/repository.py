"""用固定的订单示例核对仓库分析结果，评判规则留在本地。"""
import argparse
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
import io
from pathlib import Path
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parent.parent
FIXTURE_ROOT = PROJECT / 'tests' / 'fixtures' / 'repository'
sys.path.insert(0, str(PROJECT))
from aishell import cli, core


FIXTURE_FILES = (
    'README.md', 'example-orders.csv', 'pyproject.toml',
    'orders/__main__.py', 'orders/main.py', 'orders/reader.py', 'orders/report.py', 'orders/totals.py',
    'tests/test_totals.py', '.github/workflows/tests.yml',
)


@dataclass(frozen=True)
class Case:
    name: str
    question: str
    path: str = ''
    line: int = 0


CASES = (
    Case('overview', '这是什么项目，主要用来做什么？', 'README.md', 3),
    Case('lookup', '哪段代码按客户累加订单金额？指出具体文件和行号。', 'orders/totals.py', 4),
    Case('requirements', '核查这个项目是否支持导出 CSV 和导出 PDF，请分别给结论。'),
)


def run_case(case, config, *, single_pass=False):
    answers = []
    audits = []
    requests = 0
    failed_api = False
    send = core._post_json
    report_answer = cli.show_repository_answer
    evaluate = cli.evaluate_audit

    def request(settings, payload):
        nonlocal requests, failed_api
        requests += 1
        try:
            return send(settings, payload)
        except core.AIShellError:
            failed_api = True
            raise

    def capture_answer(answer, **options):
        answers.append(answer)
        report_answer(answer, **options)

    def capture_audit(settings, requirement, audit, **options):
        results = evaluate(settings, requirement, audit, **options)
        audits.extend(zip(audit.criteria, results))
        return results

    with tempfile.TemporaryDirectory(prefix='aishell-repo-eval-') as directory:
        root = Path(directory)
        for name in FIXTURE_FILES:
            target = root / name
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes((FIXTURE_ROOT / name).read_bytes())
        started = perf_counter()
        with patch.object(core, '_post_json', side_effect=request), patch.object(
                cli, 'show_repository_answer', side_effect=capture_answer), patch.object(
                cli, 'evaluate_audit', side_effect=capture_audit), patch(
                'builtins.input', side_effect=['2' if single_pass else '1', '/exit']), redirect_stdout(
                io.StringIO()), redirect_stderr(io.StringIO()):
            cli.run_session(config, root, requirement=case.question, repository_mode=True)
        elapsed = perf_counter() - started

    if case.path:
        checks = [any(path == case.path and first <= case.line <= last and relation == 'match'
                      for answer in answers for path, first, last, relation, _ in answer.matches)]
    else:
        checks = [
            any('csv' in criterion.requirement.casefold() and result.status == 'supported'
                and any(path == 'orders/report.py' and first <= 7 <= last
                        for path, first, last in result.citations) for criterion, result in audits),
            any('pdf' in criterion.requirement.casefold() and result.status == 'unconfirmed'
                for criterion, result in audits),
        ]
    return ('未测' if failed_api else ('通过' if all(checks) else '未通过')), requests, elapsed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, help='使用已有的模型配置')
    parser.add_argument('--case', choices=[case.name for case in CASES], action='append', help='只运行选中的题')
    parser.add_argument('--single-pass', action='store_true', help='每题仅授权首批材料，用于和允许补查的模式对比')
    args = parser.parse_args(argv)
    config = core.load_config(args.config)
    if not config.api_key:
        parser.error('请使用已有模型密钥的本地配置。')
    outcomes = []
    for case in CASES:
        if args.case and case.name not in args.case:
            continue
        verdict, requests, elapsed = run_case(case, config, single_pass=args.single_pass)
        outcomes.append(verdict)
        print(f'{case.name:<12} {verdict} | 请求 {requests} 次 | {elapsed:.2f} 秒', flush=True)
    print(f'通过 {outcomes.count("通过")}/{len(outcomes)}，未测 {outcomes.count("未测")}。')
    return 0 if all(verdict == '通过' for verdict in outcomes) else 1


if __name__ == '__main__':
    raise SystemExit(main())
