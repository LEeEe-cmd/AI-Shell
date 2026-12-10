# 通用容器执行入口（新增实验模式）

`evaluation.terminal_agent:TerminalAIShellAgent` 使用与本地 `--container` 模式相同的 `aishell/terminal.py` 控制循环，不读取题目注册表或预设单题检查。它可以在任务容器中探查目录、创建文件、修改代码和配置、执行项目程序及检查输出；目标镜像仅需 POSIX sh 和 timeout，不要求 Python。

通过 Harbor 的 `--agent evaluation.terminal_agent:TerminalAIShellAgent` 显式选择，并像已有入口一样提供 `AISHELL_HARBOR_CONFIG` 和项目 `PYTHONPATH`。它固定最多 20 次模型请求和 900 秒总额度。这里只新增可选实现，不修改已冻结批次或覆盖原始分数；新的正式比较必须重新冻结代码、另选未用于调试的任务。原来 `run_baselines` 的默认入口仍是既有 discovery 模式，不能把其成绩算作新模式成绩。

Harbor 模式使用已审核的官方 Docker 任务环境，拒绝额外主机挂载。它的网络、服务和可写目录由 Harbor 任务配置决定，与本地离线只读根文件系统的容器模式不同。Shell 命令在任务容器中执行，API 密钥只由主机加载。命令的退出码、输出和截断状态均记录在 `agent/ai-shell-terminal.json`。独立官方验证器仍负责最终评分；模型选择的成功检查不等于官方通过。

## 评测配置与版本记录

## 固定条件

| 项目 | 当前设置 | 代码位置 |
| --- | --- | --- |
| Harbor | 0.28.0 | evaluation/run_harbor.py |
| 题库 | terminal-bench/terminal-bench@5 | evaluation/harbor_tasks.py |
| 默认模型别名 | deepseek/deepseek-flash | evaluation/run_harbor.py |
| 代码评测推理 | enabled，low | aishell/repository.py |
| 推理请求最大输出 | 65536 tokens，包含推理和最终回复 | aishell/repository.py |
| 单次模型请求超时 | 180 秒 | evaluation/run_harbor.py |
| discovery 请求上限 | 每题 10 次 | evaluation/adaptive.py |
| adaptive 请求上限 | 每题 3 次 | evaluation/adaptive.py |
| 默认 Agent 时间额度 | discovery 720 秒，adaptive 480 秒 | evaluation/run_batch.py |
| 题目环境平台 | linux/amd64 | 固定官方镜像 |
| 批量运行次数 | 每题一次，顺序执行 | evaluation/run_batch.py |

可用 --agent-seconds 修改 Agent 时间额度。Docker 初始化与官方验证器使用题目自身额度。模型为服务端别名，运行日期和服务端升级都可能影响结果。仓库普通会话的设置由 config.local.json 控制，上表对应专用评测入口。

## 每次批量评测保存什么

batch-summary.json 保存以下记录：

| 字段 | 含义 |
| --- | --- |
| harbor_version、model、variant | 工具版本、模型名和 Agent 模式 |
| runner_sha256 | aishell/ 和 evaluation/ 中所有 Python 源码的固定摘要 |
| agent_seconds、max_model_calls_per_task | 本批次的时间和请求额度 |
| protocol | 题库版本、推理设置、输出额度、请求超时、任务平台、单题运行次数和主机信息 |
| tasks[].manifest_sha256、instruction_sha256 | 实际校验的题目配置与题面摘要 |
| tasks[].images | Agent 和官方验证器的镜像摘要 |
| tasks[].public_checks | AI-Shell 获准运行的公开检查名称 |
| tasks[].discovery | 实际扫描与允许修改、只读的文件范围 |
| tasks[].reward、official_checks | 有效整题分和官方检查数 |
| tasks[].tokens、model_requests | API 返回的用量和请求次数 |
| tasks[].elapsed_seconds、agent_seconds | 包含环境与验证的总时间，以及 Agent 时间 |

protocol.launcher_python 是启动批次的 Python，实际 Harbor Agent 可能由 uvx 选择另一版本。试验目录中的 agent/ai-shell-actions.json 另存 runtime 和 model_settings，记录实际 Agent Python、主机架构和模型设置。

