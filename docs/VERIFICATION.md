# 交付核对与实测报告（热切换两故障修复）

日期：2026-12-08（UTC）　工作区：`/workspace`

本次任务：修复值班员从 `poll` 切到 `dir-watch` 时的两种热切换故障，全部在**原进程**
内完成，并按要求完成 24×200ms 停印负载验收、20 次失败切换零泄漏核对、Docker
Compose 启动演示与交付前核对。

## 1. 测试环境（本会话实际可用条件）

| 项 | 实况 |
|---|---|
| OS | Debian GNU/Linux 12 (bookworm)，内核 7.0.0-44-generic，uid=1000（node，非 root） |
| Python | 系统 `/usr/bin/python3` 3.11.2（无 pip/ensurepip）；另在 `/tmp/tooling/venv` 建 venv 安装 fastapi 0.165.2、uvicorn 0.56.0、httpx 0.29.0、pytest 9.2.0 |
| Docker | **不可用**：无 `docker`/`podman` 二进制、无 `/var/run/docker.sock`、无守护进程 |
| strace/ptrace | 沙箱 seccomp 禁止 ptrace；`kill(2)` 对子进程返回 EPERM（验收自起的个别 uvicorn 由运行环境回收，不影响结论） |
| 内核参数 | `fs.inotify.max_user_instances=128`（泄漏 20 个已占 16%，故障真实可感）、fd 软限 2^31（可开 >1024 fd 施压） |

所有关键场景均通过**真实 uvicorn + 真实 Linux inotify（ctypes 直接发 syscall）+
真实原子替换 + 真实 HTTP + 真实 chmod 故障注入 + /proc 核对**实测。

## 2. 故障原理与修复对照

### 故障 A：inotify fd ≥ 1024 时切换“假成功”

- **根因**：旧 `Inotify.wait_readable` 用 `select.select()`；fd ≥ `FD_SETSIZE`(1024)
  时抛 `ValueError: filedescriptor out of range in select()`。切换接口已返回成功，
  监视线程才在第一次等待时死亡 → 下一份停印报告/告警查不到。
- **修复**：`wait_readable` 改用 `select.poll()`（无 fd 编号上限）；dir-watch setup
  增加等待路径自检（`self_test()`），等待不可用让切换**同步失败**；
  `HotPatchManager.apply` 提交前做健康检查（setup_error/fatal/线程存活），
  不健康的新监视器**不会被提交**。

### 故障 B：目录禁止列出时泄漏 inotify 描述符

- **根因**：目录去 r 位（`chmod 0333`，仍可按路径读报告）后 `inotify_add_watch`
  失败（`EACCES`）；旧生命周期 setup 失败路径既不关闭已分配的 inotify fd，
  也不执行 `teardown()` → 每次失败切换泄漏 1 个 inotify 描述符。
- **修复**：`BaseWatcher.run` 任何退出路径都走 `teardown()`；setup 内部失败先释放
  fd 再抛出；`Inotify.close` 幂等（防误关复用 fd）。管理器失败路径保留原可用监视、
  **切换代次不变**，响应给出实际收报模式与降级原因；故障解除后重试成功。

### 切换响应语义（`POST /api/admin/hotfix`）

| 情形 | switched | degraded | active_mode | generation |
|---|---|---|---|---|
| 请求策略健康 | true | false | 请求的策略 | +1 |
| 请求失败、旧监视可用 | false | true | 原模式（继续收报） | **不变** |
| 请求失败、无旧监视 | false | true | poll（兜底） | +1 |

## 3. 完成项对照（题目要求 → 交付 → 实测）

