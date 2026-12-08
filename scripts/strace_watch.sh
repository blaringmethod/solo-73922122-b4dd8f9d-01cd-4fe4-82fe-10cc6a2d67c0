#!/usr/bin/env bash
# 用 strace 查看文件监视：对比“旧文件 inode 监视器（漏报）”与“目录监视（修复）”。
#
# 本机（有 strace + ptrace 权限）：
#   ./scripts/strace_watch.sh                 # 两种模式都跑，日志在 artifacts/strace/
#   ./scripts/strace_watch.sh --legacy        # 只复现漏报链路
#   ./scripts/strace_watch.sh --fixed         # 只看热修后的目录监视链路
#
# Docker Compose（在普通 Docker 主机上，已带 SYS_PTRACE + seccomp=unconfined）：
#   docker compose --profile strace run --rm strace
#
# 产物：
#   artifacts/strace/legacy.strace.log   旧监视器的 inotify_add_watch / rename / 事件
#   artifacts/strace/fixed.strace.log    目录监视器的 inotify_add_watch / MOVED_TO 事件
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUTDIR="${OUTDIR:-$ROOT/artifacts/strace}"
PYTHON_BIN="${PYTHON:-python3}"
STRACE_BIN="${STRACE:-strace}"
MODE="both"

while [ $# -gt 0 ]; do
  case "$1" in
    --outdir) OUTDIR="$2"; shift 2 ;;
    --legacy) MODE="legacy"; shift ;;
    --fixed) MODE="fixed"; shift ;;
    --both) MODE="both"; shift ;;
    -h|--help)
      grep '^#' "$0" | sed 's/^# \{0,1\}//' | head -30
      exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

mkdir -p "$OUTDIR"
export PYTHONIOENCODING=utf-8
export PYTHONUTF8=1

if ! command -v "$STRACE_BIN" >/dev/null 2>&1; then
  cat >&2 <<EOF
[strace] 未找到 strace（$STRACE_BIN）。
  Debian/Ubuntu: sudo apt-get update && sudo apt-get install -y strace
  或用 Compose 的 strace profile（镜像内已安装 strace 并授予 ptrace 权限）：
      docker compose --profile strace run --rm strace
EOF
  exit 127
fi

# Quick ptrace capability probe; a seccomp/cap restriction makes strace hang
# or fail (as in some locked-down sandboxes).
if ! timeout 10 "$STRACE_BIN" -f -qq -e trace=process -o /dev/null /bin/true >/dev/null 2>&1; then
  echo "[strace] ptrace 探测失败：当前环境可能禁止 ptrace（容器缺少 CAP_SYS_PTRACE 或 seccomp 限制）。" >&2
  echo "[strace] 请在普通主机运行，或使用：docker compose --profile strace run --rm strace" >&2
  exit 126
fi

TRACE_EVENTS="inotify_init1,inotify_add_watch,inotify_rm_watch,renameat2,rename,openat,close,read"

run_one() {
  local kind="$1"
  local log="$OUTDIR/${kind}.strace.log"
  local work="$OUTDIR/work-${kind}"
  rm -rf "$work"
  echo "======================================================================"
  echo "[strace] 模式=$kind 日志=$log"
  echo "[strace] 跟踪事件: $TRACE_EVENTS"
  echo "======================================================================"
  timeout 60 "$STRACE_BIN" -f -tt -s 256 -e trace="$TRACE_EVENTS" \
    -o "$log" \
    "$PYTHON_BIN" "$ROOT/scripts/strace_target.py" --mode "$kind" --workdir "$work"

  echo
  echo "[strace] $kind 关键系统调用摘录（完整日志：$log）："
  # shellcheck disable=SC2016
  grep -E 'inotify_add_watch|inotify_init1|renameat2|rename\(' "$log" \
    | grep -vE 'ENOENT.*(site-packages|python|lib)' \
    | tail -25 || true
  echo "----------------------------------------------------------------------"
  echo "[strace] $kind inotify 事件读取（read 返回的事件掩码）："
  grep -E 'read\([0-9]+, .*(IN_|\\x)' "$log" | tail -12 || true
  echo
}

case "$MODE" in
  legacy) run_one legacy ;;
  fixed)  run_one fixed ;;
  both)   run_one legacy; run_one fixed ;;
esac

echo "[strace] 完成。对比要点："
echo "  legacy: inotify_add_watch 指向 .../current.json（旧 inode）；replace 后出现"
echo "          IN_DELETE_SELF(0x400)/IN_IGNORED(0x8000)，且没有新的 add_watch。"
echo "  fixed : inotify_add_watch 指向目录 .../work-fixed；rename 后 read 到"
echo "          IN_MOVED_TO(0x80) name=\"current.json\"，随即 openat 读取新文件。"
