#!/bin/sh
# Finder 双击入口；密钥仍从本项目已有配置读取，不写入启动脚本。
project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1
if [ ! -f "$project_dir/config.local.json" ]; then
    printf '请先按 README 配置项目中的 config.local.json。\n'
    exit 1
fi
cd "$project_dir" || exit 1
work_dir=${1:-"$project_dir/practice"}
session_mode=${2:-"--session"}
exec python3 -m aishell "$session_mode" --config "$project_dir/config.local.json" --cwd "$work_dir"
