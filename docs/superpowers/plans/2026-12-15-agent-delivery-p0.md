# StudyRoute Agent 三项 P0 故障修复 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让一次聊天中的多个合法动作按序完成，可修正的问题有且只有一次纠正机会，回答无法核验时仍能交付用户有权查看的来源和已生效成果。

**Architecture:** 复用现有 Agent 循环、工具目录和运行账本。一条模型决定关联一组有序子项，每项独立鉴权、执行、记账和恢复。回答、核验和发布分段记录，测评从实际请求和回执独立验证交付。

**Tech Stack:** WSL Ubuntu、Python ≥3.12、SQLite、Pydantic 2、FastAPI、HTTPX、pytest、Node.js ≥22.13.0、React 19、TypeScript、Playwright。沿用项目锁文件。

**Spec:** [已确认的三个 P0 设计](../specs/2026-12-15-agent-delivery-p0-design.md) · `d779fb5ed9ec6523bd99c1111f16fae418e46017`，产品基线 `1b647cf`。先读设计与本计划。原核心设计中“多项必拒”的规则由新设计替换。

## Global Constraints

- P0-1 接收整组，串行处理。保留单主任务、引擎 2、原生协议 4 和现有工具公开参数。单项是长度为一的组。正文、附件、网页和工具附带说明不能触发动作。
- P0-2 每个独立错误允许一次纠正，同组一起反馈。拒绝授权、用户取消、过期确认、结果或费用未知、预算不足不自动纠正。重启后的新付费请求须按原规则等用户继续。
- P0-3 先定位再修。核验未完成时不展示草稿。来源可打开、结论有依据、写入已生效分别核实。授权失效后隐藏对应名称、摘要和链接。
- 默认任务额度沿用 8 次模型调用、2 次本地搜索、4 次外部调用、12 次工具行动，阶段及回合输出上限分别为 8,000 和 48,000 token。每次物理请求计费，先保留收尾及核验额度。不得因分段、改计划或纠正而重置。
- 只在隔离库使用合成资料、固定模型、模拟 HTTP 和回环网络。不碰真实用户资料、密钥或付费接口。禁用 `make acceptance`，不推送、合并或部署。若公共契约必须破坏性变更或必须迁移真实数据，先报告具体冲突。
- 不加并发、工具、批量审批、跨来源补查、第二套循环或新评分门槛。不得用题号写产品分支。保留历史、原判、权限、费用和拒绝重放测试。

## Review Focus

1. R1 同名工具读取不同文件，第二项漏版本。首尾各成功一次，补中项时不得交换结果或重复读。T05。
2. R2 首次请求就禁网，与发出请求后才撤权要有不同处理。前者可查独立本地目录，后者要阻断失效外发。T05。
3. R3 等待确认时关闭进程，或已写入但未发回回执时重开。旧卡失效，不重复写，不发送半组。T02、T05。
4. R4 两个错误一起纠正，发送前取消、已确认未发和发送状态未知分别处理。换顺序、换 ID 或改报错字段不能多领机会。T03、T06。
5. R5 同名资料换版或撤权后刷新，旧页码、标题、链接和失败草稿不泄露。其他仍获准的独立写入可查。T07、T09。

---

## 文件分工与执行顺序

这三个问题共用模型步骤、最终回执和恢复入口，使用一份计划。先锁定故障阶段，再打通子项记录和纠正额度，随后接模型和用户入口，最后核对测评与界面。按 T01 → T09 顺序落地。每项独立验证并本地提交，T09 的离线检查通过后才可称离线候选，真实复测独立列为未授权项。

| 位置 | 唯一职责 |
|---|---|
| `agent/native.py`、`agent/model.py`、`agent/chat_model.py` | 原生报文、严格解析、短期消息配对、路由和用量 |
| `runtime/decision_items.py`（新）、`runtime/gateway.py`、`runtime/interactions.py`、`runtime/effects.py` | 统一读取历史、子项位置、事务、等待与效果对账 |
| `runtime/corrections.py`（新）、`runtime/task_budget.py` | 同一任务内纠正机会与实际发送绑定 |
| `agent/loop.py`、`agent/group_execution.py`（新）、`tools/catalog.py` | 在原循环中按序推进，沿用工具绑定及授权，不另建调度服务 |
| `activities/chat_turn.py`、`activities/chat_support.py`、`activities/chat_evidence.py`、`runtime/delivery_issue.py`（新） | 分辨错误阶段，检查回答、依据和发布条件 |
| `activities/chat_trace.py`、`api/`、`web/src/study/` | 从现有可信记录展示来源和效果，重开时再查权限 |
| `evals/`、`tests/` | 对照模型请求、运行回执和用户真正得到的结果 |

