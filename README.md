# 印前校验值班 API（FastAPI）— 替换漏报 + 热切换两故障 · 原进程修复 · 24×200ms 验收

印前校验程序每次发布都**原子替换同一个正式报告文件**（`data/reports/current.json`），
报告带**递增报告号**和 **放行（pass）/ 停印（stop）** 结论。本仓库交付：

- 一个 **FastAPI 值班 API**：两路报告查询、停印告警、凭报告号签收、原进程热修/热切换；
- 两个**本地样例**：复现“原子替换后停印漏报”（含 strace 观察脚本），以及复现
  **热切换两种故障**（inotify fd ≥ 1024 假成功 / 目录不可列出泄漏描述符）；
- 热修在**原进程**内完成（蓝/绿监视器切换，不重启）：切换窗口内落地的报告不丢、
  已显示报告号单调不回退；**成功响应给出能继续收报的实际模式，降级时说明原因；
  切换失败保留原可用监视、切换代次不变；故障解除后可重试成功**；
- 签收严格按报告号：**迟到的旧号签收不能确认新告警**；
- 修复后 **24 份停印报告每 200 ms 一份，期间发起切换和重试，每份报告及对应告警
  都按号查到，发布→两者可查 P95 ≈ 25 ms（阈值 120 ms）**；
- **Docker Compose** 一键启动，附本地复现与 curl API 演示、自动化验收脚本和 pytest。

> 实测结果见 [`docs/VERIFICATION.md`](docs/VERIFICATION.md)（41/41 验收检查通过、
> 21 个 pytest 用例通过、热切换样例 17/17、demo 全程 transcript 留存）。

---

## 1. 缺陷原理一：为什么“替换后停印漏报”

基线监视器 `prepress/watchers.py::LegacyInodeWatcher` 在启动时对**正式文件路径**
调用一次 `inotify_add_watch(path, ...)`。inotify 监视的是**当时的 inode**。

发布器的写法是：写同目录临时文件 `.current-*.tmp` → `fsync` →
`os.replace(tmp, current.json)`（原子替换）。替换后：

- 路径 `current.json` 指向**新 inode**；
- 旧 inode 的目录项被摘除，旧监视描述符收到 `IN_DELETE_SELF (0x400)` 与
  `IN_IGNORED (0x8000)`，内核自动移除该 watch；
- 旧循环只处理 `IN_MODIFY`，对这两个事件仅记录、**从不重新 `inotify_add_watch`**；
- 于是替换之后的所有报告（包括那份 **停印 #2**）对 API 都不可见 → 漏报、无告警。

真实事件序列（本仓库直接运行监视驱动抓到，见
`artifacts/strace/target-both.run.txt`）：

```
SEED seq=1 file=.../current.json inode=49809626
REPLACE seq=2 new_inode=49809637          # 同一路径，inode 已变
RESULT legacy-captured-2=False            # 旧监视器漏报
# 旧监视器事件：mask=0x400 IN_DELETE_SELF => BUG: watched inode invalidated ... no re-add_watch
#                mask=0x8000 IN_IGNORED
```

修复 `DirectoryWatchWatcher`：改为监视**父目录**的 `IN_MOVED_TO | IN_CREATE |
IN_CLOSE_WRITE` 并匹配目标文件名；启动时**先装目录 watch、再立即对账当前文件**
（消除切换间隙），另有 0.5 s 签名兜底对账；`PollingWatcher`
（`stat` 比较 `dev/ino/mtime/size`，25 ms）作为无 inotify 环境的兜底。

---

## 1b. 缺陷原理二：热切换的两种故障（本次修复重点）

值班员把监视从 `poll` 切到 `dir-watch` 时，原实现有两处缺陷：

