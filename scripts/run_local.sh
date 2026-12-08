#!/usr/bin/env bash
# 本地直接启动值班 API（不走 Docker）。默认 WATCHER_MODE=legacy，完整保留
# “替换后停印漏报”的基线行为；热修通过 API 完成。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONIOENCODING=utf-8
export PYTHONUTF8=1
export REPORT_FILE="${REPORT_FILE:-$ROOT/data/reports/current.json}"
export WATCHER_MODE="${WATCHER_MODE:-legacy}"
export ALLOW_ADMIN_RESET="${ALLOW_ADMIN_RESET:-1}"
export API_PORT="${API_PORT:-8000}"
mkdir -p "$(dirname "$REPORT_FILE")" artifacts

PYTHON_BIN="${PYTHON:-python3}"
if ! "$PYTHON_BIN" -c "import fastapi, uvicorn" >/dev/null 2>&1; then
  echo "当前 $PYTHON_BIN 缺少 fastapi/uvicorn。请先安装：" >&2
  echo "  $PYTHON_BIN -m pip install -r requirements.txt" >&2
  echo "或直接使用 Docker Compose：docker compose up -d --build api" >&2
  exit 127
fi

# Seed the formal file with report #1 (pass) so the legacy watcher has an
# existing inode to watch at startup — mirroring the deployed baseline.
if [ ! -f "$REPORT_FILE" ]; then
  "$PYTHON_BIN" -m prepress.publish --file "$REPORT_FILE" --count 1 --verdict pass \
    --summary "本地启动初始化：首份放行报告（基线监视器启动前已存在）"
fi

echo "启动值班 API：http://127.0.0.1:${API_PORT}  (REPORT_FILE=$REPORT_FILE, WATCHER_MODE=$WATCHER_MODE)"
exec "$PYTHON_BIN" -m uvicorn prepress.api:app --host 0.0.0.0 --port "$API_PORT"
