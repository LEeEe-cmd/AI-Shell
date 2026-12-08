"""在项目根目录运行：python3 -m examples.call_from_python"""
from pathlib import Path
from aishell import load_config, generate_plan, execute_plan
from aishell.cli import show_plan, ask_confirmation


def main():
    root = Path(__file__).resolve().parents[1]
    config = load_config(root / 'config.local.json')
    plan = generate_plan('列出当前目录中的 Python 文件。', root / 'practice', config)
    reasons = show_plan(plan)  # 先查看方案，之后调用者自行决定是否执行
    if plan.status == 'ready' and not reasons and ask_confirmation():
        result = execute_plan(plan, confirmed=True, timeout=config.execution_timeout,
                              output_limit=config.output_limit)
        print(result)


if __name__ == '__main__':
    main()