每批运行先保存 runner/ 源码快照，runner_sha256 对应该快照。镜像准备记录在 images.json。配置密钥不写入上述版本字段。原始任务源码、轨迹和输出可能包含题目材料，保留在本地结果目录。

## 复现与比较

1. 使用对应批次的 runner/，或确认当前源码摘要一致。
2. 固定相同 @5 题库，核对题面、配置和镜像摘要。
3. 使用相同模型、推理设置、Agent 模式、时间与请求额度。
4. 每次从原始题目环境开始，记录完整结果。
5. 对比官方整题分、有效评分数、失败类型、耗时和用量。

可以在项目根目录查看当前源码摘要：

```sh
python3 -c 'from pathlib import Path; from evaluation.run_batch import runner_digest; print(runner_digest(Path.cwd()))'
```

与开源 Agent 对比时，还需记录对方的仓库提交或软件版本、终端步数、公开检查与文件访问权限。AI-Shell 的单题公开检查属于开发条件，需要在对比记录中披露。未见题实验应在冻结实现后选题。

## 历史结果兼容

旧批次可能没有 protocol、runtime 或 model_settings。这些字段缺失表示当时未记录，不能用当前默认值补成历史事实。模型返回的 token 字段也可能因服务版本变化有所不同。

有效均分仅使用取得有效评分的题。环境故障、超时、异常及选中任务总数需同时报告。重复运行时保留每次结果，用相同重复次数比较稳定性。

## 开源 Baseline 小规模对比

`evaluation/run_baselines.py` 顺序运行 mini-SWE-agent、Terminus-2 和 AI-Shell。当前先用两个开发题验证对比流程：`embedding-drift-monitor` 和 `mvcc-lsm-compaction`，每个 Agent 每题运行一次。它们曾用于 AI-Shell 开发，不能作为未见题成绩，也不能直接与全榜得分比较。

运行前需要 Docker 正在运行、`uvx` 缓存中的 `harbor==0.28.0`、已下载的 @5 题库和四个官方镜像，以及本地 DeepSeek 配置。首次准备终端工具包时需要访问 Ubuntu 软件源。两个任务均使用 Ubuntu 24.04 镜像；这里下载的 tmux 包不能直接套用到其他发行版镜像。

在项目目录执行以下命令，先取得固定版本的上游源码：

```sh
git clone https://github.com/SWE-agent/mini-swe-agent.git "$HOME/Downloads/AI-Shell-baselines/mini-swe-agent"
git -C "$HOME/Downloads/AI-Shell-baselines/mini-swe-agent" checkout 04d809ceab9df28f9adaed044884180159172930
python3 -m evaluation.run_baselines
```

源码目录已有时无需重复 clone。脚本要求该提交源码未被修改。mini-SWE-agent 为 2.4.6，使用其原始 Agent、提示模板和模型调用逻辑，我们只桥接 Harbor 容器执行接口。Terminus-2 使用 Harbor 0.28.0 内置实现，提前离线安装 tmux，关闭终端录制和历史摘要。API 在主机调用，模型生成的终端操作在题目容器中执行。

