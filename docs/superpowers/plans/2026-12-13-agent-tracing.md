# 01 · StudyRoute 本机行动追踪 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在一轮普通聊天中查清选过哪些工具、证据是否进入回答请求、发生了哪些实际写入。

**Architecture:** 复用运行账本和现有可见性判断。正常链路只追加必要摘要，完整脱敏快照仅限已选本机会话。首版建议用本机终端复盘，公开页面沿用「查证过程」。

**Tech Stack:** Python 3.12+、SQLite、HTTPX、FastAPI、pytest。无新增服务依赖。

**Spec:** [已确认的方案 C](../specs/2026-12-13-agent-tracing-evaluation-design.md) · [原测评约束](../specs/2026-12-12-agent-evaluation-design.md)

## Global Constraints

- 以已确认的 `f7c3d1e` 设计及本系列前置提交为准。WSL Ubuntu 独立检出，Python 3.12+。只提交本任务路径，不推送、不合主干。
- 使用合成夹具、临时库和本机固定模型。禁止真实资料、付费请求、`--live` 和 `make acceptance`。授权、预算、版本、取消与恢复仍由原逻辑裁决。
- 入口为 `POST /api/projects/{project_id}/runs/activity`。普通聊天、同入口主测和对照共享请求标识。解题、研究、评委、模拟用户和补证不增加正文采集。
- 摘要保留 30 天，快照保留 7 天。展示模式禁用详情。产品不导入 `evals` 或 Langfuse，不改工具契约或发送次数。
- 本次确认允许新增有限的产品追踪能力。早期测评计划里产品只读的要求仍适用于纯测评任务。公共工具签名或真实资料若出现冲突，应先报具体差异。

## Review Focus

1. T1 两个会话同时执行 answer 时不能串用请求或片段。
2. T1 已发送后取消，迟到的用量回执不能令回答重新可见。
3. T2 恰好到第 7 天或 30 天，先拒绝过期数据再清理。
4. T2 换版、撤权、删除会话后不能从历史片段、摘要缓存或调试快照恢复原文。
5. T3 开启前的请求仍在执行，迟到回包不得触发补录。

---

## 文件分工与顺序

T1 在现有调用边界采集并关联事实。T2 管理独立存储与读取范围。T3 接入本机显式开关，验收开发者与普通用户看到的内容。新增包 `src/study_route/tracing/` 只依赖标准库和产品已有接口。路径全部相对仓库根目录。

**1 / 本机追踪** · [2 / 评分与恢复](2026-12-13-evaluation-grading.md) · [3 / 回归与回放](2026-12-13-regression-replay.md)

从对应工作树根目录执行。先用 `git status -sb` 核实分支和工作区，保留已有修改。测试片段给出必需断言。未在仓库中存在的夹具由该任务在所列测试文件中建立，复用原有固定服务和临时目录。先确认失败原因，再实现、复测、按路径提交。

```bash
source .venv/bin/activate
export PATH="$PWD/.venv/bin:$PATH"
export LD_LIBRARY_PATH="$PWD/.venv/browser-libs${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
unset ZHIBU_LIVE_MODEL_TEST
export STUDYROUTE_EVAL_HOME="$(mktemp -d)"
```

### Task 1: 区分准备、实际请求及最终回执

**Files:**
- Create: `src/study_route/tracing/__init__.py`、`src/study_route/tracing/calls.py`
- Modify: `src/study_route/runtime/gateway.py`、`src/study_route/agent/model.py`
- Test: `tests/test_trace_calls.py`

**Interfaces:**
- Consumes: `Execution._model` 的 turn、step、generation，`complete` 构造的最终请求和 `check_call_allowed()`。
- Produces: `CallKey(turn_id: str, step: str, generation: int, attempt: int)`、`TraceSink.record(key: CallKey, state: str, data: dict) -> None`、`bind_call(key: CallKey, sink: TraceSink | None) -> ContextManager[None]`。

- [ ] **Step 1: 写失败测试。** 新建返回场景运行器的 pytest 夹具 `capture`，复用 `tests/test_chat_stage_ledger.py` 的合成网关，接入 HTTPX MockTransport 和只存内存的接收器。以下为必测断言。

```python
def test_fence_and_replay(capture):
    assert capture("ok").states == ["prepared", "attempted", "response"]
    assert capture("deny").states == ["prepared", "blocked"]
    assert capture("restore_completed").sends == 0
    assert capture("cancel_late_usage").published is False
    assert capture("lost_receipt").states[-1] == "unknown"
    assert capture("sink_raises").sends == 1
    assert capture("parallel").cross_turn_keys == []
```