### 执行准备与读法

- [ ] 在 WSL 专用工作树 `~/worktrees/study-route/agent-planning-fix` 的仓库根执行 `git status -sb`、`git rev-parse HEAD`、`git merge-base --is-ancestor d779fb5 HEAD`。记录含本计划的起点。若出现他人改动，保留并另建独立工作树，不切换、重置或清理现有树。
- [ ] 核对 `.venv`、`web/node_modules`、相邻离线 Node 与 Chromium 可用。Git 操作用正常的本地终端，测试使用下列独立 Bash 会话。缺依赖按锁文件在独立树准备，先处理环境故障，不把导入失败当红灯。

```bash
env -i HOME="$HOME" PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 bash --noprofile --norc
# 以下在新 shell 执行
. .superpowers/agent-core-evidence-2026-12-14/t17/offline.sh
test "$ZHIBU_DATA_DIR" = "$HOME/data" && test -d "$PLAYWRIGHT_BROWSERS_PATH"
python -c 'import pathlib, study_route; assert pathlib.Path(study_route.__file__).resolve().is_relative_to(pathlib.Path.cwd()/"src")'
node -v && npm -v
pt() { .venv/bin/python -m pytest -q "$@"; }
```

若新工作树没有私有脚本，先检查原专用树同名脚本，再在新树根执行 `. ../agent-planning-fix/.superpowers/agent-core-evidence-2026-12-14/t17/offline.sh`。每次测试使用新临时 HOME。把红灯、绿灯和最终日志保留在仓库外或忽略目录。

每项在 Git 终端设 `F=(...)`，列的是允许触及的路径。先实现指定测试，核心断言的局部变量取自对应夹具。红灯排除环境错误，绿灯复跑原命令与相邻用例，要求退出 0 且目标用例实际通过。只提交核对过的本项文件，记录 SHA。

```bash
S=src/study_route
save_task() {
  git add -- "${F[@]}" && git diff --cached --check -- "${F[@]}" &&
  git commit --only -m "$1" -- "${F[@]}" && git status -sb
}
```

### Task 1: T01 先复现并区分回答失败阶段

**Files:** 新建 `runtime/delivery_issue.py`，扩展现有真实活动夹具。

`F=($S/runtime/{delivery_issue,gateway}.py $S/agent/loop.py $S/activities/{chat_turn,chat_evidence}.py tests/test_chat_support.py tests/test_chat_turn_http.py)`

**Interfaces:** 消费 `_draft(text)`、`_validated(stage, raw, packet)`、`SupportReview.covers(claim_count, source_count)`、`Execution.publish`。产出 `delivery_issue.mark(db: sqlite3.Connection, tid: str, step: str, stage: str, reason: str, used: int) -> None`，供 T03、T06、T08 读取原步骤的 `issue`。

- [ ] **红灯用例。** 沿用 `test_verified_quote_must_support_each_claim` 的夹具，保留 `chat_client → submit → observed`。新增 `test_delivery_stage`，依次注入多余字段、不可见引句、核验格式错、漏断言、有效否定和发布前撤权。只读合成库中实际步骤的记录。`test_delivery_issue_private` 用 `PRIVATE` 作草稿标记。

```python
assert stages == ["answer_shape", "source", "verify_shape", "verify_coverage", "verdict", "publish"]
assert set(issue) == {"stage", "reason", "used"} and issue["used"] in (0, 1)
assert "PRIVATE" not in json.dumps(issue) and "PRIVATE" not in str(detail)
```

- [ ] **确认失败。** `pt tests/test_chat_support.py -k delivery_`。基线只有共用错误或证据不足提示，缺少分阶段记录。保存每例实际请求序列与终态。
- [ ] **记录。** 在原决定或核验步骤的 `runtime_calls.checkpoint` 加可选 `issue`，仅限上面六个阶段及 `native`、`bind`，原因用有限枚举。以原步骤关联任务和尝试。只在持有执行权且费用已知时记录，失败行可只存分类。不得复活被撤销而清空的检查点。消费时剥离诊断字段再走严格校验。
- [ ] **定位。** 在解码、草稿校验、引用检查、核验解析、覆盖检查、有效否定和发布失败的原分支记录分类。发布在原事务内关联最后的候选决定。记录不得改变原判、发送次数或错误处理。旧 C05、B03、B06、B01 无阶段证据时仍列未定位，不能据模拟用例追认。
- [ ] **绿灯。** `pt tests/test_chat_{support,turn_http}.py`。相同对外错误可区分内部阶段，正常回答无故障标记。
- [ ] **提交。** `save_task 'test: distinguish answer, evidence and publication failures at the activity boundary'`

