# 印前校验值班 API（FastAPI）— 替换漏报复现 · 原进程热修 · 签收语义 · 20×500ms 验收

印前校验程序每次发布都**原子替换同一个正式报告文件**（`data/reports/current.json`），
报告带**递增报告号**和 **放行（pass）/ 停印（stop）** 结论。本仓库交付：

- 一个 **FastAPI 值班 API**：两路报告查询、停印告警、凭报告号签收、原进程热修；
- 一个**本地样例**，稳定复现“原子替换后停印报告漏报”，并给出 **strace** 观察脚本；
- 热修在**原进程**内完成（蓝/绿监视器切换，不重启），热修窗口内落地的报告不丢、
  已显示报告号单调不回退；
- 签收严格按报告号：**迟到的旧号签收不能确认新告警**；
- 修复后 **20 份报告每 500 ms 一份，逐份可查，发布→可查 P95 ≈ 1.8 ms（阈值 150 ms）**；
- **Docker Compose** 一键启动，附本地复现与 curl API 演示、自动化验收脚本和 pytest。

> 实测结果见 [`docs/VERIFICATION.md`](docs/VERIFICATION.md)（30/30 验收检查通过、
> 14 个 pytest 用例通过、demo 全程 transcript 留存）。

---

## 1. 缺陷原理：为什么“替换后停印漏报”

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

## 2. 目录结构

```
.
├── Dockerfile                 # python:3.11-slim + strace/curl，入口先播种 #1 再启 uvicorn
├── docker-compose.yml         # api 服务 + strace profile 服务（SYS_PTRACE/seccomp=unconfined）
├── requirements.txt           # 运行时：fastapi + uvicorn
├── requirements-dev.txt       # 测试：pytest + httpx
├── Makefile                   # install/test/repro/strace/verify-local/verify-compose/demo/up
├── prepress/                  # 全部产品代码（仅依赖标准库 + fastapi/uvicorn）
│   ├── config.py              # 环境变量配置（REPORT_FILE / WATCHER_MODE / ...）
│   ├── models.py              # Report / StopAlert / HotfixRecord，Verdict(pass|stop, 放行|停印)
│   ├── store.py               # 线程安全存储：幂等入库、单调号、按号签收状态机
│   ├── publisher.py           # 印前发布器：递增编号 + 临时文件 + os.replace 同一正式文件
│   ├── publish.py             # 发布器 CLI（--count/--interval/--pattern/--metrics-out）
│   ├── inotify_ctypes.py      # inotify 的 ctypes 绑定（syscall 对 strace 可见）
│   ├── watchers.py            # LegacyInodeWatcher(缺陷) / DirectoryWatchWatcher(修复) / PollingWatcher
│   ├── hotfix.py              # 原进程蓝/绿切换热修管理器
│   ├── api.py                 # FastAPI 路由
│   └── main.py                # python -m prepress.main
├── scripts/
│   ├── reproduce_bug.py       # 【本地样例】复现漏报 + 同进程热修 + 修复后捕获（退出码 0=复现成功）
│   ├── strace_target.py       # strace 的确定性驱动（STAGE 标记 + 真实监视/发布）
│   ├── strace_watch.sh        # 用 strace 对比 legacy / fixed 两条监视链路，日志落 artifacts/strace/
│   ├── publish_sequence.py    # 发布器 CLI 的免安装包装
│   ├── verify_e2e.py          # 端到端验收：30 项检查 + 20×500ms + P95（可自起栈或对接 --base-url）
│   ├── verify_e2e.sh          # local | compose 两种入口
│   ├── demo_api.sh            # curl 全流程 API 演示（复现→热修→签收语义→两路查询）
│   └── run_local.sh           # 不用 Docker 的本地启动（自动播种 #1，默认 legacy）
├── docker/entrypoint.sh       # 容器入口：播种首份放行报告后 exec uvicorn
├── tests/                     # 14 个 pytest（存储语义/监视真实 inotify/API/子进程 E2E）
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
`GET /api/alerts/5`（更新的告警）仍为 `open` → 对放行号/幽灵号签收均 404。
本次实测 transcript：`artifacts/demo-run.txt`。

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
| POST | `/api/admin/hotfix` | **原进程热修**；body `{"strategy":"dir-watch\|poll","operator":"...","reason":"..."}` |
| GET | `/api/admin/audit` | 入库/告警/签收审计流 |
| POST | `/api/admin/reset` | 仅 `ALLOW_ADMIN_RESET=1` 时可用（演示/测试） |

关键语义示例：

```bash
# 热修（原进程，不重启）
curl -s -X POST localhost:8000/api/admin/hotfix \
  -H 'Content-Type: application/json' \
  -d '{"strategy":"dir-watch","operator":"值班员","reason":"替换漏报应急热修"}' | jq .

# 签收严格按报告号：签 #5 绝不会确认 #6
curl -s -X POST localhost:8000/api/alerts/5/ack -H 'Content-Type: application/json' \
  -d '{"operator":"oncall-zhang"}' | jq .
curl -s localhost:8000/api/alerts/6 | jq '.status'   # 仍为 "open"
```

---

## 6. 验收：修复后 20 份 × 500 ms，P95 ≤ 150 ms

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

验收脚本（`scripts/verify_e2e.py`）执行 30 项断言：

1. legacy 基线复现 #2 停印漏报（点查/告警 404 + inode 失效 BUG 事件）；
2. 第一次热修（22–26 ms）期间，4 路查询以 ~12 ms 间隔并发轰炸 3 s
   （约 690 次请求全部 200，零错误）；热修对账补回 #2；
3. 第二次热修与“延迟 30 ms 发布 #3”竞态，第二个并发查询窗口同样 ~690 次全 200，
   窗口内落地的 #3 最终可查且有 open 告警；
4. 签收状态机：旧号签收只确认旧告警、新告警保持 open；放行号/幽灵号签收 404；
   重复签收幂等；终态 open 集合精确；
5. 后台线程以 10 ms 采样 `/api/reports/latest`（约 1500 个样本），**无一次回退**；
6. 按固定 500 ms 网格发布 20 份（#7–#26，含 5 份停印），每份发布完成后立即轮询
   点查，记录“替换完成→首个成功查询”延迟；输出
   `artifacts/e2e/verification-report.json` 与 `burst-metrics.jsonl`。

**实测（20 样本）：min 1.23 ms / P50 1.40 ms / P95(线性) 1.78 ms /
P95(最近秩) 1.78 ms / max 1.81 ms，远优于 150 ms 阈值；20/20 首次轮询即查到。**

单独复现 20 份负载的发布器命令（不做延迟判定）：

```bash
python3 scripts/publish_sequence.py --count 20 --interval 0.5 \
  --pattern pass,pass,stop,pass,pass,pass,stop \
  --metrics-out artifacts/e2e/burst-publish.jsonl
```

---

## 7. 测试

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
# 14 passed：存储/签收语义、发布器原子替换与编号、三种监视器真实 inotify 行为、
# FastAPI TestClient 全流程、以及子进程运行 verify_e2e.py 的验收测试
```

---

## 8. 设计说明与边界

- **热修是进程内运行时行为**（题目明确要求“在原进程热修”）：端点通过
  `HotPatchManager` 先启动新监视器（装 watch + 对账）再停旧线程，共享同一
  `ReportStore` 与 FastAPI 进程，因此查询服务在切换期间不中断。重启后默认回到
  `WATCHER_MODE=legacy` 基线；如需“默认即修复”，设置 `WATCHER_MODE=dir-watch`。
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