**故障 A —— inotify 描述符 ≥ 1024 时“假成功”。** 新监视器的 inotify fd 编号达到
1024（`FD_SETSIZE`，繁忙 API 进程很常见）时，旧等待实现 `select.select()` 直接抛
`ValueError: filedescriptor out of range in select()`。切换接口已经返回成功，
监视线程却在第一次等待时死亡 —— 下一份停印报告和告警都查不到。

**故障 B —— 目录禁止列出时泄漏 inotify 描述符。** 目录去掉 r 位（保留 wx，
仍可按路径读报告）后，`inotify_add_watch` 失败（`EACCES`）。旧生命周期在
setup 失败路径上既不关闭已分配的 inotify fd、也不走 `teardown()` ——
每失败一次切换就泄漏一个 inotify 描述符（`/proc/<pid>/fd` 可见，
`max_user_instances` 有限，泄漏耗尽后连好监视也建不起来）。

修复（全部在原进程内完成）：

1. `Inotify.wait_readable` 改用 **`select.poll()`**（无 1024 上限）；dir-watch
   setup 对等待路径做**自检**，等待机制不可用时让切换**同步失败**而不是事后死线程；
2. 监视器生命周期**任何退出路径都执行 `teardown()`**，setup 内部失败也先释放
   inotify fd —— 失败切换**零泄漏**（本地样例连试 20 次后用 `/proc` 核对新增为 0）；
3. `HotPatchManager.apply` 在提交前对新监视器做**健康检查**：
   - 健康 → 蓝/绿切换，代次 +1；
   - 不健康 → 释放失败句柄，**保留原先可用的监视，切换代次不变**，响应给出
     **能继续收报的实际模式**（`active_mode`）与**降级原因**（`degraded_reason`）；
   - 故障解除（如恢复目录 r 位）后重试即可切到 `dir-watch`。

响应字段（`POST /api/admin/hotfix`）：

```jsonc
{
  "ok": true,
  "switched": false,              // 请求的策略是否已生效
  "degraded": true,               // 实际模式 != 请求策略
  "requested_strategy": "dir-watch",
  "active_mode": "poll",          // 实际继续收报的模式
  "degraded_reason": "dir-watch setup failed: InotifyError: [Errno 13] ... Permission denied",
  "generation": 3,                // 切换失败时保持不变
  "hotfix": { "outcome": "kept-previous", ... }
}
```

复现与验证：`python3 scripts/reproduce_switch_faults.py`（详见第 4b 节）。

---

## 2. 目录结构

```
.
├── Dockerfile                 # python:3.11-slim + strace/curl，入口先播种 #1 再启 uvicorn
├── docker-compose.yml         # api 服务 + strace profile 服务（SYS_PTRACE/seccomp=unconfined）
├── requirements.txt           # 运行时：fastapi + uvicorn
├── requirements-dev.txt       # 测试：pytest + httpx
├── Makefile                   # install/test/repro/repro-switch/strace/verify-*/demo/up
├── prepress/                  # 全部产品代码（仅依赖标准库 + fastapi/uvicorn）
│   ├── config.py              # 环境变量配置（REPORT_FILE / WATCHER_MODE / INOTIFY_WAIT_IMPL / ...）
│   ├── models.py              # Report / StopAlert / HotfixRecord（含 outcome），Verdict(pass|stop)
│   ├── store.py               # 线程安全存储：幂等入库、单调号、按号签收状态机
│   ├── publisher.py           # 印前发布器：递增编号 + 临时文件 + os.replace 同一正式文件
│   ├── publish.py             # 发布器 CLI（--count/--interval/--pattern/--metrics-out）
│   ├── inotify_ctypes.py      # inotify 的 ctypes 绑定；等待用 poll()（select 仅供复现旧故障）
│   ├── watchers.py            # LegacyInodeWatcher(缺陷) / DirectoryWatchWatcher(修复) / PollingWatcher
│   ├── hotfix.py              # 原进程蓝/绿热切换管理器（健康门控 + 失败保留原监视）
│   ├── api.py                 # FastAPI 路由
│   └── main.py                # python -m prepress.main
├── scripts/
│   ├── reproduce_bug.py           # 【本地样例1】替换漏报 + 同进程热修 + 修复后捕获
│   ├── reproduce_switch_faults.py # 【本地样例2】热切换两故障：fd>=1024 假成功 / 目录不可列出泄漏（20 次连试 + /proc 核对）
│   ├── strace_target.py       # strace 的确定性驱动（STAGE 标记 + 真实监视/发布）
│   ├── strace_watch.sh        # 用 strace 对比 legacy / fixed 两条监视链路，日志落 artifacts/strace/
│   ├── publish_sequence.py    # 发布器 CLI 的免安装包装
│   ├── verify_e2e.py          # 端到端验收：41 项检查 + 24×200ms 停印负载（切换+重试）+ P95≤120ms
│   ├── verify_e2e.sh          # local | compose 两种入口
│   ├── demo_api.sh            # curl 全流程 API 演示（复现→热修→签收→热切换语义→故障注入）
│   └── run_local.sh           # 不用 Docker 的本地启动（自动播种 #1，默认 legacy）
├── docker/entrypoint.sh       # 容器入口：播种首份放行报告后 exec uvicorn
├── tests/                     # 21 个 pytest（存储语义/监视真实 inotify/热切换故障/API/子进程 E2E）
├── docs/VERIFICATION.md       # 实测报告（命令、数字、证据、余项）
└── artifacts/                 # 运行证据（验收 JSON/JSONL、demo transcript、复现结果、strace 目标输出）
```