### Task 2: T02 一次决定关联多项操作，恢复时逐项核对

**Files:** 新建 `runtime/decision_items.py` 和 `tests/test_decision_items.py`。

`F=($S/runtime/{decision_items,gateway,effects,interactions}.py $S/activities/task_inputs.py $S/agent/loop.py tests/{test_decision_items,test_tool_sequence,test_tool_effects,test_task_inputs}.py)`

**Interfaces:** 消费 `Execution.native_history(db, task_id)`、`BoundTool.plan_fields()` 与 `task_inputs.key(tid, step)`。产出 `decision_items.items(plan: dict) -> tuple[dict, ...]`、`by_slot(db: sqlite3.Connection, tid: str, slot: str) -> tuple[str, int, dict] | None`、`Execution.bind_item(step: str, ordinal: int, item: dict) -> None`。`db` 为当前 SQLite 连接，`tid` 为执行回合。

- [ ] **红灯用例。** 在 `test_tool_sequence.test_continue_and_restore` 的合成库构造一条 `plan.0` 含三个子项，再接 `answer.1`。新增 `test_group_history`、`test_bad_group_link`、`test_discard_second_write_only`（R3）。分别篡改顺序、绑定摘要、孤立及重复位置。包含旧单项记录、等待中和两次计划更新。

```python
assert [i["slot"] for i in items(plan)] == ["read.1", "read.2", "read.3"]
assert items(old) == (old,) and items(answer_plan) == ()
assert by_slot(db, tid, "read.2")[:2] == ("plan.0", 1)
assert first_receipt == original_receipt and second["arguments"] == {"$discarded": second["binding_digest"]}
```

- [ ] **确认失败。** `pt tests/test_decision_items.py`。旧查询只认顶层 `slot`，三项中无法还原第二项。
- [ ] **定义存储。** 一次模型决定只保留一个 `plan.N`，顶层保留 `tool_protocol/goal_revision/source_required`。新 `items` 数组以零基序号、`native_id`、处理状态及必要的已验证绑定标识子项。子项状态限定 `pending/bound/waiting/completed/blocked/skipped`，完成以实际账本为准。实际动作沿用 `slot`、`binding_digest`、效果和等待记录。未执行项无虚假回执。旧记录由 `items` 归一化，损坏形状拒绝。
- [ ] **绑定与恢复。** `bind_item` 在同一写事务检查归属、修订、顺序及旧摘要，执行前持久化该项绑定。同一绑定重复进入只核对。`native_history` 每决定返回一行，`children` 依序附上原行的动作状态、结果、绑定和效果。`validate_native_slots` 核对全任务 ID、每个真实动作恰属一项及单一待决位置。`_restore` 每个决定只递增一次，先对账，缺回执不得推断从未执行。`task_inputs.key(tid, step)` 标识决定窗口，子项以序号及槽位区分，不能因一项失效复用陈旧输入。
- [ ] **更新回执读取。** `effects.discard` 精确清除被拒项草稿。`interactions.plan_revision/set_plan/progress` 用决定和子项顺序定位计划，更新序号按回合单调递增，旧单项仍可回读。`task_inputs.reusable_passages` 按决定窗口、子项位置、各自版本过滤。保留 `search.seed` 例外，禁止旧授权扩大范围。
- [ ] **绿灯。** `pt tests/test_{decision_items,tool_sequence,tool_effects,tool_waits,task_inputs,task_api,agent_loop}.py`。故意损坏时不启动工具，旧等待与回执仍可读。
- [ ] **提交。** `save_task 'refactor: track ordered child actions in existing native checkpoints'`

### Task 3: T03 将纠正机会绑定到实际发送

**Files:** 新建 `runtime/corrections.py`、`tests/test_correction_budget.py`。

`F=($S/runtime/{corrections,gateway,task_budget}.py $S/agent/loop.py tests/{test_correction_budget,test_task_budget,test_agent_loop}.py)`

**Interfaces:** 复用 `Execution._send`、`task_budget.reserve/settle`、`stage_cap`。产出 `corrections.key(task: str, revision: int, stage: str, target: str, family: str) -> str`、`spent(db: sqlite3.Connection, task: str) -> frozenset[str]`、`claim(db: sqlite3.Connection, tid: str, step: str, attempt: int, keys: tuple[str, ...]) -> None`。

- [ ] **红灯用例。** 用 `test_task_budget.configured` 建立同一任务连续两段，写 `test_attempt_consumes_keys`、`test_retry_reordered_after_wait`、`test_unknown_stops_before_retry`。R4 分别模拟事务回滚、已证实未发送、已发送、未知、乱序及重复占用。

