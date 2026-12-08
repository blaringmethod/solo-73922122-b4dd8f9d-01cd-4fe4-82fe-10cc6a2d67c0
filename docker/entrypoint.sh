#!/usr/bin/env bash
# Container entrypoint: ensure the formal report file exists with a #1 放行
# seed BEFORE uvicorn starts, so the baseline legacy watcher has an existing
# inode to watch (mirrors the deployed prepress program already publishing).
set -euo pipefail

export PYTHONIOENCODING=utf-8
export PYTHONUTF8=1
REPORT_FILE="${REPORT_FILE:-/app/data/reports/current.json}"
export REPORT_FILE
mkdir -p "$(dirname "$REPORT_FILE")" /app/artifacts/strace

if [ ! -f "$REPORT_FILE" ]; then
  echo "[entrypoint] 正式文件不存在，播种 #1 放行报告：$REPORT_FILE"
  python -m prepress.publish --file "$REPORT_FILE" --count 1 --verdict pass \
    --summary "容器启动初始化：首份放行报告（基线监视器启动前已存在）"
fi

echo "[entrypoint] 启动 API: $*"
exec "$@"
