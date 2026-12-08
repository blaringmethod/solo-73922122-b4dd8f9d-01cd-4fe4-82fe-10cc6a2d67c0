#!/usr/bin/env bash
# 端到端验收入口。
#
#   ./scripts/verify_e2e.sh local     用当前 PYTHON（默认 python3）自起 uvicorn 跑全场景
#                                     （该解释器需已 pip install -r requirements.txt）
#   ./scripts/verify_e2e.sh compose   先 docker compose 启动 api，再用宿主 python3
#                                     以 --base-url 对接（验收的是 Compose 栈）
#
# 也可以直接：python3 scripts/verify_e2e.py --base-url http://localhost:8000
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONIOENCODING=utf-8
export PYTHONUTF8=1

MODE="${1:-local}"
PYTHON_BIN="${PYTHON:-python3}"
BASE_URL="${BASE_URL:-http://127.0.0.1:${API_PORT:-8000}}"

case "$MODE" in
  local)
    echo "[verify] local spawn mode with $PYTHON_BIN"
    exec "$PYTHON_BIN" scripts/verify_e2e.py
    ;;
  compose)
    if ! command -v docker >/dev/null 2>&1; then
      echo "[verify] 未找到 docker；请用 local 模式或先安装 Docker" >&2
      exit 127
    fi
    echo "[verify] 启动 Docker Compose 栈（api）..."
    docker compose up -d --build api
    echo "[verify] 等待健康检查..."
    for i in $(seq 1 60); do
      if "$PYTHON_BIN" -c "import urllib.request; urllib.request.urlopen('$BASE_URL/health', timeout=2)" >/dev/null 2>&1; then
        echo "api healthy"; break
      fi
      sleep 1
      [ "$i" = 60 ] && { docker compose logs --tail=100 api; exit 1; }
    done
    exec "$PYTHON_BIN" scripts/verify_e2e.py --base-url "$BASE_URL" \
      --report-file "$ROOT/data/reports/current.json"
    ;;
  *)
    echo "用法: $0 [local|compose]" >&2
    exit 2
    ;;
esac