```python
assert key(task, 1, "bind", "A", "arguments") != key(task, 1, "bind", "B", "arguments")
assert spent(db, task) == (frozenset() if unsent else frozenset({ka, kb}))
if settled:
    assert model_calls_after == model_calls_before + 1 and len(sent_requests) == 1
assert unknown_followups == 0
```

- [ ] **确认失败。** `pt tests/test_correction_budget.py`。基线只有内存纠正集合，无法按真实尝试还原两项机会。
- [ ] **归一化。** 对上列字段的规范 JSON 求 SHA-256。目标取服务端可证明的动作和资源身份或未完成项集合，去重排序，排除模型 ID、计划标题、步骤编号和易变报错文案。无可信目标时按该原始缺项归并。`proposal/format`、`bind/arguments`、`answer/shape`、`verify/invalid` 独立。漏字段变成另一缺字段仍属同一参数问题。
- [ ] **原子消费。** 给 `Execution.model/_model/_send` 增加仅关键字参数 `correction_keys: tuple[str, ...] = ()`。在 `_send` 原预留事务内检查重复，将去重键组与实际 `(tid,step,attempt)` 绑定。在本次 `runtime_calls.checkpoint` 保存内部 `correction_keys` 和 `attempt`，随业务检查点原子合并。仅已结算失败保留脱敏关联。回读时剥离元数据再校验，不能使已撤销的空检查点重新可用。`spent` 跨同任务回合核对 `runtime_call_attempts`，明确 `unsent` 不扣，未知先停，失去可核对的关联时不得重新赠送机会。不得另建费用账本。
- [ ] **复用原保护。** `_Run._progress` 保留缺项及无进展保护，纠正是否真正使用以已发送尝试为准。禁止在网关和循环分别重试。与预算、授权和收尾预留一起检查，不满足时不发请求。
- [ ] **绿灯。** `pt tests/test_{correction_budget,task_budget,task_commands,agent_loop}.py`。两项同发只扣一次请求，暂停、换段和重启不刷新。
- [ ] **提交。** `save_task 'fix: charge each independent correction only on a fenced dispatch'`

### Task 4: T04 解析整组提议并保持原始消息边界

**Files:** 新建 `tests/test_native_groups.py`。

`F=($S/agent/{native,model,chat_model}.py $S/tracing/calls.py evals/{transport,observations,probes}.py tests/{test_native_groups,test_native_protocol,test_native_gateway,test_plan_annotations,test_task_budget}.py)`

**Interfaces:** 复用 `NativeCall`、`NativeText`、`NativeDispatch`。`decode(choice: dict, visible: tuple[ToolSpec, ...], seen: frozenset[str], *, registered: frozenset[str] = frozenset()) -> NativeBatch | NativeText`。`NativeBatch(calls: tuple[NativeCall, ...], denied: frozenset[int])` 存原序和禁用项下标。`Pairs = tuple[tuple[NativeCall, dict], ...]`。

- [ ] **红灯用例。** 在 `test_native_groups.py` 使用 `test_native_protocol.choice/proposal/specs`，`test_native_gateway.route/ask/task` 和 `NativeScript`。`test_ordered_group` 检查下列往返。`test_bad_group_zero_effects` 参数化设计第 4.1 节 的每行、非有限数字及合法项后接非法项。`test_group_exchange_fence` 覆盖 ID 顺序错、整数变布尔、缺项、跨路由、裁剪和思考模式。

```python
ids = ["a", "b", "c"]
reply = choice(*(proposal(call_id=i) for i in ids))
batch = decode(reply, specs, frozenset())
assert [c.call_id for c in batch.calls] == ids
tail = script.requests[1]["messages"][-4:]
assert [m["role"] for m in tail] == ["assistant", "tool", "tool", "tool"]
assert [m["tool_call_id"] for m in tail[1:]] == ids
```

