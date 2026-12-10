# 容器任务模式

需要自动创建文件、修改代码、运行程序并检查结果时，可以使用新增的容器入口。先在 Docker 中准备一个包含所需工具的本地镜像，再在项目目录执行：

```sh
./ai-shell --container 你的本地镜像 --config ./config.local.json --max-steps 12 "创建一个小程序，运行测试并展示结果"
```

启动后选择 `1`，授权本次完整任务。模型先观察容器环境，再执行命令、读取输出、修正问题并检查结果。无需逐次输入 EXECUTE 或 SEND；本次任务和命令输出会自动发送到配置的模型接口。加 `--verbose` 可查看具体操作，加 `--preview` 只显示模式说明，不创建容器也不调用 API。

这是一次性容器：工作目录 `/workspace`，不挂载本机目录、不开放网络，根文件系统只读，以普通用户运行。允许在 `/workspace` 和 `/tmp` 创建源码、数据和配置，使用镜像已带的语言工具；目标环境不要求 Python。容器使用 512 MB 内存和一个 CPU，默认单命令 30 秒、总任务 900 秒，请求数受 `--max-steps` 限制。超时或输出超限会删除整个任务容器，避免留下后台进程。

**文件随容器删除，不会保存到本机。**目前适合独立练习和验证，不能直接处理本机仓库，也不能联网安装依赖。需要的依赖应事先放入镜像。此入口的能力和权限不同于原有本机文件模式，原来的本机入口仍按原有确认与文件边界运行。

模型每次修改后必须重新执行检查，才能报告完成。这里的“完成”表示模型执行过一个成功检查，不能代替独立验收。模型仍可能选错检查或遗漏要求，应查看输出和实际产物。

## 使用说明

所有命令从项目根目录执行。统一入口是 ./ai-shell，也支持 python3 -m aishell。

首次准备环境见 [安装说明](setup.md)，评测版本与记录字段见 [评测复现说明](evaluation.md)。

## 配置与启动

需要 Python 3.9+，日常功能使用标准库。首次执行：

    test -e config.local.json || cp config.example.json config.local.json
    chmod 600 config.local.json

在本地编辑器填写 api_key。也可设置 DEEPSEEK_API_KEY，环境变量优先。reasoning 默认 false，仓库分析和修改可设置 true 开启低强度推理。

选择实际工作目录：

    ./ai-shell --session --config ./config.local.json --cwd "/你的工作目录"
    ./ai-shell --repository-session --config ./config.local.json --cwd "/你的仓库路径"

相对路径都以指定工作目录为准。新建和复制目标存在时拒绝覆盖。

## 普通文件操作

输入中文要求，按菜单确认执行。操作字典可离线查看：

    ./ai-shell --list-actions

| 操作 | 用途 |
| --- | --- |
| LIST_FILES | 列出一层目录 |
| FIND_FILES | 按文件名通配符递归查找 |
| READ_TEXT | 预览 UTF-8 文本 |
| COUNT_LINES | 统计换行符数 |
| SEARCH_TEXT | 单文件文字搜索 |
| CREATE_DIRECTORY | 新建一级目录 |
| CREATE_FILE | 新建空文件 |
| CREATE_TEXT | 新建 txt 或 md 并写入文本 |
| COPY_FILE | 复制普通文件并校验内容 |

可以输入“列出当前目录里的文件”“统计 README.md 的行数”等要求。操作参数须通过本地校验，实际执行由 Python 标准库完成。

多步任务执行后，先检查待分享反馈，再按菜单授权发送给模型。部分简单查询可以直接在本地回答。

## 仓库分析

输入“这个项目做什么”“哪段代码实现某个功能”等问题。回答包含核对过的文件与行号。

| 命令 | 用途 |
| --- | --- |
| /overview 关注点 | 项目用途、结构、运行和依赖 |
| /repo 问题 | 定位具体实现 |
| /audit 需求 | 逐项核对支持情况与证据 |
| /trace 函数名 | 静态追踪 Python 导入和直接调用 |
| /sharing | 查看或撤销持续分享授权 |
| /details | 开关处理详情 |
| /last | 查看上一题的步骤与耗时 |
| /cwd 路径 | 切换工作目录并清空相关记忆 |
| /reset | 重置会话 |
| /exit | 退出 |

片段或全文的分享范围以终端提示为准。持续授权仅适用于本次会话和当前仓库。源码分析说明实现中存在什么，实际运行行为需另行检查。

## 修改已有文件

在会话中输入：

    /edit path/to/file.py 具体修改要求
    /change 具体修改要求
    /change --plan 需要多项交付的修改要求
    /change --plan --test 需要同时通过 Python 测试的修改要求

程序先确认源码分享，再生成差异。保存前复查文件是否有外部改动，并检查补丁冲突和 Python 语法。需要测试时，在离线 Docker 临时副本中运行 tests/ 下的标准库 unittest。

首次使用该测试方式，启动 Docker 并准备镜像：

    docker pull python:3.12-slim

测试反馈按提示授权后发送。实际保存修改需要确认。第三方依赖和其他测试框架需要项目自身的验证环境。

会话也支持 /plan 生成完整操作计划。操作按依赖执行，条件分支依据已有本地回执决定。明确要求“只读”时，程序检查并拦截写入操作。

路径越界、隐藏文件、本地密钥配置、链接和不支持的动作在执行前校验。执行超时或读取超过限额会返回失败或截断状态。

## Terminal-Bench 评测

需要 Docker、uv/uvx、DeepSeek API 和 terminal-bench/terminal-bench@5 数据。Harbor 固定为 0.28.0。

    python3 -m evaluation.run_batch
    python3 -m evaluation.run_batch --prepare
    python3 -m evaluation.run_batch --run --cached-only --task mvcc-lsm-compaction --task embedding-drift-monitor --agent-seconds 1500

第一行只核对本地清单。默认数据路径为 ~/Downloads/terminal-bench-4.1.0/terminal-bench，可用 --dataset-dir 修改，用 --jobs-dir 设置结果目录。

自动评测在授权文件范围内执行规划、补丁校验、公开检查、复查和回归保护。复杂评测启用低强度推理，每题最多十次模型请求，单次请求最多等待 180 秒。每批固定一份源码快照，各题从原始环境开始。

官方验证器交卷后独立评分。batch-summary.json 记录有效分、请求数、用量、耗时和检查通过数。环境失败、超时和未获得有效结果会单列。baseline 对照需要披露公开检查和文件访问范围。

更多参数：

    python3 -m evaluation.run_batch --help
    python3 -m evaluation.run_harbor --help

仓库分析能力的固定样例评测：

    python3 evaluation/repository.py --config ./config.local.json

该入口将 tests/fixtures/repository 的必要材料复制到临时目录，不修改测试原件。

## 从 Python 调用

    from aishell import load_config, generate_plan, execute_plan

    config = load_config("config.local.json")
    plan = generate_plan("列出当前目录", ".", config)
    print(plan.action, plan.parameters)

    # 调用方获得用户确认后才执行：
    # result = execute_plan(plan, confirmed=True)

回执包含 stdout、stderr、exit_code、duration、status。模块导入不执行文件操作或发起网络请求。

## 本地测试

    python3 -m unittest discover -s tests -v

项目测试模拟模型回复，真实执行受限文件操作。真实 API 和 Terminal-Bench 评测需单独运行，并产生服务用量。