---

## 3. Docker Compose 启动（推荐）

```bash
# 构建并启动值班 API（默认 WATCHER_MODE=legacy，完整保留基线缺陷，等待热修）
docker compose up -d --build api

# 健康检查 / 交互式文档
curl -s http://127.0.0.1:8000/health | jq
open http://127.0.0.1:8000/docs        # FastAPI Swagger
```

- 宿主 `./data` 以 bind mount 挂到容器 `/app/data`，正式文件为
  `./data/reports/current.json`；宿主侧脚本可直接用系统 Python 发布，容器内
  inotify 经同一内核文件系统看到原子替换。
- 容器入口在正式文件不存在时先播种 **#1 放行**，保证 legacy 监视器启动时有 inode 可盯。
- 端口可用 `API_PORT=8080 docker compose up -d --build api` 改；
  想让服务启动即使用修复后的监视，设 `WATCHER_MODE=dir-watch`（或 `poll`）。
  `INOTIFY_WAIT_IMPL=select` 可强制历史 select 等待（仅复现 fd≥1024 故障用）。
- `ALLOW_ADMIN_RESET=1` 已在 compose 打开（仅演示/测试用的 `/api/admin/reset`）。

### 用 strace 查看文件监视（Compose  profile，已配 ptrace 权限）

```bash
docker compose build api
docker compose --profile strace run --rm strace
# 日志：./artifacts/strace/legacy.strace.log 与 fixed.strace.log
# 脚本同时打印 inotify_add_watch / renameat2 / IN_MOVED_TO 关键摘录
```

在普通 Linux 主机上也可直接：

```bash
sudo apt-get install -y strace
./scripts/strace_watch.sh --both          # 或 --legacy / --fixed
```

---

## 4. 本地复现“替换后停印漏报”（不需要 Docker / 依赖）

```bash
python3 scripts/reproduce_bug.py
# 可选：--workdir /tmp/my-repro
```

脚本用真实发布器 + 真实监视器在临时工作目录走完：#1 放行入库 →
#2 停印原子替换后**旧监视器漏报**（store 只有 `[1]`、无告警，事件日志含
`IN_DELETE_SELF/IN_IGNORED` 的 BUG 决策）→ 调用与 API 同一个 `HotPatchManager`
在**原进程**热修到 `dir-watch`（20–30 ms）→ 启动对账补回 #2 并生成停印告警 →
#3 停印被目录监视实时捕获。产物：`artifacts/repro/work/repro-result.json`。

