# 交付核对与实测报告

日期：2026-12-08（UTC）　工作区：`/workspace`（git 基线 `0088d5a`，初始空树归档，本交付为从零实现）

## 1. 测试环境（本会话实际可用条件）

| 项 | 实况 |
|---|---|
| OS | Debian GNU/Linux 12 (bookworm)，内核 7.0.0-44-generic |
| Python | 系统 `/usr/bin/python3` 3.11.2（无 pip/ensurepip）；另在 `/tmp/tooling/venv` 建 venv 安装 fastapi 0.165.2、uvicorn 0.56.0（standard）、httpx 0.29.0、pytest 9.2.0、pyyaml |
| Docker | **不可用**：无 `docker` 二进制、无 `/var/run/docker.sock`、无守护进程、无 root/sudo |
| strace/ptrace | 系统无 strace；下载 strace 6.1 及 libunwind 到 `/tmp/tooling` 解压可运行 `-V`，但本容器 seccomp=2 且 `CapEff=0`，最小 `PTRACE_TRACEME` 测试返回 `EPERM`；`kill(2)` 对子进程也返回 `EPERM`（`timeout` 无法回收被跟踪进程）。因此**真实 strace 抓包未能在本沙箱执行**；strace 脚本已做语法/守卫校验，目标驱动已直接运行并留存系统调用层面的事件证据 |
| 网络 | 可访问 PyPI / deb.debian.org |

所有关键场景均通过**真实 uvicorn + 真实 Linux inotify（ctypes 直接发 syscall）+
真实原子替换 + 真实 HTTP** 实测；Docker 路径与 `verify_e2e.py --base-url`
（`verify_e2e.sh compose` 实际调用的模式）使用同一套代码与同一个文件共享模型。

## 2. 完成项对照（题目要求 → 交付 → 证据）

| # | 要求 | 实现 | 实测 |
|---|---|---|---|
| 1 | 印前校验程序每次替换同一正式文件，报告带递增编号与放行/停印结论 | `prepress/publisher.py`：同目录临时文件 + `fsync` + `os.replace` 到 `current.json`；seq 严格递增、跨进程从文件续号；`Verdict.pass=放行 / stop=停印`，含 8 项写实印前检查 | pytest `test_publisher_seq_monotonic_and_replaces_same_inode_path` 通过：同路径 inode 每次变化、无临时文件残留、新实例续号 |
| 2 | FastAPI 值班 API | `prepress/api.py`，13 条路由（见 README 表），`/docs` 可用 | 在线 `openapi.json` 列出全部路由；TestClient + 真实 uvicorn 均验证 |
| 3 | 本地样例复现替换后停印漏报 | `scripts/reproduce_bug.py`（免第三方依赖） | **exit 0**：#2 停印后 store=`[1]`、告警 0、点查 404；事件日志抓到 `IN_DELETE_SELF(0x400)`+`IN_IGNORED(0x8000)` 的 BUG 决策。证据 `artifacts/repro/work/repro-result.json`、`artifacts/repro/run-final.txt` |
| 4 | 用 strace 查看文件监视 | `scripts/strace_watch.sh`（legacy/fixed/both，过滤 inotify/rename/read）+ `scripts/strace_target.py` + Compose `strace` profile（`SYS_PTRACE`+`seccomp=unconfined`，镜像内装 strace） | `bash -n` 通过；无 strace 时守卫 exit 127 并给出安装/Compose 指引（已实测）；目标驱动直接运行输出留存 `artifacts/strace/target-both.run.txt`（inode 49809626→49809637、`legacy-captured-2=False`、热修后 `reconcile-recovered-2=True`、`fixed-captured-3=True`）。真实 strace 日志待有 ptrace 权限的主机/Compose profile 生成 |
| 5 | API 在原进程热修；热修时落地报告查得到；报告号不回退 | `prepress/hotfix.py` 蓝/绿切换（先启新监视器：装目录 watch+对账，再停旧线程），`POST /api/admin/hotfix` | E2E：热修调用 22.5/25.5 ms 返回 gen=1/2；竞态窗口发布 #3 最终可查；对账补回漏报 #2；单调采样 1480→1499 个 `/latest` 样本 **0 回退** |
| 6 | 停印告警凭报告号签收；迟到签收不能确认新告警 | `store.ack(seq)` 严格键控；无该号告警即 404，无“回退最新告警”逻辑；重复签收幂等 | E2E 与 pytest 双重验证：#5 签收后 #6 仍 open；放行号 #4、幽灵 #999999 签收 404 且不影响 #3/#6；终态 open 集合精确 `[3]`；demo transcript 同样显示签 #4 后 `GET /alerts/5=open` |
| 7 | 热修期间两路查询照常成功 | 集合 `GET /api/reports` 与点查 `GET /api/reports/{seq}`（+latest/alerts）在独立线程高频并发 | 两次热修窗口各 3 s、约 12 ms 间隔、4 路径：**668/668 与 692/692 次请求全部 HTTP 200，errors=0**（两次独立 E2E 运行一致） |
| 8 | 修复后每 500 ms 一份共 20 份，每份可查，发布→可查 P95 ≤ 150 ms | `verify_e2e.py` 固定网格发布 + 2 ms 轮询点查；指标写 JSON/JSONL | **20/20 首次轮询即查到**；canonical 运行延迟 ms：min 1.229 / P50 1.400 / **P95 线性 1.781** / P95 最近秩 1.780 / max 1.809（阈值 150，余量约 84 倍）。见 `artifacts/e2e/verification-report.json`、`burst-metrics.jsonl`、`canonical-run.txt` |
| 9 | Docker Compose 启动 + 本地复现 + API 演示 | `Dockerfile`、`docker-compose.yml`（api + strace profile）、`scripts/demo_api.sh`、`scripts/run_local.sh`、`Makefile` | Compose YAML 经 PyYAML 解析、服务/端口/卷/健康检查/ptrace 配置齐全；Dockerfile 关键指令逐项核对；demo 对真实 uvicorn 运行 **exit 0**，transcript `artifacts/demo-run.txt`。Docker 实际 build/up 因本沙箱无 Docker 未执行（余项） |
| 10 | 交付前核对改动并实测关键场景，说明完成项/结果/余项 | 本文件 + README | `pytest` 14 passed；E2E 30/30；脚本语法/编译全过；git 工作区改动已逐文件核对 |

