#!/bin/sh
project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1
exec "$project_dir/启动会话.command" "${1:-$project_dir/repo-demo}" --repository-session