strace 驱动（被 `strace_watch.sh` 调用，也可单独跑）：

```bash
python3 scripts/strace_target.py --mode both --workdir /tmp/strace-work
```

---

## 4b. 本地复现热切换两种故障（Linux，不需要 Docker / 依赖）

```bash
python3 scripts/reproduce_switch_faults.py
# 可选：--attempts 20 --workdir /tmp/sw
```

脚本在同一进程内依次演示（产物 `artifacts/switch-faults/switch-faults-result.json`）：

1. **A0 根因**：打开 ≥1024 个文件描述符后，`select.select()` 在新 inotify fd 上抛
   `ValueError: filedescriptor out of range in select()`，同一 fd 上 `poll()` 正常；
2. **A1 故障 A 历史症状**：用脚本内原样保留的修复前代码路径（select 等待 + 启动
   不自检）复现“setup 成功 → 接口报成功 → 循环第一次等待即死亡 → 停印报告漏报”；
3. **A2 修复层 1**：修复后的管理器 + 强制 select 等待（`INOTIFY_WAIT_IMPL=select`）——
   切换被健康门控拦下：降级保留 poll、说明原因、代次不变，poll 继续收报；
4. **A3 修复层 2**：默认 poll 等待下 fd≥1024 的 poll→dir-watch **真正切换成功**，
   停印报告经 `dir-inotify:IN_MOVED_TO` 实时捕获；
5. **B0 故障 B 历史症状**：`chmod 0333`（目录禁止列出、可按路径读报告）后用修复前
   生命周期演示每次失败切换泄漏 1 个 inotify 描述符（`/proc/self/fd` 实测 +3）；
6. **B1 修复**：目录不可列出时**连试 20 次**切换，全部降级保留 poll、代次不变；
   结束后用 `/proc` 核对**进程内新增 inotify 描述符为 0 个**；故障期间 poll 仍按
   路径收报；
7. **B2 故障解除**：`chmod 0755` 后重试，成功切到 `dir-watch` 并实时捕获停印报告。

退出码 0 表示两种故障均已复现且修复行为全部符合预期（实测 17/17 检查通过）。

---

## 5. API 演示

先启动栈（Docker 见上，或本地 `./scripts/run_local.sh`，需先
`python3 -m pip install -r requirements.txt`），然后：

```bash
./scripts/demo_api.sh                         # 默认 http://127.0.0.1:8000
# 或指定地址/正式文件：
REPORT_FILE=$PWD/data/reports/current.json ./scripts/demo_api.sh http://127.0.0.1:8000
```

演示脚本会逐步打印真实请求与响应：legacy 下 `GET /api/reports/2` 与
`/api/alerts/2` 均 **404**（漏报）→ `POST /api/admin/hotfix` 热修 →
`GET /api/reports/2` 恢复为停印报告 → 对旧停印 #4 迟到签收后，
`GET /api/alerts/5`（更新的告警）仍为 `open` → 对放行号/幽灵号签收均 404 →
热切换 `poll ↔ dir-watch` 展示 `active_mode/switched/degraded` 字段。
再设 `DEMO_INJECT_FAULT=1` 还会现场注入“目录禁止列出”故障：切换降级保留 poll、
代次不变，`chmod` 恢复后重试成功。本次实测 transcript：`artifacts/demo-run.txt`。