- [ ] **Step 2: 确认失败。** 运行 `python -m pytest -q tests/test_trace_calls.py`。预期缺少 `bind_call`，接入前无关联状态。
- [ ] **Step 3: 绑定一次实际调用。** 在 `calls.py` 用 ContextVar 及 finally 复位。`gateway.py` 只在未命中已完成检查点、即将 invoke 时绑定。账本决定是否可发，分配给预备调用的尝试号取已有 attempts 加 1，与成功认领后的值核对。无接收器直接沿用原调用。
- [ ] **Step 4: 观察原请求。** `agent/model.py` 在最终组包后、授权检查前只记 prepared。拒绝记 blocked 并原样抛出。放行后记 attempted，区分收到响应、无效包和 unknown。只把授权后的白名单字段交给本机接收器，绝不传 HTTP 头。保留原有用量、取消与错误处理，观察器异常不能触发重试或吞掉业务错误。 记录工具可见列表、动作选择、工具回执与回答窗口，按 `(turn_id, step, generation, attempt)` 核对，不用进程全局的“当前会话”。
- [ ] **Step 5: 复测。** 运行 `python -m pytest -q tests/test_trace_calls.py tests/test_chat_stage_ledger.py tests/test_runtime_crash.py tests/test_tool_waits.py`，预期全部通过。
- [ ] **Step 6: 独立提交。** 检查差异只含本任务内容。

```bash
files=(
  src/study_route/tracing/__init__.py
  src/study_route/tracing/calls.py
  src/study_route/runtime/gateway.py
  src/study_route/agent/model.py
  tests/test_trace_calls.py
)
git add -- "${files[@]}"
git diff --cached --check -- "${files[@]}" && git commit --only -m "Associate optional chat observations with existing dispatch receipts" -- "${files[@]}"
```

### Task 2: 按当前权限读写可过期的本地快照

**Files:**
- Create: `src/study_route/tracing/store.py`、`src/study_route/tracing/redact.py`、`src/study_route/activities/trace_view.py`
- Modify: `src/study_route/activities/chat_trace.py`
- Test: `tests/test_trace_store.py`

**Interfaces:**
- Consumes: T1 的 `CallKey` 与 `TraceSink`，`TurnService.saved_visibility`、`activities/chat_visibility.py` 及已有工具证据权限校验。
- Produces: `TraceStore(root: Path, clock: Callable[[], int])` 实现 `TraceSink`，提供 `prune() -> int`、`clear(project: str, session: str) -> int`。`trace_view.read_turn(db: sqlite3.Connection, runtime: TurnService, store: TraceStore, project: str, session: str, turn: str) -> dict` 返回版本 1 的受限投影。

- [ ] **Step 1: 写失败测试。** `saved` 为 tmp_path 下带可调 UTC 秒钟的合成样例。覆盖凭据出现在嵌套工具参数、历史、错误响应及二进制中的情况。

```python
def test_retention_and_dependencies(saved):
    assert saved.after(days=6).detail is not None
    assert saved.after(days=7).detail is None
    assert saved.after(days=7).summary is not None
    assert saved.after(days=30).summary is None
    assert saved.business_rows_unchanged()
    for change in ("replace", "revoke", "delete_session", "wrong_project"):
        assert saved.read_after(change).private_text == []
    assert b"SECRET_CANARY" not in saved.persisted_bytes()
    assert saved.read_after("hidden_history").private_text == []
```

- [ ] **Step 2: 确认失败。** 运行 `python -m pytest -q tests/test_trace_store.py`。预期缺少 `TraceStore` 与 `read_turn`。
- [ ] **Step 3: 规范允许保存的字段。** 在 `redact.py` 实现 `project_call(data: dict, *, detail: bool) -> dict`。摘要仅含操作、状态、来源标识、版本、页或区间、截断、片段摘要值、耗时、用量。详情可含实际请求的指令、工具定义、获准历史、检索片段、参数和公开答复。二进制仅存类型、大小、哈希。拒绝凭据、隐藏推理和无法证明来源的正文，异常只记状态。
- [ ] **Step 4: 写入受限目录。** 在 `store.py` 用按数据根目录摘要分开的 `~/.local/state/study-route/traces/<digest>/trace.sqlite3`，拒绝与业务库、备份和测评目录重叠，目录 0700、文件 0600，拒绝链接。以项目、会话、请求、CallKey 和事件状态去重，冲突记未知。默认只写摘要，详情需 T3 提供有效采集范围。按创建时刻分别加 604800、2592000 秒，读取先判断到期。
- [ ] **Step 5: 复用权限判断。** `trace_view.py` 在同一读事务中核对本回合、实际引用、关联文件、先前轮次与版本。共享 `chat_trace.py` 的授权读取逻辑，不把扩大后的私有字段并入公开结果。版本替换、撤权和删除立即拒读并失效，依赖不全则隐藏。定期清除失效副本。仅在原权限内返回来源。 输出包含 schema=1、关联标识、可公开的步骤、证据状态、交付和授权后详情。
- [ ] **Step 6: 复测。** 运行 `python -m pytest -q tests/test_trace_store.py tests/test_model_history_scope.py tests/test_library_revocation.py tests/test_backup.py`，预期全部通过。
- [ ] **Step 7: 独立提交。** 检查差异只含本任务内容。