| # | 要求 | 实现 | 实测 |
|---|---|---|---|
| 1 | fd≥1024 时接口假成功、停印漏报 —— 修复 | `inotify_ctypes.py` poll() 等待 + setup 自检；`hotfix.py` 健康门控 | 样例 A0–A3：select 抛错/poll 正常；旧路径“成功但漏报”复现；修复后 fd=1031 切换成功并实时捕获。pytest 3 用例 |
| 2 | 目录不可列出反复切换泄漏 inotify fd —— 修复 | `watchers.py` 生命周期 finally-teardown + setup 失败即释放 | 样例 B0：旧路径 3 次泄漏 3 个（/proc 实测）；修复后 20 次连试**新增 0 个**。pytest 2 用例 |
| 3 | 原进程修好热切换；成功响应给实际模式、降级说明原因 | `SwitchOutcome` + API 响应 `active_mode/switched/degraded/degraded_reason` | E2E 负载中第一次切换响应：`switched=false, active_mode=poll, degraded_reason=EACCES...`；demo transcript 第 7 步同 |
| 4 | 切换失败保留原可用监视、代次不变 | `kept-previous` 结果：不停旧线程、不加代次 | E2E：20 次尝试 generation 恒为 5；样例 B1 gen 2→2；pytest 断言逐次核对 |
| 5 | 故障解除后能切到 dir-watch | 重试同一接口 | 样例 B2 与 E2E phase4b：`chmod 0755` 后 `switched=true, active_mode=dir-watch`，新停印经 `dir-inotify:IN_MOVED_TO` 捕获 |
| 6 | 200ms × 24 份停印，期间切换+重试；每份报告及告警按号查到；P95 ≤ 120ms | `verify_e2e.py` phase4：预置 poll → 第 8 份后故障注入+切换 → 第 16 份后解除+重试；逐份轮询 `/api/reports/{n}` 与 `/api/alerts/{n}` | **41/41 通过**；24/24 报告+告警可查；P95(线性)=**27.43ms**、P95(最近秩)=27.74ms、P50=7.19ms、max=105.05ms |
| 7 | Linux 本地样例复现两种故障 | `scripts/reproduce_switch_faults.py`（修复前代码路径脚本内原样保留） | **17/17 通过**，exit 0；证据 `artifacts/switch-faults/` |
| 8 | 目录不可列出连试 20 次，/proc 核对新增 inotify fd 为 0 | 样例 B1（`/proc/self/fd`）+ E2E phase4b（`/proc/<server-pid>/fd`） | 两处均 **0 个新增**；E2E 对服务进程实测 `new_inotify_fds=[]` |
| 9 | Docker Compose 启动并演示 API | `Dockerfile`/`docker-compose.yml`/`entrypoint.sh`（修复了 `--summary` 不被 publish CLI 接受的预存缺陷，否则入口播种失败） | 本沙箱无 Docker（余项 §5.1）；入口播种逻辑已按容器同命令本地实测通过；compose YAML/健康检查/env 静态核对通过；`demo_api.sh` 对真实 uvicorn 全程 exit 0 |
| 10 | 交付前核对改动并实测关键路径 | 本文件 + README；逐文件 diff 核对 | pytest **21 passed**；E2E **41/41**；样例 **17/17**；demo exit 0 |

## 4. 实测命令与结果

### 4.1 pytest（20 用例）

```
/tmp/tooling/venv/bin/python -m pytest -q
→ 21 passed in 18.17s
```

覆盖：`test_store_ack.py`（4）、`test_watchers.py`（5）、`test_api.py`（4）、
`test_switch_faults.py`（7：select/poll 等待、fd≥1024 端到端切换、坏等待被拒并保留
旧监视、setup 失败零泄漏、20 次失败切换零泄漏+代次不变+重试、无旧监视时兜底 poll、API 降级响应字段）、
`test_e2e_script.py`（1：子进程跑 `verify_e2e.py` 并断言 41 项全过、24×0.2s、
P95≤120、切换响应与零泄漏证据）。

### 4.2 端到端验收（canonical，自起 uvicorn）

命令：`/tmp/tooling/venv/bin/python scripts/verify_e2e.py`（exit 0；
transcript `artifacts/e2e/canonical-run.txt`，报告 `verification-report.json`）

```
验收检查：41/41 通过
24 份停印负载延迟(ms)：P50=7.192 P95=27.429 P95(nearest)=27.736 max=105.046（阈值 120）
```

关键计数：

- 复现：#2 停印漏报（404/404），BUG inode 事件 2 条；热修 #1 soak 628/628 全 200；
  热修 #2 竞态 soak 624/624 全 200；单调采样 1080 个 latest 样本 0 回退；
- 热切换负载：预置 poll（gen=3）→ 第 8 份后注入 `chmod 0333` 并切换 →
  响应 `switched=false, degraded=true, active_mode=poll, generation=3`（不变）→
  第 16 份后 `chmod 0755` 重试 → `switched=true, active_mode=dir-watch, generation=4`；
  24 份停印（#7–#30）报告+告警全部按号查到；
- 泄漏核对：切回 poll（gen=5）后 `chmod 0333` 连试 20 次，generations 恒为 `[5]`，
  服务进程 `/proc/<pid>/fd` 新增 inotify 描述符 `[]`；故障中 #31 仍被 poll 按路径
  收报；解除后重试成功，#32 经 `dir-inotify:IN_MOVED_TO` 捕获；
- 终态：`/health latest_seq=32` 与发布器末号一致，集合查询 `missing=[]`。

另以 `--base-url` 对接本地后台 uvicorn（即 `verify_e2e.sh compose` 使用的验收
路径）复跑：**34/34 通过**（base-url 模式自动跳过 /proc 泄漏核对与故障注入，
负载中两次切换均成功），24 份负载 P95=26.1 ms。

### 4.3 热切换故障本地样例

命令：`python3 scripts/reproduce_switch_faults.py`（exit 0，17/17；
transcript `artifacts/switch-faults/run-final.txt`）

- A0：fd=1031 上 `select()` 抛 `filedescriptor out of range`，`poll()` 正常；
- A1：修复前路径 setup 成功 → 循环即死（事件日志含 ValueError）→ 停印 #2 漏报；
- A2：强制 select 等待时管理器拒绝切换（`kept-previous`，gen 不变），poll 继续收报；
- A3：fd=1031 下 poll→dir-watch 切换成功，#4 经 `dir-inotify:IN_MOVED_TO` 捕获；
- B0：修复前生命周期 3 次失败切换泄漏 inotify fd `[3,4,5]`（/proc 实测）；
- B1：`chmod 0333` 连试 20 次：全部降级保留 poll、gen 2→2、**新增 inotify fd 0 个**，
  故障中 #5 仍被 poll 捕获；