### 端点速览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` `/healthz` `/` | 存活/状态（监视模式、最新号、open 告警数、热修代数） |
| GET | `/api/reports` | **查询路径 A（集合）**，支持 `?verdict=pass\|stop&limit=&order=asc\|desc` |
| GET | `/api/reports/latest` | 最新报告（号单调） |
| GET | `/api/reports/{seq}` | **查询路径 B（按报告号点查）**，缺失 404 带 `latest_seq` |
| GET | `/api/alerts?status=open\|acknowledged` | 停印告警列表 |
| GET | `/api/alerts/{seq}` | 某报告号的停印告警（无则 404 `no_stop_alert_for_report_seq`） |
| POST | `/api/alerts/{seq}/ack` | **凭报告号签收**；body `{"operator":"...","note":"..."}`；重复签收幂等 |
| GET | `/api/admin/status` | 存储水位 + 当前监视器统计 + 最近 inotify 事件 + 热修历史 |
| POST | `/api/admin/hotfix` | **原进程热切换**；body `{"strategy":"dir-watch\|poll",...}`；响应给出实际收报模式 `active_mode`、是否生效 `switched`、降级原因 `degraded_reason`、代次 `generation` |
| GET | `/api/admin/audit` | 入库/告警/签收审计流 |
| POST | `/api/admin/reset` | 仅 `ALLOW_ADMIN_RESET=1` 时可用（演示/测试） |

关键语义示例：

```bash
# 热切换（原进程，不重启）；响应字段说明实际收报模式与降级原因
curl -s -X POST localhost:8000/api/admin/hotfix \
  -H 'Content-Type: application/json' \
  -d '{"strategy":"dir-watch","operator":"值班员","reason":"替换漏报应急热修"}' | jq .
# 目录不可列出时的降级响应：
#   {"ok":true,"switched":false,"degraded":true,"active_mode":"poll",
#    "degraded_reason":"dir-watch setup failed: InotifyError: [Errno 13] ... Permission denied",
#    "generation":3, ...}        # 代次不变，原 poll 监视继续收报

# 签收严格按报告号：签 #5 绝不会确认 #6
curl -s -X POST localhost:8000/api/alerts/5/ack -H 'Content-Type: application/json' \
  -d '{"operator":"oncall-zhang"}' | jq .
curl -s localhost:8000/api/alerts/6 | jq '.status'   # 仍为 "open"
```

---

## 6. 验收：24 份停印 × 200 ms + 切换/重试，P95 ≤ 120 ms

```bash
# 方式一：对接已启动的 Compose 栈（verify_e2e.sh compose 会自动 up + 等待健康）
./scripts/verify_e2e.sh compose

# 方式二：对接任意已运行 API（Compose 或 run_local），宿主 python3 即可（仅用标准库发布）
python3 scripts/verify_e2e.py --base-url http://127.0.0.1:8000 \
    --report-file "$PWD/data/reports/current.json"

# 方式三：脚本自起 uvicorn（需要该 Python 装了 fastapi/uvicorn），一条命令全场景
python3 scripts/verify_e2e.py
# 本仓库实测使用隔离 venv：/tmp/tooling/venv/bin/python scripts/verify_e2e.py
```

验收脚本（`scripts/verify_e2e.py`）执行 41 项断言：

1. legacy 基线复现 #2 停印漏报（点查/告警 404 + inode 失效 BUG 事件）；
2. 第一次热修（22–26 ms）期间，4 路查询以 ~12 ms 间隔并发轰炸 3 s
   （约 690 次请求全部 200，零错误）；热修对账补回 #2；
3. 第二次热修与“延迟 30 ms 发布 #3”竞态，第二个并发查询窗口同样 ~690 次全 200，
   窗口内落地的 #3 最终可查且有 open 告警；
4. 签收状态机：旧号签收只确认旧告警、新告警保持 open；放行号/幽灵号签收 404；
   重复签收幂等；终态 open 集合精确；
5. 后台线程以 10 ms 采样 `/api/reports/latest`（约 1100 个样本），**无一次回退**；
6. **热切换负载**：先切到 poll，再按固定 200 ms 网格发布 **24 份停印报告**；
   发到第 8 份时发起 poll→dir-watch 切换（自起栈模式注入“目录禁止列出”故障，
   响应须**降级保留 poll、代次不变**），发到第 16 份时解除故障并重试（须成功、
   代次 +1）；每份报告发布后立即轮询点查 **报告与对应告警**，记录
   “替换完成→两者可查”延迟；输出 `artifacts/e2e/verification-report.json` 与
   `burst-metrics.jsonl`；