- [ ] **确认失败。** `pt tests/test_native_groups.py`。原 `decode` 因数量拒绝，原 `messages` 会拆散助手消息。
- [ ] **解析。** 整组先验证再返回，已知名称取原工具目录并集，不能由模型提供。不可用项在绑定前脱敏，参数置空，不进入历史。缺失、冲突、已用 ID 或普通 JSON 语法错归入可纠正 `proposal/format`。截断、重复字段、超深、未知工具、冲突执行字段优先整组拒绝。保留 65,536 字节、参数深度 64、单个 choice、费用先记和异常不带原文。
- [ ] **传输。** `_decode_native_reply` 返回批次和用量。可纠正分类随 `ModelUnavailable → ModelFailure` 的可选 `issue: str | None` 传递，外部错误兼容。`NativeExchange.remember(scope, history, batch, thought)` 只接收可续发整组，`take(scope, pairs: Pairs | None) -> list[dict]` 一次取清。`messages(history, pairs)` 组装一条助手与 N 条结果。逐项比对 ID、工具和参数的 JSON 类型与值，由宿主检查当前允许的结果集合。不匹配则全弃，仅发获准事实。思考内容只在同一临时助手消息内出现，关闭时不带回。
- [ ] **接入。** `ChatModelGateway.decide` 返回 `{"calls": list[dict], "denied": list[int]}` 或原文本结果。单项调用者在边界保留原 `call`、`pair` 的无损转换，内部统一走批次。T05 接通前只在批次单测中开放多项，旧入口保持受控拒绝。测评现有单项调用点也从 `batch.calls` 取唯一项，T08 再完成多项对账。`tracing.calls.received` 对多项只留数量和脱敏引用，不留正文。调整单项解码断言，将旧多项必拒测试改为拒绝不可配对组，保留授权、取消和计费断言。
- [ ] **绿灯。** `pt tests/test_native_{groups,protocol,gateway}.py tests/test_{trace_calls,plan_annotations,task_budget}.py`。同一路由模拟 HTTP 验证启用思考时回传本轮合成思考字段，关闭时显式禁用。不得将直连模拟结果称为托管实测。
- [ ] **提交。** `save_task 'feat: decode ordered native groups and forward only complete exchanges'`

### Task 5: T05 从聊天入口执行整组并只补缺口

**Files:** 新建 `agent/group_execution.py`、`tests/test_group_execution.py`。

`F=($S/agent/{group_execution,loop,chat_model}.py $S/activities/{chat_turn,tool_steps}.py $S/tools/catalog.py tests/{test_group_execution,test_agent_loop,test_native_acceptance}.py)`

**Interfaces:** 消费 T02 的 `items/bind_item`、T03 的 `key/spent`、T04 的 `NativeBatch/Pairs`。产出 `group_execution.advance(run: _Run, plan: dict, step: str, window: NativeWindow) -> Outcome | None`，只推进这一组，继续决策仍由 `_Run.drive` 负责。

- [ ] **红灯用例。** 用 `test_native_acceptance.test_delivery_from_activity` 的 `seed` 建 A/B/C 文件，使用 `test_agent_loop.call` 和 `test_native_protocol.choice` 构造 `choice(*(c["message"]["tool_calls"][0] for c in calls))`。在 `test_read_three_then_repair_middle` 和 `test_mixed_scope` 中加 R1/R2，用实际账本取启动顺序，用模拟 HTTP 取批次与补问。

```python
assert ids_without_error == ["A", "B", "C"] and slots == ["read.1", "read.2", "read.3"]
assert started_with_missing_version == ["A", "C", "B"]
assert [r["tool_call_id"] for r in next_messages[-3:]] == ["A", "B", "C"]
assert disabled_network_starts == 0 and independent_directory_starts == 1
assert "search_web_summaries" not in json.dumps(rebuilt_history)
```

- [ ] **故障注入。** `test_group_resume_exactly_once` 在确认中、提交后回传前、读取第二项前中断（R3）。`test_group_recovery_boundary` 注入重复 ID 后合法提议、两文件分别缺版本、重犯换字段、同组额度耗尽、用户改目标和过期确认。断言 `assert append_count == 1 and stale_card_accepted is False`、`assert truncated_group_starts == 0`、`assert charged_corrections == 1`。旧的复用 ID 负例应补一条可观察的纠正回复，不能靠耗尽脚本终止。
- [ ] **确认失败。** `pt tests/test_group_execution.py`。旧循环无法交付三份读取或只修复中项。
- [ ] **接通决定。** `NativeHost.decide` 从 `catalog.definitions` 传注册名，从 `describe` 传本次可见集，关闭工具的收尾请求不接受提议。对已结算的可纠正格式错，内部 `invoke` 只返回带修订的脱敏 `issue` 检查点，由原循环处理。提示允许整组提议。`_Run._normalize/_accept` 把单项和多项统一交给 `advance`。只保存合规绑定与最小检查点，未绑定参数只在内存保留。有已绑定等待先恢复原等待，仅对能证明尚未启动且无安全参数的尾项标未执行，按可信事实补缺。删除 T04 的整组临时拒绝。
- [ ] **逐项执行。** 每项重新取 `Execution.plan_state` 和 `NativeHost.tools`，校验原可见集与实时范围的交集，调用 `ToolCatalog.bind` 并依更新后的 `prior` 分配位置。`declare_goal` 后刷新实际目标内容。读后写若依赖本组新信息，要求看到真实结果后重新提出。缺前提禁止提交。等待即停，先对账和恢复等待项再看后续。调整 `_act` 使局部失败不丢弃独立合法项。逐项检查剩余额度，用尽时尾项标未执行。
- [ ] **纠正与配对。** 从 T01 分类中只接可纠正且零执行的坏组。对可配对组将缺字段（仅合法字段名）、拒绝或未执行原因投影为该 ID 的安全结果。无槽位的结果单列 `packet["tool_feedback"]`，不伪造工具回执。一次收集所有仍可纠正键，下一次 `decide` 经 T03 消耗。再次失败停止该项。写入使输入失效、澄清替代调用、禁用项、缺项或授权变化时弃整组历史。`_restore` 只用 `historical` 复用已完成结果，未决写入先对账。
- [ ] **绿灯。** `pt tests/test_{group_execution,agent_loop,native_acceptance,tool_sequence,workspace_writes,tool_waits,task_inputs,task_budget}.py`。逐一验证真实结果、未执行原因、正确保留的 ID、无重复效果、无失效输入和真实扣量。
- [ ] **提交。** `save_task 'fix: advance authorized calls serially and repair only missing actions'`