- B2：`chmod 0755` 后重试成功（gen=3），#6 经目录监视捕获并生成告警。

### 4.4 替换漏报原样例与 API 演示

- `python3 scripts/reproduce_bug.py`：exit 0（漏报→原进程热修→补回→实时捕获），
  transcript `artifacts/repro/run-final.txt`；
- `DEMO_INJECT_FAULT=1 ./scripts/demo_api.sh http://127.0.0.1:8001`：exit 0，
  transcript `artifacts/demo-run.txt`。含 legacy 漏报 404、热修补回、签收语义、
  poll↔dir-watch 切换字段、故障注入降级（`switched=false, active_mode=poll`，
  代次不变）与故障解除后重试成功全程真实请求/响应。

### 4.5 静态/配置核对

- 全部 Python 模块 `py_compile` 通过；4 个 shell 脚本 `bash -n` 通过；
- `docker-compose.yml` 结构核对：`api`（8000 端口、bind mount、curl healthcheck、
  `WATCHER_MODE`/`INOTIFY_WAIT_IMPL` env）与 `strace` profile（SYS_PTRACE +
  seccomp=unconfined）；
- 容器入口播种逻辑按 entrypoint 同命令本地实测通过（`--summary` 修复后）；
- Dockerfile 输入（requirements/prepress/scripts/entrypoint）逐项存在。

## 5. 遗留事项 / 未在本会话实测的部分

1. **Docker Compose 实际构建与启动未执行**：本沙箱无 docker 二进制/守护进程/root。
   Compose 验收路径（`verify_e2e.sh compose` → `verify_e2e.py --base-url`）与已实测
   的本地后台服务模式跑同一套代码与同一文件共享模型；在有 Docker 的主机执行
   `docker compose up -d --build api` + `./scripts/demo_api.sh` +
   `./scripts/verify_e2e.sh compose` 即可复现。注意 base-url 模式下
   “目录不可列出”故障注入与 /proc 泄漏核对会自动跳过（容器内 root 会绕过目录
   权限位，且宿主看不到容器 /proc）——这两项由自起栈模式与本地样例覆盖。
2. **真实 strace 日志未在本沙箱生成**（seccomp 禁 ptrace）；脚本与 Compose
   profile 已备好，监视行为已用 ctypes inotify 事件流证实。
3. **安全加固**：管理/签收接口无鉴权（定位为本地值班演练 API）；生产化需认证、
   TLS、审计与速率限制。
4. **持久化范围**：报告历史为进程内存储；正式单文件只保留最新报告（编号跨重启
   续接不回退）。如需全量历史可后续加 append-only 归档或 SQLite 持久化。
5. 沙箱禁止 `kill(2)`，验收自起的个别 uvicorn 子进程无法由脚本回收（脚本已做
   best-effort 清理，不影响退出码）；正常环境中 `verify_e2e.py` 会正常 terminate。

## 6. 本次改动清单

- `prepress/inotify_ctypes.py`：poll() 等待（默认）+ select 复现开关 + `self_test()`
  + 幂等 `close()`；
- `prepress/watchers.py`：`run()` 任何路径都 `teardown()`；dir-watch setup 自检等待
  路径；两个 inotify 监视器 setup 失败即释放 fd；`build_watcher(wait_impl=...)`；
- `prepress/hotfix.py`：`SwitchOutcome`；提交前健康门控；失败保留原监视、代次不变；
  无旧监视时才降级 poll；
- `prepress/models.py`：`HotfixRecord` 增加 `requested_strategy`/`outcome`；
- `prepress/api.py`：hotfix 响应给出 `active_mode/switched/degraded/degraded_reason/
  generation`；status 暴露 `inotify_wait_impl`；
- `prepress/config.py`：`INOTIFY_WAIT_IMPL` 环境变量；
- `prepress/publish.py`：CLI 支持 `--summary`（修复 run_local.sh/entrypoint 的预存
  不兼容，否则容器入口播种失败）；
- `scripts/reproduce_switch_faults.py`（新）：两种故障本地样例，17 项检查；
- `scripts/verify_e2e.py`：phase4 改为 24×200ms 停印负载（切换+重试、报告+告警
  双查、P95≤120ms），新增 phase4b（20 次失败切换 + /proc 泄漏核对）；
- `scripts/demo_api.sh`：新增热切换语义步骤与可选故障注入（`DEMO_INJECT_FAULT=1`）；
- `tests/test_switch_faults.py`（新，7 用例）；`tests/test_watchers.py`、
  `tests/test_e2e_script.py` 适配新语义；
- `docker-compose.yml`：`INOTIFY_WAIT_IMPL` 透传；`Makefile`：`repro-switch` 目标；
- 证据：`artifacts/e2e/{verification-report.json,burst-metrics.jsonl,canonical-run.txt}`、
  `artifacts/switch-faults/{switch-faults-result.json,run-final.txt}`、
  `artifacts/demo-run.txt`、`artifacts/repro/run-final.txt`。
