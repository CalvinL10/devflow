# AGENTS.md

## 1. 架构与边界不变量（Think Before Coding）

- 先定位改动属于导入、执行、审批发布还是事件重放，并写明可观察的失败场景。
- 默认部署为本地单用户、单协调器、单 SQLite 数据库；说明改动对重试与进程重启的影响。
- 导入必须对应干净 Git HEAD，保留逐文件内容、执行位与跨平台便携路径校验（文件及父目录大小写别名一律拒绝）。
- 原仓库只读挂载；审批只推进托管修订，用户自行检查并手动应用导出的补丁。
- 真实模式使用已配置的 Chat Completions provider（工作台 UI 导入前须用户显式确认源码共享，后端 API 本身不校验 consent 字段）；Demo 必须显式选择，绝不静默降级。

## 2. 保持简单与契约红线（Simplicity First）

- 沿用 LangGraph/SQLite checkpoint（`LANGGRAPH_STRICT_MSGPACK=true`）、现有状态机与 `StagingFileStore`。
- 保留 WAL 与 `BEGIN IMMEDIATE`；用 `decision_id`、`owner_id` 和租约有效期领取、续租及恢复审批。
- 保留两阶段原子发布：先写同级临时树并校验落盘树等于 `staged`，再由持有效租约的发布事务执行 `os.replace` 后提交。
- 发布目标为新修订目录，校验 base/patch revision，让 publication、workspace head 与事件同事务提交；重启按 `decision_id` 复用或校验内容后补记。
- 新增或修改 hash 逻辑、冻结契约/Schema（`ConfigDict(extra="forbid")`）、基线或质量门槛，须先获用户明确许可并说明具体故障。

## 3. 安全与防作弊红线（Surgical Changes）

- 候选执行只用固定 lint/test 入口，保持根文件系统与输入只读、无网络、非 root，保留 capability/资源/超时/输出上限。
- Docker socket 仅交可信 dispatcher；依赖走隔离 wheel 下载与离线安装，凭据卷严禁进入 dispatcher 与候选容器。
- 仅当当前 `run_id`/`patch_revision` 的 lint 与 pytest 成功，且评审 `approve` 并无 `error` finding 时才进入 HITL。
- **测试防作弊红线**：严禁通过改松或删除已有测试断言换取绿灯；评审必须核对测试、fixture 与测试配置 diff，修复根因而非绕过检查。
- SSE 用每个 run 的 `seq` 和 `Last-Event-ID` 重放，REST 快照是权威状态；过期游标走 `410`/`stream.reset` 重置，超前游标返 `409`，损坏记录显式报错。

## 4. 工作区卫生红线（Historical Traps）

- 禁止在仓根堆积 `.pytest-local/`、`.review-tmp/`、`.tmp-uv-cache/` 或持久化 `var/`；Windows 跑 pytest 一律加 `-p no:cacheprovider` 并将 `--basetemp`/`TMP` 放仓外，禁止在受限沙盒账户内跑 pytest 以免 ACL 锁死目录。
- 临时 Compose 验收必须使用显式项目名 `-p <name>`，结束后一律执行 `docker compose -p <name> down --volumes --remove-orphans`，禁止残留孤儿容器、卷与网络。
- `client/AGENTS.md` 与 `client/CLAUDE.md` 由 `next dev` 自动维护，勿删。

## 5. 一键验收命令（对齐 `.github/workflows/ci.yml`）

- 后端（从 `backend/` 运行，CI 使用 Python 3.11）：
```bash
uv sync --locked --python 3.11
uv run --locked ruff check --no-cache src tests
uv run --locked pytest -q -p no:cacheprovider tests
```
- 前端（从 `client/` 运行，CI 使用 Node.js 22；E2E 需已就绪后端环境与 Playwright Chromium）：
```bash
npm ci
npm run lint
npm test
npm run build
npm run test:e2e
```
- 验收须记录实际执行的命令与结果，并分开汇报 runner 替身、真实 Docker（`DEVFLOW_TEST_DOCKER=1`）与真实 provider 验证，明确标出跳过项。