### Task 6: T06 只纠正出错的回答或核验阶段

**Files:** 扩展现有原生脚本和活动测试。

`F=($S/agent/{loop,chat_model,turn_gateway}.py $S/activities/{chat_turn,chat_support,chat_evidence}.py tests/{native_chat,test_chat_support,test_chat_turn_http,test_chat_tool_planning,test_agent_loop}.py)`

**Interfaces:** 消费 T01 `mark`、T03 `key/spent`、原 `_stage` 和 `SupportReview.covers`。在 `chat_turn.py` 提供 `unverified(reason: str) -> Outcome` 与 `NativeHost.repair_answer(window: NativeWindow, step: str, key: str) -> dict`。

- [ ] **红灯用例。** 用 `NativeResponder` 固定一次检索后依次返回多余字段、有效答案、漏断言、有效复核。`test_repair_each_stage_once` 断言原搜索结果与核验输入不漂移。`test_review_changes_error_once` 第二次改成越界序号（R4）。`test_negative_is_not_malformed` 注入有效否定与部分支持。

```python
assert script.stages == ["decide", "decide", "decide", "verify", "verify"]
assert "tools" not in script.requests[2] and reads == 1
assert first["claims"] == second["claims"] and first["citations"] == second["citations"]
assert exhausted["reason"] == "unverified_evidence" and not exhausted["sources"]
assert negative_verify_count == 1 and partial["reason"] == "partial"
```

- [ ] **确认失败。** `pt tests/test_chat_support.py -k 'repair_each or changes_error or negative_is'`。旧路径在首次结构错误终止，缺少纠正请求。
- [ ] **修正回答。** 已结算的 `_draft` 结构错误只保留 T01 分类。用下一连续 `answer.N`、原授权事实、具体格式要求及空工具集重建一次，不回传失败草稿。再次执行严格格式、完成义务、来源和发布检查。不得让格式纠正转成动作。未发送或未知遵循 T03。
- [ ] **修正核验。** 对 `verify.<parent>` 的模型输出结构错或覆盖错，改用独立计费的 `verify.<parent>.repair`。复查范围并比对原断言、引用顺序与所见证据摘要，变化时停止沿用。第二次只检查同一内容，不能重查工具。有效否定直接说明证据不足，部分支持仅发布可独立成立的句子和对应出处。拒答、服务故障、撤权不归入格式错误。
- [ ] **安全终态。** `unverified` 返回服务端白名单 `limitation`、空引文、`completion_reason="unverified_evidence"`。区分“回答格式未通过检查”和“回答未能通过核验，暂不展示结论。”，不污染后续对话。预算不足保留原限制原因。修订旧的必失败断言，同时检查总用量、隐私与次数。
- [ ] **绿灯。** `pt tests/test_chat_{support,turn_http,tool_planning,web_v2,read_tools}.py tests/test_agent_loop.py`。纠正后可交付，耗尽时不可见原稿，发布撤权零补发。若目标用例失败来自实际结构以外的其他原因，保留阶段证据并按原因另查，禁止放宽校验。
- [ ] **提交。** `save_task 'fix: repair answer shape and verification separately within task limits'`

### Task 7: T07 核验失败时保留可信来源和操作回执

**Files:** 复用现有查证过程和操作结果。