Terminus-2 的实现位于 [Harbor 上游仓库](https://github.com/harbor-framework/harbor/tree/v0.28.0/src/harbor/agents/terminus_2)。v0.28.0 对应提交 `5e117052dfa4a6262c93fc5d5655473b0ce38969`。本地源码位于 `~/Downloads/AI-Shell-baselines/harbor`；使用稀疏检出只保留 Terminus-2 相关文件，不复制完整注册表。实验仍使用上述固定版本安装包。

本对比设置为同一 `deepseek/deepseek-flash`、thinking enabled、low、每次最多 65536 输出 tokens、请求超时 180 秒、Agent 时间 1500 秒、最多 10 轮模型决策。不同框架每轮允许的命令和检查数量不同，10 轮不是相同工作量。AI-Shell 另有预设公开检查和审核过的修改范围，开源 Agent 可以使用一般终端命令；这些信息必须和分数一起说明。AI-Shell 的首次公开检查和回归检查也计入其整体流程。

结果保存在 `~/Downloads/terminal-bench-results/baselines-时间/`，包括源码快照、上游提交、工具包摘要、原始轨迹、官方评分和 `comparison.json`。`reward` 为官方整题分，`official_checks` 是具体通过数；达到轮次上限时依然可能有有效官方分数。缺少用量记录应保留为空，费用是工具根据价格表估算的美元金额，不等于账单。DeepSeek 多轮推理字段的兼容警告单独记录，不能忽略其对结果的潜在影响。

已结束的批次可以重新读取用量、耗时与警告记录，不会再次调用 API：

```sh
python3 -m evaluation.run_baselines --summarize /绝对路径/已完成的批次目录
```

下一阶段需先冻结全部实现，再选择未用于调试的任务，扩大样本并设置相同重复次数。不要根据每题隐藏检查结果修改 Agent 后，把重跑成绩当作首次未见题成绩。

## 本地未参与调试的新题

先创建选题清单，再准备环境和冻结代码，最后正式运行：

```sh
python3 -m evaluation.run_baselines --make-holdout-plan "$HOME/Downloads/terminal-bench-results/holdout-plan.json"
python3 -m evaluation.run_baselines --plan "$HOME/Downloads/terminal-bench-results/holdout-plan.json" --prepare-only --pull-images --image-pull-timeout 900 --output "$HOME/Downloads/terminal-bench-results/holdout-batch"
python3 -m evaluation.run_baselines --resume "$HOME/Downloads/terminal-bench-results/holdout-batch"
```

清单以固定种子和 SHA256 排序，从公开元数据中选三题：Software 类、Agent 和验证器内存均不超过 4096 MB、无需 GPU、验证器额度不超过 900 秒。排除代码中登记过以及本地历史结果中运行过的题，包括历史失败题。选择过程不读取 solution 或 tests，不根据得分替换题目。清单保存候选池、排除名单、题面与配置摘要；已有清单不能被同名覆盖。这只是本地开发之外的任务，不保证模型训练时未见过。

新题批次固定每题每 Agent 一次、Agent 时间 900 秒、开源 Agent 最多 20 轮决策。AI-Shell 沿用原有求解器，其内部上限仍为 10 次请求。实际次数和 token 用量都需同时报告。该批次使用 `BlindAIShellAgent`，只从 `/app` 自动扫描，不读取已登记题目的文件列表、修复提示或单题公开检查。它继承现有文件权限边界：不读取隐藏答案，不开放任意 Shell，不创建未扫描到的新文件，不改测试、配置或工作区外文件。这些能力限制会直接反映在结果里。

Terminus-2 开启上游 `interleaved_thinking` 选项，并保留模型真实返回的空字符串。mini-SWE-agent 在消息适配层仅从原始响应恢复已有推理字段，不修改上游决策提示，也不虚构历史内容。`reasoning_audit` 区分字段缺失与服务端返回空内容：LiteLLM 1.112.3 对空字符串也会输出“缺失”警告，单凭警告不能断定框架丢失了推理内容。DeepSeek 对带 tools 的请求要求传回历史推理字段，参见[官方说明](https://api-docs.deepseek.com/guides/thinking_mode/)。

终端工具按每个官方 Agent 镜像摘要独立准备，避免复用另一发行版的安装包。预装 tmux 的镜像直接使用原工具；需要安装时从该镜像的软件源准备 Debian/Ubuntu 或 Alpine 包。环境准备阶段不调用模型。镜像或工具不可用会单独记录，不能计作解题 0 分。官方验证器的镜像和测试均不修改。

Debian/Ubuntu 优先保留原有软件源并执行 APT 签名校验，失败后再尝试 HTTPS。准备容器可以只读挂载主机的公共 CA 证书；需要现有代理时，使用 `AISHELL_BASELINE_PACKAGE_PROXY=http://host.docker.internal:代理端口`，只影响临时准备容器。不要关闭证书或软件包签名校验。若仅部分任务环境可用，可在恢复命令后加 `--allow-partial`：保留原选题及不可用项，先运行其余任务，不替换成容易的题。

正式运行使用 `runner/` 源码快照。批次期间不要根据新题结果修改求解策略或重跑挑选最好成绩；修正环境故障应保留原记录并注明重试。若开始根据这批题调试，后续评估需使用另一批新题。