7. **泄漏核对**（自起栈模式）：目录不可列出时经 API 连试 20 次切换，全部降级、
   代次不变，并用 `/proc/<pid>/fd` 核对服务进程**新增 inotify 描述符为 0 个**；
   故障解除后重试成功，新停印报告经 inotify 实时捕获。

**实测（24 样本）：min 2.65 ms / P50 7.19 ms / P95(线性) 27.43 ms /
P95(最近秩) 27.74 ms / max 105.05 ms，远优于 120 ms 阈值；24/24 报告+告警
首次轮询即查到，20 次失败切换零泄漏。**

单独复现 24 份停印负载的发布器命令（不做延迟判定）：

```bash
python3 scripts/publish_sequence.py --count 24 --interval 0.2 --verdict stop \
  --metrics-out artifacts/e2e/burst-publish.jsonl
```

---

## 7. 测试

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
# 21 passed：存储/签收语义、发布器原子替换与编号、三种监视器真实 inotify 行为、
# 热切换两故障（fd>=1024 等待、20 次失败切换零泄漏、降级响应字段、故障解除重试）、
# FastAPI TestClient 全流程、以及子进程运行 verify_e2e.py 的验收测试
```

---

## 8. 设计说明与边界

- **热修/热切换是进程内运行时行为**（题目明确要求“在原进程热修”）：端点通过
  `HotPatchManager` 先启动新监视器（装 watch + 自检 + 对账）并**健康检查**，
  通过后才停旧线程，共享同一 `ReportStore` 与 FastAPI 进程，因此查询服务在切换
  期间不中断。重启后默认回到 `WATCHER_MODE=legacy` 基线；如需“默认即修复”，
  设置 `WATCHER_MODE=dir-watch`。
- **切换失败语义**：新监视器不健康（目录不可列出 `EACCES`、等待路径不可用等）时，
  失败句柄被释放（inotify fd 零泄漏），**原可用监视保留、切换代次不变**，响应
  `switched=false, degraded=true, active_mode=<原模式>, degraded_reason=<原因>`；
  仅当没有任何可用旧监视时才降级到 `poll`（`outcome=fallback-poll`）。
  故障解除后重试同一接口即可切到 `dir-watch`。
- **inotify 等待实现**：默认 `poll()`（修复版，无 fd 编号上限）；环境变量
  `INOTIFY_WAIT_IMPL=select` 仅用于在本地样例中复现 fd≥1024 的历史故障。
- **编号单调**：发布器编号从正式文件当前 `seq+1` 续接（跨进程/重启不回退）；
  存储以 `max(seq)` 为 latest，重复读取按 seq 幂等去重。
- **签收严格按报告号**：`ack(seq)` 只操作 `_alerts[seq]`；该号无停印告警即 404，
  不存在“签收最新告警”的回退逻辑，从根本上保证迟到签收不能确认新告警。
- **存储为进程内内存**：正式文件永远只含最新一份；历史报告由运行中的 API 累积。
  热修对账只补当前文件中的最新报告（本场景即被漏的 #2），更早被替换掉的历史
  报告不在单文件模型内——这正是漏报事故本身的代价，演示与测试均如实呈现。
- 管理端点无鉴权，定位为本地值班/演练环境；生产化需加认证、TLS 与审计。

## 9. 实测结论与余项

完成项、实测数字、环境限制（本沙箱无 Docker 守护进程、seccomp 禁止 ptrace/
跨调用 kill，故 `docker compose` 与真实 `strace` 未能在本会话内执行）详见
[`docs/VERIFICATION.md`](docs/VERIFICATION.md)。在具备 Docker 的主机上执行
第 3、6 节命令即可复现全部结果。