`F=($S/runtime/ledger.py $S/activities/{chat_trace,chat_visibility,progress,trace_view}.py $S/api/{chat_history,activity_views}.py web/src/study/{ChatRetrieval,ChatMessage,ActivityDesk}.tsx tests/{test_chat_turn_http,test_native_acceptance}.py web/tests/browser/chatStatus.spec.ts)`

**Interfaces:** 使用 `chat_trace.process`、`checked_read`、`chat_visibility.runtime_visibility`、`effect_visibility.project`。在 `runtime/ledger.py` 提供 `evidence_rows(db: sqlite3.Connection, tid: str) -> list[sqlite3.Row]`，在 `chat_trace.py` 提供 `checked_steps(db, pid: str, tid: str, gateway, pinned) -> list[dict]`。

- [ ] **红灯用例。** `test_read_receipt_without_valid_answer` 用 `worker/submit` 走直接读页、核验耗尽和历史重开。`test_revoke_after_failed_review` 换版并撤权（R5）。前端用 `chatStatus.spec.ts` 固定失败消息、查证过程和一次已生效写入。

```python
assert saved["sources"] == [] and saved["retrieval"]["steps"][0]["sources"][0]["version"] == doc["version"]
assert all(x not in str(reopened) for x in ("PRIVATE", old_title, old_link))
assert applied_count == 1 and not any(x["kind"] == "answer" for x in results)
```

- [ ] **确认失败。** `pt tests/test_chat_turn_http.py -k 'receipt_without or revoke_after'`。旧 `process` 只读取搜索行，直接读页没有独立入口。
- [ ] **投影。** `evidence_rows` 按原序包含搜索和实际提供材料片段的 `read.*`。与 `ledger.evidence` 共享取 refs 的规则。仅在失败需要保留来源时补齐直读，不改变原搜索次数、顺序和去重。`checked_steps` 经 `checked_read` 内部的 `for_model=False` 检查再用 `public_reference`，直读标签与搜索分开，不增加虚假检索调用。网页只展示已验证快照对应的可见来源，文件按原权限及版本展示可查回执。禁止从失败草稿拼链接。缺证明则隐藏。
- [ ] **展示。** 历史与活动详情共用上述投影，`progress._task_details` 不把限制说明当成已交付答案。分别渲染系统提示、查看原页、已有操作回执。刷新重新取权限，隐藏失效来源，不进回答引用、导出或后续模型输入。保留原来的跟踪脱敏。
- [ ] **绿灯。** `pt tests/test_{chat_turn_http,native_acceptance,task_api,trace_console}.py` 及 `(cd web && npm run check && npm run test:browser -- chatStatus.spec.ts)`。用户可打开获准来源，不能看到失败草稿。
- [ ] **提交。** `save_task 'fix: show authorized evidence and effects independently of failed drafts'`

### Task 8: T08 测评按真实动作逐一核对

**Files:** 保持原题库与评分要求，扩展已有测评适配器。

`F=(evals/{transport,observations,product_reader,evidence,capabilities,diagnosis,checks,probes,report}.py tests/evaluation/{test_native_transport,test_native_diagnosis,test_product_reader,test_report}.py)`

**Interfaces:** 消费 T02 的有序检查点和 T04 的批次协议。在 `evals/observations.py` 增加 `proposals(response: dict) -> tuple[dict, ...]`，每项提供 `step_id/ordinal/tool/call_ref/arguments_digest`，旧单项序号为 0。保留物理请求一条用量记录。

- [ ] **红灯用例。** 用 `test_native_transport.native` 的 `setup/wrap`，构造同名三读、漏一条、交换两项、重复 ID、伪造结果、篡改授权窗口及混入失效思考字段。`test_group_transport`、`test_group_receipt_identity`、`test_failed_review_is_not_delivery` 覆盖 R1、R5。

```python
assert [p["ordinal"] for p in proposals(response)] == [0, 1, 2]
assert len({p["call_ref"] for p in proposals(response)}) == 3
assert invalid_sends == 0 and len(charges) == 1
assert not swapped_accepted and not unverified_passed
```

