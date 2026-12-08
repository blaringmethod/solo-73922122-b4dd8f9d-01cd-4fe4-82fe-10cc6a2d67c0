#!/usr/bin/env bash
# 值班 API 交互式演示（curl 驱动）：
#   1. 查看服务与基线监视器（legacy，存在替换漏报缺陷）
#   2. 发布一份停印报告替换同一正式文件 -> 旧监视器漏报（API 查不到）
#   3. 通过 API 在原进程热修 -> 漏报报告经对账补回
#   4. 演示“凭报告号签收”：迟到的旧号签收不能确认新告警
#   5. 演示两路查询（集合 / 按号点查）
#
# 前置：先启动栈（二选一）：
#   docker compose up -d --build api
#   或 ./scripts/run_local.sh
#
# 用法：
#   ./scripts/demo_api.sh [BASE_URL]
# 环境变量：BASE_URL（默认 http://127.0.0.1:8000）、REPORT_FILE（默认仓库 data/reports/current.json）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE="${1:-${BASE_URL:-http://127.0.0.1:8000}}"
REPORT_FILE="${REPORT_FILE:-$ROOT/data/reports/current.json}"
PYTHON_BIN="${PYTHON:-python3}"

if command -v jq >/dev/null 2>&1; then
  PP="jq ."
else
  PP="$PYTHON_BIN -m json.tool"
fi

