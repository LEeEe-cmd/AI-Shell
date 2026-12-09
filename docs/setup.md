# 安装与环境准备

## 获取源码

进入包含 README.md、ai-shell 和 aishell/ 的项目根目录。后续命令都在这里执行。

支持 macOS 和 Linux。日常功能需要 Python 3.9+，仅使用标准库。使用 Windows 时，可在 WSL 的 Linux 环境准备项目。

先检查现有环境：

```sh
python3 --version
git --version
```

已有 Python 3.9+ 时可以直接运行。若需要准备 Python 3.12 或运行 Harbor，先按 [uv 官方说明](https://docs.astral.sh/uv/getting-started/installation/) 安装 uv，再执行：

```sh
uv --version
uv python install 3.12
uv venv --python 3.12 .venv
source .venv/bin/activate
python3 --version
```

后续新开终端时可重新激活 .venv。日常功能无需安装额外 Python 包。

## 检查程序并填写配置

以下命令可在未配置模型密钥时运行：

```sh
./ai-shell --list-actions
python3 -m unittest discover -s tests -v
```

首次创建配置，已有配置会保留：

```sh
test -e config.local.json || cp config.example.json config.local.json
chmod 600 config.local.json
```

用编辑器打开 config.local.json，填写自己的 DeepSeek api_key。也支持 DEEPSEEK_API_KEY 环境变量，其优先级高于配置文件。配置模板中的文字需要替换为实际密钥。

```sh
./ai-shell --repository-session --config ./config.local.json --cwd "/你的仓库路径"
```

路径替换为实际存在的本地目录。输入问题后，按提示确认分享范围。正式模型请求会产生 API 用量。

## 文件修改的 Docker 测试

需要使用 /change --test 时，安装并启动 Docker Desktop，或在 Linux 安装 Docker Engine。安装方法见 [Docker 官方文档](https://docs.docker.com/get-started/get-docker/)。

```sh
docker info
docker pull python:3.12-slim
```

docker info 成功后，再使用会话中的测试选项。该镜像用于普通 Python 仓库测试。Terminal-Bench 的题目镜像由评测准备步骤管理。

## Terminal-Bench 评测

评测需要 uv/uvx、Docker、DeepSeek API 和固定版本题库。Harbor 自身由 uvx 准备在独立环境中：

```sh
uvx --python 3.12 --from harbor==0.28.0 harbor --version
```

预期为 0.28.0。首次使用会联网下载 Harbor 及其依赖。项目评测入口也固定此版本。

题库尚未下载时执行：

```sh
uvx --from harbor==0.28.0 harbor download terminal-bench/terminal-bench@5 \
  -o "$HOME/Downloads/terminal-bench-4.1.0"
```

导出的任务目录在上述目录的 terminal-bench/ 下。检查题库和准备官方镜像：

```sh
python3 -m evaluation.run_batch
python3 -m evaluation.run_batch --prepare --image-pull-timeout 240
```

默认会核对六道已登记任务的题面和版本。放在其他位置的题库可通过 --dataset-dir 指定。镜像下载失败会生成状态记录，可根据提示重试准备步骤。

正式运行两道任务：

```sh
python3 -m evaluation.run_batch --run --cached-only \
  --task mvcc-lsm-compaction --task embedding-drift-monitor --agent-seconds 1500
```

每道题的官方镜像包含自己的工具链和评分环境。下载和运行需要磁盘空间，实际规模取决于选题。Apple Silicon 使用题目要求的 linux/amd64 镜像，耗时会受架构转换影响。

结果默认写入 ~/Downloads/terminal-bench-results。查看终端打印的 batch-summary.json 路径。配置记录与比较口径见 [评测复现说明](evaluation.md)。

## 常见问题

| 情况 | 检查方法 |
| --- | --- |
| 找不到 python3 或版本过旧 | 用 uv 创建并激活 Python 3.12 环境 |
| 找不到 uvx | 按 uv 安装说明完成安装，并重新打开终端 |
| Docker 无法连接 | 启动 Docker，再运行 docker info |
| 题目版本不符 | 使用 @5 原始下载，核对 --dataset-dir，保留原始题面和 task.toml |
| 模型返回 401 / 402 | 在本地检查密钥或 API 余额 |
| 题目镜像缺失 | 重新执行 --prepare，查看 images.json 中的镜像状态 |

项目自动测试可在独立目录运行。GitHub 工作流执行这些测试和离线入口检查，实际平台结果以该次 Actions 记录为准。