```bash
files=(
  src/study_route/tracing/store.py
  src/study_route/tracing/redact.py
  src/study_route/activities/trace_view.py
  src/study_route/activities/chat_trace.py
  tests/test_trace_store.py
)
git add -- "${files[@]}"
git diff --cached --check -- "${files[@]}" && git commit --only -m "Scope local trace snapshots to current authorized versions and retention" -- "${files[@]}"
```

### Task 3: 按会话启停并从本机复盘

**Files:**
- Create: `src/study_route/tracing/console.py`
- Modify: `src/study_route/app.py`、`src/study_route/runtime/service.py`、`src/study_route/tracing/store.py`
- Test: `tests/test_trace_console.py`

**Interfaces:**
- Consumes: T1 的绑定、T2 的 `TraceStore` 与 `read_turn`，`create_app` 的 lifespan 及 `TurnService.execute`。
- Produces: `TraceConsole.handle(line: str) -> str`，`TraceConsole.scope(project: str, session: str) -> TraceSink | None`。只给本机 `zhibu-study --trace-console`，不新增网络接口。

- [ ] **Step 1: 写失败测试。** `console` 在临时目录模拟终端，用 `tests/test_chat_turn_http.py` 的 worker 与 submit 模式跑真实聊天。`exercise` 返回该场景可读的快照正文数量。

```python
def test_selection(console):
    for case in ("demo", "off", "other_session", "other_project",
                 "late_prior_reply", "cleared"):
        assert console.exercise(case) == 0
    assert console.exercise("stopped_then_read_saved") > 0
    assert console.exercise("restart_read_saved_with_scope") > 0
    assert console.exercise("restart_new_request_without_on") == 0
    assert "SECRET_CANARY" not in console.public_history()
    assert console.same_file_write_count_with_and_without_trace() == 1
    assert console.exercise("expired_during_read") == 0
```

- [ ] **Step 2: 确认失败。** 运行 `python -m pytest -q tests/test_trace_console.py`。预期缺少 `TraceConsole` 及命令入口。
- [ ] **Step 3: 限制采集范围。** 在 `app.py` 给本机进程注入存储和可选终端。`ZHIBU_SHARED_DEMO=1` 时禁用，重启不恢复选中态。只在交互终端读取命令，重定向输入不得开启。摘要写入默认启用，完整快照默认关闭。`service.py` 按服务端存储的项目、会话和回合绑定上下文，仅对普通聊天生效。未选会话只写摘要，缺失身份不采集详情。测评临时实例不向个人追踪库落盘，主测和对照用本批次授权的观察记录。发出前冻结采集代次，切换、关闭或撤权时拒绝迟到正文。启动、每小时和读取前处理清理，退出时停止任务。
- [ ] **Step 4: 提供可核对的复盘。** `console.py` 在本机终端支持 `on PROJECT SESSION`、`off`、`show PROJECT SESSION TURN` 和 `clear PROJECT SESSION`。开关仅覆盖下一次及以后的新请求。切换替换旧范围。停止后允许读未过期记录。展示规划、实调、命中、进入请求、响应、实际交付，文件已写但聊天失败时分别列出，禁止重放。普通聊天页面和分享无私有字段。 终端渲染过滤控制字符，不打印二进制、凭据、绝对路径或失效正文。
- [ ] **Step 5: 复测。** 运行 `python -m pytest -q tests/test_trace_console.py tests/test_chat_turn_http.py tests/test_chat_retrieval.py tests/test_api_contract.py`，预期全部通过。另跑 `make e2e`，确认正常聊天、资料查证、取消和恢复无回归。
- [ ] **Step 6: 独立提交。** 检查差异只含本任务内容。

```bash
files=(
  src/study_route/tracing/console.py
  src/study_route/app.py
  src/study_route/runtime/service.py
  src/study_route/tracing/store.py
  tests/test_trace_console.py
)
git add -- "${files[@]}"
git diff --cached --check -- "${files[@]}" && git commit --only -m "Add explicit session-scoped local tracing without a public debug endpoint" -- "${files[@]}"
```

## 验收与回退

对比同一个隔离项目启停前后的发送数、文件版本和公开响应。执行 `make check`，预期退出 0。按“收到晚回执”“撤权后再读”“写入后聊天失败”逐例留存脱敏结论。回退时先关闭采集并清除测试快照，再按 T3 → T1 逆序撤销本计划提交。不得回退业务数据库或删除历史。