## 3. 实测命令与结果汇总

### 3.1 单元/集成测试

```
/tmp/tooling/venv/bin/python -m pytest -q
→ 14 passed in 22.74s
```

覆盖：`tests/test_store_ack.py`（4）、`tests/test_watchers.py`（5，含真实 inotify
漏报/热修恢复、20×50ms 目录监视、poll 兜底、切换竞态）、
`tests/test_api.py`（4，TestClient 全流程 + 策略校验 + reset 开关）、
`tests/test_e2e_script.py`（1，子进程运行 `verify_e2e.py` 并断言 30 项全过、P95≤150）。

### 3.2 端到端验收（canonical，自起 uvicorn spawn 模式）

命令：`/tmp/tooling/venv/bin/python scripts/verify_e2e.py`（exit 0）

```
验收检查：30/30 通过
20 份负载延迟(ms)：P50=1.4   P95=1.781   P95(nearest)=1.78   max=1.809（阈值 150）
```

关键计数（取自 `artifacts/e2e/verification-report.json`）：

- 复现：incident seq=2，点查最终 HTTP 404、告警 HTTP 404、BUG inode 事件 2 条；
- 热修 #1：HTTP 200，耗时 25.48 ms；soak 请求 692，状态计数 `{200: 692}`；
- 热修 #2 竞态：窗口内报告 mid_seq=3；soak 请求 692，`{200: 692}`；
- 单调采样：1499 个 latest 样本，violations=[]；
- 本轮发布 26 个报告号（#1–#26）集合查询 `missing=[]`；最终 `/health latest_seq=26`
  与发布器末号一致。

另一次对接后台 uvicorn（`--base-url http://127.0.0.1:8011`，即 Compose 验收路径）
运行同样 **30/30**：热修耗时 22.5 ms，soak 668/668 与 672/672 全 200，
P95=2.12 ms / max=2.38 ms。

### 3.3 本地复现样例

命令：`python3 scripts/reproduce_bug.py`（exit 0；系统 Python 3.11，`-I` 隔离模式亦可）

```
[4-miss] 旧监视器入库报告号=[1]；停印告警数=0；#2 未被捕获（漏报复现）
  mask=0x400 IN_DELETE_SELF => BUG: watched inode invalidated by atomic replace ...
  mask=0x8000 IN_IGNORED     => BUG: ... no re-add_watch -> subsequent reports missed
[5-hotfix] generation=1 策略=dir-watch（无 fallback）
[6-reconcile] 补回漏报的 #2: True
[7-after-fix] #3 被目录监视实时捕获: True
✅ 已复现“替换后停印漏报”（#2）；原进程热修后漏报补回，新报告 #3 实时可查。
```

### 3.4 API 演示

命令：`REPORT_FILE=.../artifacts/demo-data/current.json ./scripts/demo_api.sh http://127.0.0.1:8012`
（exit 0，完整输出 `artifacts/demo-run.txt`）。关键观测：

- 初始 `/health`：`watcher_mode=legacy, latest_seq=1`；
- 发布 #2 停印后：`GET /api/reports/2 → 404 report_not_found（latest_seq=1）`，
  `GET /api/alerts/2 → 404 no_stop_alert_for_report_seq（latest_alert_seq=null）`；
