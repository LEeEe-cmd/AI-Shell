# 评测配置与版本记录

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