json_seq() { "$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["seq"])' "$1"; }
json_watch_mode() {
  "$PYTHON_BIN" -c 'import json,sys
try:
    d=json.load(sys.stdin)
    print(((d.get("watcher") or {}).get("active") or {}).get("mode") or "?")
except Exception:
    print("?")'
}

step() { printf '\n\033[1;36m==== %s ====\033[0m\n' "$*"; }
show() { echo "\$ curl -sS $*"; curl -sS "$@" | eval "$PP"; echo; }

step "0. 等待 API 就绪：$BASE"
for i in $(seq 1 60); do
  if "$PYTHON_BIN" -c "import urllib.request; urllib.request.urlopen('$BASE/health', timeout=2)" >/dev/null 2>&1; then
    echo "API ready"; break
  fi
  sleep 0.5
  [ "$i" = 60 ] && { echo "API 未就绪：$BASE/health"; exit 1; }
done

step "1. 服务元信息与值班状态（初始 watcher 应为 legacy）"
show "$BASE/"
show "$BASE/health"
show "$BASE/api/admin/status"

WATCH_MODE="$(curl -sS "$BASE/api/admin/status" | json_watch_mode)"
if [ "$WATCH_MODE" != "legacy" ]; then
  echo "⚠️  当前活动监视器模式=$WATCH_MODE（不是基线 legacy）。漏报复现步骤可能直接查到报告；"
  echo "   如需完整复现，请用默认 WATCHER_MODE=legacy 全新启动（docker compose down 后重新 up，或重跑 run_local.sh）。"
fi

mkdir -p "$(dirname "$REPORT_FILE")"
if [ ! -f "$REPORT_FILE" ]; then
  echo "正式文件不存在，先发布 #1 放行种子报告：$REPORT_FILE"
  "$PYTHON_BIN" "$ROOT/scripts/publish_sequence.py" --file "$REPORT_FILE" --count 1 --verdict pass
fi

step "2. 复现：发布 1 份停印报告，原子替换同一个正式文件"
"$PYTHON_BIN" "$ROOT/scripts/publish_sequence.py" --file "$REPORT_FILE" --count 1 --verdict stop
STOP_SEQ="$(json_seq "$REPORT_FILE")"
echo "本次停印报告号 = $STOP_SEQ；等待 1s 让旧监视器事件排空..."
sleep 1

echo "\$ curl /api/reports/$STOP_SEQ（旧监视器漏报时应为 404 report_not_found）"
curl -sS -w '\nHTTP_STATUS=%{http_code}\n' "$BASE/api/reports/$STOP_SEQ" || true
echo
echo "\$ curl /api/alerts/$STOP_SEQ（漏报则无停印告警，404）"
curl -sS -w '\nHTTP_STATUS=%{http_code}\n' "$BASE/api/alerts/$STOP_SEQ" || true
echo
echo "旧监视器最近事件（应能看到 BUG: ... IN_DELETE_SELF/IGNORED ...）："
curl -sS "$BASE/api/admin/status" | jq '.watcher.active.last_events[-6:]' || true

step "3. 值班员通过 API 在原进程热修（不重启）"
show -X POST "$BASE/api/admin/hotfix" \
  -H 'Content-Type: application/json' \
  -d '{"strategy":"dir-watch","operator":"demo-oncall","reason":"demo: 替换正式文件后停印漏报，热修目录监视"}'
sleep 0.5
echo "热修后对账补回漏报的 #$STOP_SEQ："
curl -sS -w '\nHTTP_STATUS=%{http_code}\n' "$BASE/api/reports/$STOP_SEQ" | eval "$PP" || true
echo

step "4. 签收语义：再发 3 份（放行、停印、停印），验证迟到签收不确认新告警"
"$PYTHON_BIN" "$ROOT/scripts/publish_sequence.py" --file "$REPORT_FILE" --count 3 \
  --pattern pass,stop,stop --interval 0.2
LAST_SEQ="$(json_seq "$REPORT_FILE")"
PASS_SEQ=$((LAST_SEQ - 2)); OLD_STOP=$((LAST_SEQ - 1)); NEW_STOP=$LAST_SEQ
echo "放行=#$PASS_SEQ  旧停印=#$OLD_STOP  最新停印=#$NEW_STOP"

echo "\$ 迟到签收旧停印 #$OLD_STOP（此时更新的 #$NEW_STOP 已存在）"
show -X POST "$BASE/api/alerts/$OLD_STOP/ack" -H 'Content-Type: application/json' \
  -d '{"operator":"late-clerk","note":"网络延迟，补签旧报告"}'
echo "\$ 查询最新告警 #$NEW_STOP —— 必须仍是 open（旧号签收不得确认新告警）"
show "$BASE/api/alerts/$NEW_STOP"
echo "\$ 对放行报告 #$PASS_SEQ 签收 —— 必须 404 且不影响任何告警"
curl -sS -w '\nHTTP_STATUS=%{http_code}\n' -X POST "$BASE/api/alerts/$PASS_SEQ/ack" \
  -H 'Content-Type: application/json' -d '{"operator":"x"}' || true
echo
echo "\$ 对不存在的报告号 #999999 签收 —— 404"
curl -sS -w '\nHTTP_STATUS=%{http_code}\n' -X POST "$BASE/api/alerts/999999/ack" \
  -H 'Content-Type: application/json' -d '{"operator":"x"}' || true
echo
echo "\$ 正常签收最新停印 #$NEW_STOP"
show -X POST "$BASE/api/alerts/$NEW_STOP/ack" -H 'Content-Type: application/json' \
  -d '{"operator":"demo-oncall","note":"已核对印前报告"}'

step "5. 两路查询照常：集合查询 /api/reports 与按号点查 /api/reports/$LAST_SEQ"
show "$BASE/api/reports?limit=100"
show "$BASE/api/reports/$LAST_SEQ"
show "$BASE/api/alerts"

step "6. 热切换语义：成功响应给出实际收报模式（active_mode）"
echo "切到 poll："
show -X POST "$BASE/api/admin/hotfix" \
  -H 'Content-Type: application/json' \
  -d '{"strategy":"poll","operator":"demo-oncall","reason":"demo: 展示 active_mode/switched/degraded 字段"}'
echo "切回 dir-watch："
show -X POST "$BASE/api/admin/hotfix" \
  -H 'Content-Type: application/json' \
  -d '{"strategy":"dir-watch","operator":"demo-oncall","reason":"demo: 切回目录监视"}'
echo "热修历史（注意 outcome/requested_strategy 字段）："
curl -sS "$BASE/api/admin/status" | jq '.watcher.last_hotfix, .watcher.generation' || true

if [ "${DEMO_INJECT_FAULT:-0}" = "1" ]; then
  # 仅对“与 API 同用户、非 root 容器”的部署有效：root 会绕过目录权限位。
  REPORTS_DIR="$(dirname "$REPORT_FILE")"
  step "7. 故障注入：目录禁止列出（chmod 0333），从 poll 切 dir-watch -> 降级保留 poll、代次不变"
  echo "先切到 poll（值班员起点）："
  curl -sS -X POST "$BASE/api/admin/hotfix" -H 'Content-Type: application/json' \
    -d '{"strategy":"poll","operator":"demo-oncall","reason":"demo: 故障注入前切到 poll"}' \
    | jq '{switched, active_mode, generation}'
  GEN_BEFORE="$(curl -sS "$BASE/health" | jq '.hotfix_generation')"
  chmod 0333 "$REPORTS_DIR"
  show -X POST "$BASE/api/admin/hotfix" \
    -H 'Content-Type: application/json' \
    -d '{"strategy":"dir-watch","operator":"demo-oncall","reason":"demo: 目录不可列出故障注入"}'
  echo "↑ 期望：switched=false degraded=true active_mode=poll，degraded_reason 说明 EACCES，"
  echo "   generation 保持 $GEN_BEFORE 不变（保留原 poll 监视）"
  echo "故障期间 poll 仍按路径收报：发布 1 份停印报告..."
  "$PYTHON_BIN" "$ROOT/scripts/publish_sequence.py" --file "$REPORT_FILE" --count 1 --verdict stop
  FAULT_SEQ="$(json_seq "$REPORT_FILE")"
  sleep 0.3
  curl -sS -w '\nHTTP_STATUS=%{http_code}\n' "$BASE/api/reports/$FAULT_SEQ" || true
  echo
  step "8. 故障解除（chmod 0755）后重试 -> 成功切到 dir-watch"
  chmod 0755 "$REPORTS_DIR"
  show -X POST "$BASE/api/admin/hotfix" \
    -H 'Content-Type: application/json' \
    -d '{"strategy":"dir-watch","operator":"demo-oncall","reason":"demo: 故障解除后重试"}'
  echo "完整的 20 次连试 + /proc 泄漏核对见：python3 scripts/reproduce_switch_faults.py"
fi

cat <<EOF

演示完成。接下来运行验收（24 份停印 × 200ms，期间切换+重试，报告+告警逐份可查，P95 ≤ 120ms）：
  # 对已启动的 Compose 栈：
  python3 scripts/verify_e2e.py --base-url $BASE --report-file "$REPORT_FILE"
  # 或一条命令完成本地起栈+全场景：
  ./scripts/verify_e2e.sh local
  # 热切换两种故障的本地复现样例（fd>=1024 / 目录不可列出 + 20 次连试零泄漏）：
  python3 scripts/reproduce_switch_faults.py
EOF