- `POST /api/admin/hotfix` → `ok:true, strategy:dir-watch`，随后 `GET /api/reports/2`
  返回停印报告（含 4 项失败检查）；
- 三报告（#3 放行 / #4 停印 / #5 停印）后：`POST /alerts/4/ack` → acknowledged；
  `GET /alerts/5 → open`；`POST /alerts/3/ack`（放行号）→ 404 且
  `latest_alert_seq=5`；`POST /alerts/999999/ack` → 404；`POST /alerts/5/ack` → acked；
- 终态 `GET /api/alerts`：#2 open（事故补回告警，演示未签）、#4/#5 acknowledged，
  `open_count=1`；`GET /api/reports?limit=100 → count=5, latest_seq=5`。

### 3.5 静态/配置核对

- 全部 Python 模块与脚本 `py_compile` 通过；4 个 shell 脚本 `bash -n` 通过并已 `chmod +x`；
- `docker-compose.yml` YAML 解析通过：`api`（8000 端口、`./data` 与 `./artifacts`
  bind mount、curl healthcheck、`WATCHER_MODE` 默认 legacy）与 `strace`
  （profiles=`["strace"]`、`cap_add SYS_PTRACE`、`seccomp=unconfined`、
  命令运行 `scripts/strace_watch.sh --both --outdir /app/artifacts/strace`）；
- `Dockerfile` 基于 `python:3.11-slim-bookworm`，安装 `strace curl bash`，
  先装 requirements 再拷贝代码，入口 `docker/entrypoint.sh` 播种 #1 后
  `exec uvicorn prepress.api:app`。

## 4. 遗留事项 / 未在本会话实测的部分

1. **Docker Compose 实际构建与启动未执行**：本沙箱没有 docker 二进制与守护进程，
   也无 root。已用“同一应用代码 + 真实 uvicorn + `--base-url` 验收模式”覆盖
   Compose 验收脚本会执行的全部逻辑；在有 Docker 的主机上按 README 第 3、6 节执行
   `docker compose up -d --build api` 与 `./scripts/verify_e2e.sh compose` 即可。
   唯一未在容器内验证的是 bind mount 上 inotify 的传播（同一内核文件系统与 inode，
   机制上与本机后台服务+宿主发布器完全相同）与镜像内 apt/pip 构建网络。
2. **真实 strace 日志未在本沙箱生成**：容器 seccomp 禁止 ptrace（最小测试 EPERM），
   且沙箱禁止跨调用 `kill`（导致 `timeout` 无法回收挂起的 strace）。已交付可在
   普通主机或 `docker compose --profile strace run --rm strace`
   （已配置 SYS_PTRACE + seccomp=unconfined）直接产出
   `artifacts/strace/{legacy,fixed}.strace.log` 的脚本；监视行为本身已用
   ctypes inotify 事件流与 `strace_target.py` 运行输出证实。
3. **安全加固**：管理/签收接口当前无鉴权（题目定位为本地值班演练 API）；
   `/api/admin/reset` 已用 `ALLOW_ADMIN_RESET` 开关（Compose 演示默认开）。
   上生产需加认证授权、TLS、操作审计与速率限制。
4. **持久化范围**：报告历史为进程内存储，正式单文件只保留最新报告与递增编号
   （编号计数器从文件续接，重启不回退）。热修对账补回的是切换时文件中的最新
   报告（即事故 #2）；若需要全量历史归档，可后续在发布器侧增加 append-only
   归档或在 API 侧持久化 SQLite——本次按题目“同一个正式文件替换”的模型实现。
5. 本会话因沙箱 `kill(2)` 限制，验收自起的个别 uvicorn 子进程无法由脚本回收
   （脚本已把清理改为 best-effort，不影响退出码与结论）；在正常环境中
   `verify_e2e.py` 会正常 terminate 子进程。

## 5. 交付物清单（工作区新增）

- 代码：`prepress/`（10 个模块）、`tests/`（4 个文件 14 用例）
- 脚本：`scripts/`（7 个）、`docker/entrypoint.sh`、`Makefile`
- 部署：`Dockerfile`、`docker-compose.yml`、`requirements.txt`、
  `requirements-dev.txt`、`pytest.ini`、`.gitignore`
- 文档：`README.md`、`docs/VERIFICATION.md`
- 证据：`artifacts/e2e/verification-report.json`、`artifacts/e2e/burst-metrics.jsonl`、
  `artifacts/e2e/canonical-run.txt`、`artifacts/demo-run.txt`、
  `artifacts/repro/run-final.txt`、`artifacts/repro/work/repro-result.json`、
  `artifacts/strace/target-both.run.txt`