- [ ] **确认失败。** `pt tests/evaluation/test_native_transport.py -k group`。旧 `_native` 交替配对单条消息，`_native_result` 只接受一个事件。
- [ ] **传输。** 按一条助手加 N 个连续结果消费历史。逐条核对调用 ID、顺序、名称、类型、获准结果或程序生成的安全反馈，并核对整个 `scope.messages`。非法历史在发送前拒绝。`native_events` 产生有序事件，更新严格类型与摘要投影，任何提议都不能代替真实启动。
- [ ] **对账。** `product_reader.read_steps/original_search` 展开子项。`evidence._transport` 保留按请求核算的费用和身份，`capabilities.receipt` 用任务回合、决定、序号、调用引用和槽位联合匹配，不再用同一步骤匹配任意一项。`checks._query`、诊断、探针、报告复用 `proposals`。无法等价还原整个组时跳过探针对照。取证时核对调用代次，`_linked` 保持物理请求一一对应，`answer_pairs` 追溯修正后的最终答案。失败阶段与次数只取 T01 脱敏信息，未交付草稿不留原文。旧批次仍可读，不将限制提示计为已解答。
- [ ] **绿灯。** `pt tests/evaluation/test_{native_transport,native_diagnosis,product_reader,report}.py`。同一条回复计一次请求、三条提议，实际只执行两项时只能证明两项。换位或错误代次不得归为成功。
- [ ] **提交。** `save_task 'fix: verify grouped proposals against independently observed execution receipts'`

### Task 9: T09 在原入口验证真实交付，形成可回退候选

**Files:** 扩展现有离线应用、浏览器验收和交接。

`F=(tests/e2e/chat_process{.mjs,_server.py} tests/test_native_acceptance.py docs/superpowers/agent-core-progress.md)`

**Interfaces:** `respond(packet)`、`NativeResponder(respond, *, verify=None)` 和 `send(prompt)` 通过 `POST /api/projects/{project_id}/runs/activity` 驱动真实工作进程。复用 `article`、`process`、`open(true)`。产出可重复的入口验收和交接记录。

- [ ] **红灯用例。** 在浏览器脚本增加“直读后核验耗尽”场景（R5），在 `test_group_delivery_from_activity` 用三份不同内容的文件完成 F04 类合并。用真实文件读回断言 `assert all(x in saved_text for x in ("复习图","复习树","复习堆")) and writes == 1`。分别核对内容、回执和刷新结果。禁止只检查状态码。

```javascript
await expect(article(prompt)).toContainText('回答未能通过核验')
await expect(article(prompt)).not.toContainText('PRIVATE')
const source = (await process(prompt)).getByRole('link', {name: /规程.txt/}).first()
await expect(source).toBeVisible()
```

- [ ] **确认失败。** `(cd web && npm run build) && node tests/e2e/chat_process.mjs`。现有夹具没有核验耗尽场景，预期缺少提示。用实际错误确认，不能靠脚本语法或缺依赖制造失败。
- [ ] **补合成场景。** 在测试进程将同一轮的核验先置为空，再返回越界序号。点击来源并核对原版本与页内锚点，刷新后仍能打开。撤权重开后断言 `await expect((await process(prompt)).getByRole('link')).toHaveCount(0)`，且历史和活动无过期标题。普通聊天、临时附件、导入续聊、阅读选段与关闭资料库作对照。
- [ ] **绿灯。** `pt tests/test_native_acceptance.py` 及上面的浏览器命令退出 0。按用户动作核对每项结果。若失败，回到所属工单补复现，不改断言迁就产品。
- [ ] **提交。** 先在进度文档记录定向结果和待跑项，`save_task 'test: exercise grouped delivery and safe fallback through chat'`。
- [ ] **整体验收。** 在隔离终端按下表顺序逐条执行。分别记录命令、SHA、退出码、耗时、通过、失败、跳过和首个错误。单项失败仍检查其他独立项。

| 命令 | 通过条件 |
|---|---|
| `make check` | Python 和前端检查通过，逐列跳过项 |
| `make check-evals` | 退出 0，含 Chromium 四题一致性检查 |
| `make e2e` | Playwright 和 Makefile 各附加场景均通过 |
| `node tests/e2e/chat_process.mjs` | 新增失败交付、刷新和撤权断言均执行 |
| `node tests/e2e/workflow_integration.mjs` | 原工作流入口通过 |
| `git diff --check d779fb5 HEAD` | 无输出、退出 0 |

- [ ] **交接。** 按设计第 6 节逐行登记结果，补记剩余未定位项与仅模拟的路由。只按路径提交进度文档，复查 `git status -sb` 和差异。回退时停止新任务，保留候选库与回执，在隔离副本用起点代码及同版本快照核对。禁止旧程序重放新组、覆盖工作区或真实库。
- [ ] **待另行授权的真实复测。** 停在离线交接。确认路由、接收方、隔离环境和剩余金额后才可复测 F04、F01、B04、B03、B06、B01、C05 和原来通过的对照题。记录每次首试、纠正、执行结果、交付、调用量及费用。单列与原批次不可比之处，不能用定向题推算整套通过率。
