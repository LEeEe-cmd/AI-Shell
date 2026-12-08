# AI-Shell

自然语言驱动的本地文件操作、仓库分析与代码修改工具。模型提出方案，Python 程序负责校验、执行、检查和保存。

## 使用说明

[完整使用说明](docs/usage.md) 包含会话、授权、仓库分析、文件修改和评测命令。

## 快速启动

日常程序使用 Python 3.9+ 标准库，运行环境为 macOS / Linux。首次在项目根目录配置：

```sh
cp config.example.json config.local.json
chmod 600 config.local.json
```

在编辑器中填写密钥，然后启动自带仓库示例：

```sh
./ai-shell --repository-session --config ./config.local.json --cwd ./repo-demo
```

输入“这个项目是做什么的，哪里负责汇总订单金额？”。按提示允许分享片段后，程序给出回答和本地核对的文件行号。macOS 也可双击“启动仓库演示.command”。

普通文件操作使用：

```sh
./ai-shell --session --config ./config.local.json --cwd ./practice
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

第一行只核对本地题目。正式评测会调用模型 API。已有 136 项项目测试，模型回复在这些测试中模拟，文件操作真实执行。

## 目录与依赖

| 目录 | 内容 |
| --- | --- |
| aishell/ | 会话、模型接口、操作执行、仓库检索、修改和检查 |
| evaluation/ | Harbor 适配、自动修复循环、镜像和批次管理 |
| tests/ | 本项目测试 |
| repo-demo/、practice/、demo/ | 自带演示材料 |
| examples/ | Python 调用示例 |
| docs/ | 使用说明、架构、展示页面和脱敏开发记录 |
| baselines/ | 本地下载的第三方源码，由 Git 忽略 |

本地密钥、个人配置、下载的第三方仓库、详细评测产物和缓存由 .gitignore 排除。第三方代码保留其原许可证与来源。本项目开源许可证待作者选择。
