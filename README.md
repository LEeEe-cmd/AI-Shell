# AI-Shell

自然语言驱动的本地文件操作、仓库分析与代码修改工具。模型提出方案，Python 程序负责校验、执行、检查和保存。

## 使用说明

[安装与环境准备](docs/setup.md) 包含 Python、uv、Docker 和题库的准备步骤。

[完整使用说明](docs/usage.md) 包含会话、授权、仓库分析和文件修改命令。[评测复现说明](docs/evaluation.md) 说明固定版本、运行条件和结果记录。

新增 `--container IMAGE` 任务模式：在一次性离线容器中自动创建文件、修改代码和配置、运行程序并检查结果，目标镜像不要求 Python。确认整个任务后，输出自动反馈给模型。使用方式和临时文件生命周期见[容器任务模式](docs/usage.md#容器任务模式)。

## 快速启动

日常程序使用 Python 3.9+ 标准库，运行环境为 macOS / Linux。首次在项目根目录配置：

```sh
test -e config.local.json || cp config.example.json config.local.json
chmod 600 config.local.json
```

在编辑器中填写密钥，然后把下面的路径替换成需要操作的本地仓库：

```sh
./ai-shell --repository-session --config ./config.local.json --cwd "/你的仓库路径"
```

输入“这个项目是做什么的？”。按提示允许分享片段后，程序给出回答和本地核对的文件行号。

普通文件操作使用：

```sh
./ai-shell --session --config ./config.local.json --cwd "/你的工作目录"
```

可输入“列出当前目录里的文件”。更多示例见使用说明。设置 `"reasoning": true` 可为仓库修改启用低强度推理。

## 当前能力

| 入口 | 能力 | 确认方式 |
| --- | --- | --- |
| 普通会话 | 列目录、找文件、读文本、搜索、计行、新建和复制 | 操作字典、参数校验、执行回执 |
| 仓库会话 | 项目概览、实现定位、需求核查、静态调用追踪 | 文件片段和行号 |
| /edit、/change | 单文件和跨文件修改 | 差异预览、语法校验、保存前比对 |
| /change --plan --test | 规划修改并运行 Python 测试 | Docker 临时副本和用户确认 |
| Harbor 评测 | 自动发现、分阶段修复、公开检查和回归保护 | 官方独立评分 |

普通文件操作由项目自带的 Python 执行器完成。Harbor 通过独立入口自动编排修改，共用补丁和检查组件。

## 评测和项目测试

评测需要 Docker Desktop、uv/uvx、DeepSeek API 和原始题库，Harbor 固定为 0.28.0。数据默认在 ~/Downloads/terminal-bench-4.1.0/terminal-bench，可用 --dataset-dir 指定。

```sh
python3 -m evaluation.run_batch
python3 -m evaluation.run_batch --prepare
python3 -m evaluation.run_batch --run --cached-only --task mvcc-lsm-compaction --task embedding-drift-monitor --agent-seconds 1500
python3 -m unittest discover -s tests -v
./ai-shell --list-actions
```

第一行只核对本地题目。正式评测会调用模型 API。项目测试中的模型回复采用模拟，文件操作真实执行。

mini-SWE-agent、Terminus-2 与 AI-Shell 的小规模对比入口为 `python3 -m evaluation.run_baselines`。上游源码准备、固定条件和对比限制见[评测复现说明](docs/evaluation.md#开源-baseline-小规模对比)。该入口会实际调用 API，并顺序执行六次任务。

项目根目录的 `.github/workflows/tests.yml` 配置了 Ubuntu 24.04 / macOS、Python 3.9 / 3.12 的自动测试。Linux 环境固定为有 Python 3.9 安装包的 Ubuntu 24.04。推送、Pull Request 和手动运行可触发，执行项目测试与离线入口检查。平台测试结果以 GitHub Actions 实际记录为准。

## 目录与依赖

| 目录 | 内容 |
| --- | --- |
| aishell/ | 会话、模型接口、操作执行、仓库检索、修改和检查 |
| evaluation/ | Harbor 适配、自动修复循环、镜像和批次管理 |
| tests/ | 本项目测试及必要的固定测试样例 |
| docs/ | 使用说明 |

本地密钥、个人配置、详细评测产物和缓存由 .gitignore 排除。第三方 baseline 源码独立放在主项目目录之外，保留原许可证。本项目开源许可证待作者选择。
