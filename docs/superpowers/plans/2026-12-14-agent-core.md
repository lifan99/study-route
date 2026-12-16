# StudyRoute 通用 Agent 核心与任务执行 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让用户能在普通聊天委托多步任务、随时纠正方向、中断后安全继续，并独立核实每项实际成果。

**Architecture:** 一个通用循环接收原生工具提议，运行层负责独占执行、预算、许可、检查点及对账。领域服务给出可验证的事实，模型核对原始目标，系统据回执交付。候选通过同一活动入口隔离验证，随后一次切换产品、测评和界面。

**Tech Stack:** Python ≥3.12、SQLite FTS5、Pydantic 2、FastAPI、HTTPX、React 19、TypeScript、Node.js ≥22.13.0、pytest、Playwright。

**Spec:** [已确认的设计与四项默认做法](../specs/2026-12-14-agent-core-design.md) · `5981b921e50e812487e730b43453eab60af12e43` · 2026-12-14。设计文件保留评审时的原文，本计划记录其后用户确认。实施者先通读两份文档。所有复选框起始未勾选。

## Global Constraints

- 从包含本计划的本地提交起步。单一核心，首版每步只受理一个原生调用。原生工具不可用时允许普通聊天，不执行正文指令，不自动换接收方。引擎保持 2，本计划把普通聊天工具协议从 3 升到 4，独立于每个工具的版本。
- 入口保留 `POST /api/projects/{project_id}/runs/activity`、原请求回执、临时附件、导入续聊、阅读选段、普通聊天及关闭资料库。界面称「资料库」。`source_library` 管选择与范围，`materials` 管原件、版本、段落和索引。
- 任务总额默认 8 次模型调用、2 次本地搜索、4 次外部调用、12 次工具行动。沿用单阶段 8,000、单回合 48,000 输出 token 上限。显式提高任务上限后分段释放。用户限额、渠道和回合硬上限同时生效，收尾及必要核验先预留。
- 同一会话一个主任务。主动暂停和停机重开等用户继续。只有因插队而暂停且权限、选择和接收方未变时才自动接回。范围收紧立即生效，新增授权不能跨任务继承。
- 同一无进展原因只做一次针对性修正。复合任务核对原请求，保留有效成果。覆盖、删除和已交付文件的新修订分别按对应目标及版本确认。普通追问不等于答题、批准或扩权。
- 运行回执、可见成果和可再次发送的证据各自核验。未知效果先对账，费用不明停发。不得因重试、局部重算、模型换标识或恢复重写已生效操作。
- 首条专项实接「继续待答题」。不重写其余专项、不新增同义工具、不改资料存储、不建立第二个执行引擎。公共工具契约若必须破坏性调整，先列出调用方、影响与回退办法并报告冲突。
- 只用临时库、合成资料、固定模型和回环网络。禁止真实用户库、付费请求、推送、合并和部署。旧报告可读可导出，禁止跨协议重发。真实模型效果须另行授权验证。

## Review Focus

1. R1　模型在第二轮复用上一次调用 ID，甚至换成删除。拒绝冲突，不执行，已产生的用量仍入账。T01、T05、T10。
2. R2　插队期间把接收地址换掉再换回，或关掉权限后又开启。旧任务不得靠显示名称或当前布尔值自动接回。T04。
3. R3　两个动作读取同一目录后只修改其中一份文件，另一份同时被撤权。只解释本次真实效果，绝不豁免整个目录。T06。
4. R4　模型只登记了“追加”，漏掉原文“再整理计划”。即使清单全绿也不能报整体完成或重复追加。T09。
5. R5　会话超过 30 条，原等待卡在上一页，另一标签页已取消任务。首屏仍读服务端队列，旧卡不能批准新写入。T12、T15。

---

## 执行地图

这些任务共用一组回执、调用协议和最终切换点。按下表分段独立验收，只有最后一个提交可作为切换候选。编号标记依赖关系，避免多个人同时改一个文件。文内 `db` 为同一 SQLite 事务的 `Connection`，`pid/sid/tid` 表示工作区、会话、运行回合，`task_id` 可对应多个 `tid`。

| 阶段 | 文件归属与边界 | 可交付的结果 |
|---|---|---|
| T01–02　模型 | `agent/native.py` 负责报文，`agent/model.py` 复用传输，`agent/chat_model.py` 负责能力选择 | 固定接口完成一次原生往返，文本不能触发工具 |
| T03–05　运行 | `runtime/tasks.py` 保存队列和目标，`runtime/task_commands.py` 处理修订，`runtime/task_budget.py` 聚合现有账本 | 两个工作进程也只有一个执行者，恢复不刷新额度 |
| T06–09　成果 | `activities/tool_scope.py` 复核持续许可，`activities/task_inputs.py` 管依赖，`tools/catalog.py` 约束结果，`agent/completion.py` 判定缺项 | 先读再写能交付，撤权仍受阻，可发现已知缺项 |
| T10–12　实接 | `agent/loop.py` 做决策，`activities/chat_turn.py` 承接活动，`activities/learning_handoff.py` 接专项，`api/activity_views.py` 暴露命令 | 隔离实例走真实聊天入口、专项交接和恢复 |
| T13–14　评测 | `evals/transport.py` 检查原生请求，`evals/observations.py` 和 `evals/probes.py` 负责证据及可比性 | 新轨迹可测，旧批次只读，失败归因可核 |
| T15–17　切换 | `web/src/study/` 呈现同一任务，`tests/e2e/` 验证交互，`app.py` 和 CLI 统一装配 | 浏览器走通后移除旧执行路径，形成可回退本地候选 |

### 执行前的隔离与命令

- [ ] 从包含本计划的提交准备独立开发工作树，记录 `git rev-parse HEAD` 与 `git status --short --branch`。核实下列祖先检查通过。不要在旧验收工作树开发。缺依赖时按仓库锁文件在新树建立本地环境，确认包加载路径后再跑基线。
- [ ] 在 WSL Ubuntu 的仓库根使用 Bash。预先配置 Node 和 Chromium 及 Linux 运行库，浏览器缓存需在切换 HOME 前定位。不要继承真实密钥、资料路径或外部服务。仅在缺开发环境时执行下列安装命令。

```bash
git merge-base --is-ancestor 5981b921e50e812487e730b43453eab60af12e43 HEAD
python3 -m venv .venv
.venv/bin/python -m pip install -c requirements-dev.lock -e '.[dev]' -e ./packages/rag-tool
(cd web && npm ci)
```

- [ ] 用下列命令核对基线。预期模块取自当前工作树、FTS5 可用、30 项通过。该数字只描述切换前的用例。环境错误不能充当行为测试的红灯。

```bash
unset ZHIBU_LIVE_MODEL_TEST ZHIBU_MODEL_API_KEY ZHIBU_MODEL_BASE_URL ZHIBU_MODEL ZHIBU_MODEL_ROUTES ZHIBU_SEARXNG_URL OPENAI_API_KEY DEEPSEEK_API_KEY QWEN_API_KEY
export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}"
export HOME="$(mktemp -d)" PATH="$PWD/.venv/bin:$PATH"
export ZHIBU_DATA_DIR="$HOME/data" TMPDIR="$HOME" PYTHONNOUSERSITE=1
node --version
python -c 'from pathlib import Path as P; import study_route,rag_tool,sqlite3; assert all(P(m.__file__).resolve().is_relative_to(P.cwd()) for m in (study_route,rag_tool)); assert sqlite3.connect(":memory:").execute("select sqlite_compileoption_used(?)",("ENABLE_FTS5",)).fetchone()[0]'
python -m pytest -q tests/test_tool_budget.py tests/test_general_agent_flow.py tests/test_workspace_writes.py::test_own_read_then_overwrite_preserves_receipt_no_reuse tests/test_workspace_save_as.py::test_repeated_save_after_save_as_answers_from_the_only_receipt
```

**任务读法。** 每项测试块是具名断言摘录，按给出的输入从实际响应、数据库或捕获请求取局部变量，省略重复装配。首个用例单跑红灯，补齐该项其余用例后再实现。复用 `tests/chat_activity_client.py` 的 `chat_client`、`tests/test_activity_runs.py` 的 `submit/observed`、`tests/test_workspace_files.py` 的 `seed`、`tests/test_workspace_writes.py` 的 `routine` 和临时目录。文件清单从仓库根展开。同一行标注目录前缀时，该行文件相对此目录。所有绿灯要求退出码 0、指定测试已执行且无意外跳过。每项变更公开模型时同步用 `node web/scripts/check-api.mjs --write` 生成类型并运行无参数检查。提交前用 `git add --` 加上 Files 所列实际改动路径，执行 `git diff --cached --check` 和 `git diff --cached --name-only`，确认无夹带、无样本数据库及凭据。

**实施顺序。** 若新接口尚未定义，在测试函数内导入，确认失败对应所需接口。切换步骤前不发布中间提交，协议 4 只在隔离候选中启用。

### Task 1: 模型只接受合法的单个原生动作

**Files:**　T01 · 依赖 基线
- Create: `src/study_route/agent/native.py`
  - `tests/test_native_protocol.py`
- Modify: `src/study_route/` 下的 `agent/model.py`、`agent/turn_gateway.py`
- Test: `tests/test_native_protocol.py`

**Interfaces:**
- Consumes: `ToolCatalog.describe(view:TurnView) -> tuple[ToolSpec, ...]`，`model._parse_envelope(raw:bytearray, *, strict:bool) -> tuple[dict,bool]`
- Produces: `agent/native.py 的 NativeCall(call_id:str,name:str,arguments:dict)、NativeText(text:str)、decode(choice:dict, visible:tuple[ToolSpec,...], seen:frozenset[str]) -> NativeCall | NativeText`

- [ ] **1. 先写失败测试**　构造完整响应。call 是参数为 {} 的 kb_files 调用 c1，text 是正文中的伪动作。另测空 ID、参数重复键、非对象、未知名、截断和两项调用。

```python
# test_one_call_only
assert decode(call, specs, frozenset()) == NativeCall("c1", "kb_files", {})
assert isinstance(decode(text, specs, frozenset()), NativeText)
for bad in malformed:
    with pytest.raises(ModelFailure):
        decode(bad, specs, frozenset())
# test_reused_id_cannot_change_operation  R1
with pytest.raises(ModelFailure):
    decode(delete_using_c1, specs, frozenset({"c1"}))
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/test_native_protocol.py::test_one_call_only`。预期失败，缺少原生解码入口或合法调用仍被旧 stop 检查拒绝。

- [ ] **3. 实现**　在 native.py 校验 function 类型、唯一 ID、可见工具、结束原因和严格对象参数，拒绝非有限数。工具专属校验复用 bind，未绑定不得执行。正文与调用共存只取合法调用，说明文字不得交付。

- [ ] **4. 实现**　在 model.py 将用量提取放在动作判定前。保留 complete 的既有结构化回答契约，原生响应只有一个解码入口，错误映射到固定类别并丢弃原始参数。

- [ ] **5. 验证**　`python -m pytest -q tests/test_native_protocol.py tests/test_trace_calls.py`。须全过。

- [ ] **6. 本地提交**　`git commit -m "Decode one authorized native proposal without parsing prose"`。

### Task 2: 接入原生往返和普通聊天能力边界

**Files:**　T02 · 依赖 T01
- Create: `tests/` 下的 `native_chat.py`、`test_native_gateway.py`
- Modify: `src/study_route/` 下的 `agent/native.py`、`agent/model.py`、`agent/chat_model.py`、`api/chat_settings.py`、`runtime/tool_budget.py`、`activities/chat_settings.py`
  - `tests/` 下的 `chat_activity_client.py`、`test_chat_tool_planning.py`
- Test: `tests/test_native_gateway.py`

**Interfaces:**
- Consumes: T01 decode，`ModelGateway.route_id、ChatModelGateway.stage`，`httpx.MockTransport`
- Produces: `native.messages(history:list[dict], pairs:list[tuple[NativeCall,dict]]) -> list[dict]`，`ChatModelGateway.decide(packet:dict, *, max_tokens:int, before_send:Callable, on_usage:Callable) -> dict`，`tests/native_chat.py 的 NativeScript(replies:list[dict])，记录 requests`，`runtime/tool_budget.py 定义 NATIVE_TOOL_PROTOCOL = 4，T17 前不改默认值`

- [ ] **1. 先写失败测试**　用同一次只读调用 c1 与其结果录制两次 HTTP 请求。另测无工具问候、工具被拒、取消、模型设置改变和消息中伪造函数。

```python
# test_round_trip
assert sent[0]["tools"][0]["type"] == "function"
assert sent[1]["messages"][-1]["tool_call_id"] == "c1"
assert sent[1]["messages"][-1]["role"] == "tool"
# test_text_only_and_unknown_route
assert "tools" not in greeting and effects == []
assert (tool_job_state, automatic_retries) == ("waiting_model", 0)
assert not fabricated_success and cancelled_new_calls == 0 and invalid_args_executions == 0
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/test_native_gateway.py::test_round_trip`。预期失败，请求仍只含 JSON 响应模式或缺少与 c1 对应的工具消息。

- [ ] **3. 实现**　将 model.complete 的单次 HTTP 发送提取为共用传输，保留超时、目标校验、预算钩子与用量。decide 用已授权的工具声明、自动选择和可支持时禁并行。用 T01 解码，返回内部 dict，禁止回退到文本动作。

- [ ] **4. 实现**　在 chat_model.py 加 supports_native(route_id:str, model:str, config_revision:str) -> bool。在 activities/chat_settings.py 以三元组登记显式兼容验证记录，配置变更后失效。只认可有对应合成往返、直接答复、错误拒绝、用量、取消证据的配置。未验证时只提供直接答复，工具任务待选模型。检查能力不得主动付费。

- [ ] **5. 实现**　用 NativeScript 替换测试的 HTTP 返回端，实际走网关和消息配对。历史不可安全重组时只用经复核的任务事实重新决策。对仅有解释文字但声称已保存的返回，验证没有成功状态或效果卡。

- [ ] **6. 验证**　`python -m pytest -q tests/test_native_gateway.py tests/test_chat_reasoning.py`。须全过。

- [ ] **7. 本地提交**　`git commit -m "Exercise native model turns and text-only boundaries over mock HTTP"`。

### Task 3: 建立任务身份与会话独占执行权

**Files:**　T03 · 依赖 基线，可与 T01–02 分开验证
- Create: `src/study_route/runtime/tasks.py`
  - `tests/test_task_queue.py`
- Modify: `src/study_route/` 下的 `runtime/store.py`、`runtime/service.py`、`runtime/worker.py`、`activities/runtime_bridge.py`、`activities/chat_context.py`
- Test: `tests/test_task_queue.py`

**Interfaces:**
- Consumes: `TurnService.admit_locked、claim、reap_expired`，`store.owns`，`ActivityProjection.prior/reserve`
- Produces: `runtime/tasks.py 的 admit(db,pid:str,sid:str,request_id:str,tid:str,snapshot:dict) -> str，claimable(db,tid:str) -> bool，snapshot(db,pid:str,task_id:str) -> dict`

- [ ] **1. 先写失败测试**　两个连接交错认领同一会话的 A、B 和另一会话的 C。重发相同 request_id，再改会话重发。模拟停机后重开数据库。

```python
# test_one_owner_per_session
assert first_task == replay_task
assert eligible == {"A", "C"} and active_count_for_session == 1
assert changed_session_status == 409
# test_restart_needs_resume
assert (claimed_before_resume, model_sends) == ([], 0)
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/test_task_queue.py::test_one_owner_per_session`。预期失败，两个同会话回合都能被领走或重开后自行执行。

- [ ] **3. 实现**　由 store.migrate 建 agent_tasks 和 agent_task_turns，保存目标修订、队位、暂停原因、会话、授权快照引用、执行代次及回合关联。以项目和 request_id 沿用原去重，校验会话及载荷。无会话的独立请求按任务隔离。现有库添加表及索引，不给旧消息编造任务。

- [ ] **4. 实现**　在原 BEGIN IMMEDIATE 中用部分唯一索引限制每个工作区会话一个活跃主任务。认领、排队、释放和投影原子更新，等待卡保留主位。入队冻结授权上限，获执行权才装配当时可见的已完成历史。

- [ ] **5. 实现**　区分同进程换租约与停机重开。用正在续约的实例租约标识区分并存 worker 和完整停机。对前次实例已失租约的原生任务设置需继续标记，包括原排队项。已发送未知项先待对账，原有非聊天任务不改变认领规则。

- [ ] **6. 验证**　`python -m pytest -q tests/test_task_queue.py tests/test_runtime_kernel.py tests/test_runtime_crash.py`。须全过。

- [ ] **7. 本地提交**　`git commit -m "Persist task identity and serialize session claims across workers"`。

### Task 4: 插话、暂停、取消和优先切换

**Files:**　T04 · 依赖 T03
- Create: `src/study_route/runtime/task_commands.py`
  - `tests/test_task_commands.py`
- Modify: `src/study_route/` 下的 `runtime/contracts.py`、`runtime/service.py`、`runtime/worker.py`、`runtime/interactions.py`、`activities/chat_context.py`、`activities/tool_scope.py`、`activities/chat_settings.py`、`source_library/selection.py`
- Test: `tests/test_task_commands.py`

**Interfaces:**
- Consumes: T03 snapshot/claimable，`store.owns`，`interactions.accept`，已有 runtime_commands
- Produces: `TaskCommand(task_id:str,command_id:str,expected_revision:int,kind:str,text:str|None,other_task_id:str|None,selection:dict|None,limits:dict|None)`，`task_commands.apply(db,pid:str,cmd:TaskCommand) -> dict，boundary(db,tid:str,generation:int) -> dict`

- [ ] **1. 先写失败测试**　A 正在等确认，B 插队。分别用原配置、变更后恢复同名地址、关开权限、主动暂停、停机重开五种方式接回。并发投递解释、取消、迟到调用和旧卡。

```python
# test_preemption_rechecks_epoch
assert resumed == [True, False, False, False, False]  # R2
assert sends_after_route_change == 0
# test_old_confirmation_and_late_result
assert stale_status == 409 and writes_after_cancel == 0
assert late_usage_recorded and not late_result_published
assert ordinary_followup_approvals == 0 and clarified_before_write
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/test_task_commands.py::test_preemption_rechecks_epoch`。预期失败，修改接收方后仍能继续，或普通消息误走批准分支。

- [ ] **3. 实现**　在 contracts.py 定义 explain/amend/pause/resume/prioritize/cancel 命令。按任务、命令 ID 及载荷去重，先返回相同回执再查修订。不同载荷或陈旧卡片报冲突。解释只给简短的操作理由，不改目标，修订使不再适用的确认失效。

- [ ] **4. 实现**　在下一次决策、外发及提交前调用 boundary。插队先等安全落点再转移执行权。保留主动暂停、插队、重启、授权变化四类原因。接回比较接收方身份、选择、授权修订和额度。接收方、选择或权限变化先保持暂停并展示差异，明确授权后才继续。复用设置与资料库修订，缺少单调序号的配置在写事务内递增。

- [ ] **5. 实现**　取消与撤权先封住新动作。失去租约者只可结算或对账。对本任务同一来源单纯换版交给 T07。解释、补充、独立新任务不确定且影响写入时先澄清。

- [ ] **6. 验证**　`python -m pytest -q tests/test_task_commands.py tests/test_tool_waits.py tests/test_activity_native.py`。须全过。

- [ ] **7. 本地提交**　`git commit -m "Apply user interventions only at safe task boundaries"`。

### Task 5: 任务预算、分段执行与迟到用量

**Files:**　T05 · 依赖 T02–04
- Create: `src/study_route/runtime/task_budget.py`
  - `tests/test_task_budget.py`
- Modify: `src/study_route/` 下的 `runtime/tool_budget.py`、`runtime/ledger.py`、`runtime/gateway.py`、`runtime/service.py`、`runtime/tasks.py`
- Test: `tests/test_task_budget.py`

**Interfaces:**
- Consumes: T03 任务回合关联，`ledger.Limits、spent、action_counts`，`Execution._cap/_send/_usage`
- Produces: `task_budget.remaining(db,task_id:str) -> Limits，reserve(db,tid:str,step:str,attempt:int,units:dict) -> bool，settle(db,tid:str,step:str,attempt:int,usage:dict | None) -> None`

- [ ] **1. 先写失败测试**　默认任务用完 6 次模型调用，需回复和核验。另设显式 12 次的跨回合任务，模拟错误响应、重复结算和未知费用。

```python
# test_reserve_final_and_verify
assert defaults == (8, 2, 4, 12, 8000, 48000)
assert not extra_exploration and final_allowed and verify_allowed
# test_split_and_charge_once
assert calls_after_eight == 4 and invalid_response_charged_once
assert (unknown_held, new_sends) == (True, 0)  # R1
assert failed_call_id_charged and charged_microunits <= authorized_ceiling
assert (no_price_sends, duplicate_attempt_charges) == (0, 0)
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/test_task_budget.py::test_reserve_final_and_verify`。预期失败，续跑导致预算恢复或用完收尾预留。

- [ ] **3. 实现**　任务总额记在 T03 任务上，按任务下全部回合聚合，扩展既有调用预留明细。按回合、步骤和跨租约单调递增的物理尝试号去重。reserve 在原写锁内检查已用、未结、新预留和收尾之和，按类别记行动、外发和搜索。

- [ ] **4. 实现**　stage_cap 支持 decide 阶段。预留最后答复一次，需核验再留一次。只有新增证据、子目标完成或阻塞解除才释放下一段。单回合有余量也不得超任务限额。额度耗尽只显示已证实结果。

- [ ] **5. 实现**　可选金额用整数微元，设置金额上限而缺价格，或有待核费用时停发。错误和迟到响应计实际用量，未知保留预留，明确未发送才全额释放。评测仍独立限额。为每个物理请求预留最大输入、输出和对应费率的保守上界，账单未知与零元区分。

- [ ] **6. 验证**　`python -m pytest -q tests/test_task_budget.py tests/test_tool_budget.py tests/test_chat_stage_ledger.py`。须全过。

- [ ] **7. 本地提交**　`git commit -m "Account for attempts across task turns and protect settlement capacity"`。

### Task 6: 已生效操作独立交付，修复先读后写

**Files:**　T06 · 依赖 T03–05
- Create: `src/study_route/activities/effect_visibility.py`
  - `tests/test_committed_results.py`
- Modify: `src/study_route/` 下的 `runtime/effects.py`、`workspace_files/store.py`、`workspace_files/writes.py`、`activities/tool_scope.py`、`activities/chat_visibility.py`、`activities/chat_turn.py`、`activities/progress.py`
  - `tests/test_workspace_writes.py`
- Test: `tests/test_committed_results.py`

**Interfaces:**
- Consumes: `effects.commit_once/receipts`，`workspace_files.store.input_refs/check_refs`，`ChatGateway.checked_sources`，T03 任务身份
- Produces: `effect_visibility.project(db,pid:str,tid:str,effect_id:str) -> dict`，`tool_scope.active_refs(db,tid:str,refs:tuple[str,...]) -> tuple[str,...]`

- [ ] **1. 先写失败测试**　用 seed 建进度.md，四条路径为直接、列目录、读文件、检索后读取。初始内容为“复习数组”加换行，在文件末尾追加“复习链表”加换行。另测先列后删、冲突另存、提交后崩溃和模型拒答。

```python
# test_append_visible_once
assert (version, commits, can_open) == (2, 1, True)
assert body == "复习数组\n复习链表\n"
assert old_body_absent and old_citations_absent
# test_sibling_revoked_in_same_listing  R3
assert not sibling_sent and not hidden_target_leaked
# test_delete_and_save_as
assert draft_gone and final_unchanged and not deleted_link
assert original_unchanged and copy_name == "晨读-2.md" and copies == 1
# test_concurrent_edit_or_lost_response
assert not overwrote_external_version and pending_reconciliation and repeated_writes == 0
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/test_committed_results.py::test_append_visible_once`。预期失败，已有效果而活动显示 scope_changed，或旧版内容仍外发。

- [ ] **3. 实现**　在 commit_once 事务内关联行动、原目标版本、实际新版本或删除、回执与授权修订。仅认可本任务同目标、同原版本且已提交的连续效果。跨任务同路径、相同字节或仅有意图均不构成证明。

- [ ] **4. 实现**　保留历史记录。active_refs 只在确认不再依赖旧内容时移除被自身效果解释的精确旧引用，并从下次请求清除相应正文、目录项、引用和派生内容。当前许可、同目录其他依赖和访问标记仍由原检查复核。

- [ ] **5. 实现**　project 分开返回 applied、visible、can_open、version 与获准展示的摘要。删除无链接，撤权隐藏名称，答复失败也交代已核实状态。修改 test_own_read_then_overwrite_preserves_receipt_no_reuse 的整轮失败预期，保留旧正文禁发、实际版本和次数断言，新增真实撤权对照。保留 OLD-SENSITIVE 不得进入后续请求的断言。

- [ ] **6. 验证**　`python -m pytest -q tests/test_committed_results.py tests/test_workspace_writes.py tests/test_workspace_save_as.py tests/test_tool_scope.py`。须全过。

- [ ] **7. 本地提交**　`git commit -m "Separate committed file facts from eligibility to resend prior inputs"`。

### Task 7: 根据实际证据局部重算与恢复

**Files:**　T07 · 依赖 T03、T04、T06
- Create: `src/study_route/activities/task_inputs.py`
  - `tests/test_task_inputs.py`
- Modify: `src/study_route/` 下的 `activities/tool_scope.py`、`activities/chat_context.py`、`activities/chat_visibility.py`、`activities/memory.py`、`activities/chat_web.py`、`runtime/tasks.py`、`runtime/effects.py`
- Test: `tests/test_task_inputs.py`

**Interfaces:**
- Consumes: T06 active_refs/project，`tool_scope.packet_refs/remember_inputs`，T04 boundary
- Produces: `task_inputs.record(db,tid:str,step:str,inputs:tuple[str,...],parents:tuple[str,...]) -> None，invalidated(db,task_id:str,changed:set[str]) -> set[str]`

- [ ] **1. 先写失败测试**　三份讲义 A、B、C 各有摘要，综合稿 M 已交付。仅替换 C，再分别撤权、换库、修改外部目标、移除依赖信息、重启。

```python
# test_only_changed_descendants
assert redo == {"C", "M"} and reused == {"A", "B"}
assert new_overwrites == 0 and needs_confirmation
# test_gap_or_revocation
assert restart_at == last_trusted_step and repeated_writes == 0
assert revoked_name not in outgoing and revoked_text not in visible
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/test_task_inputs.py::test_only_changed_descendants`。预期失败，所有步骤都重做或旧确认静默覆盖交付件。

- [ ] **3. 实现**　对最终裁剪后真正进入请求的窗口建边。以回合和步骤为键，记录版本、目录范围、网页快照、记忆和文件来源及上游步骤，复用原引用，禁止复制正文。

- [ ] **4. 实现**　按变化向下游求闭包。依赖缺失或有环退到可信位置，先核验有效成果和在途写入。原件变更只可重新计算任务内草案。替换已交付文件需新差异、新确认和新行动。用任务内唯一的 (tid,step) 编码边，禁止跨任务复用。

- [ ] **5. 实现**　不可用来源不给可见摘要或模型输入。相同工作区不同会话冲突用领域版本检查，不得只靠队列串行。

- [ ] **6. 验证**　`python -m pytest -q tests/test_task_inputs.py tests/test_model_history_scope.py tests/test_library_revocation.py`。须全过。

- [ ] **7. 本地提交**　`git commit -m "Invalidate only dependent results and require fresh revision approval"`。

### Task 8: 统一工具结果，区分目录、正文和操作回执

**Files:**　T08 · 依赖 T01、T06–07
- Create: `tests/test_tool_facts.py`
- Modify: `src/study_route/` 下的 `tools/catalog.py`、`tools/library_tools.py`、`tools/file_tools.py`、`tools/web_tools.py`、`tools/searches.py`、`tools/interaction_tools.py`、`activities/tool_steps.py`、`activities/chat_evidence.py`、`tools/memory_tools.py`
- Test: `tests/test_tool_facts.py`

**Interfaces:**
- Consumes: `ToolCatalog.describe/bind/execute`，BoundTool、ToolResult，`tool_steps.observe/fit_packet`，T07 record
- Produces: `在 tools/catalog.py 定义 ToolFact(kind:str,status:str,refs:tuple[str,...],data:dict,complete:bool)`，`ToolCatalog.fact(bound:BoundTool,result:ToolResult) -> ToolFact`

- [ ] **1. 先写失败测试**　kb_files 返回精讲 01、03 与浓缩 01、02、03，首屏不全、末屏完整。再用同句网页摘要、正文、教材、文件片段和只读探针。

```python
# test_listing_without_passage
assert (first.kind, first.complete, last.complete) == ("directory", False, True)
assert last.status != "empty" and len(body_citations) == 0
# test_source_kinds_and_probe
assert summary_cannot_cite_body and checked_page == 2
assert probe_starts == 1 and duplicate_scope_queries == 0
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/test_tool_facts.py::test_listing_without_passage`。预期失败，目录被当作没有依据，或摘要可以证明正文。

- [ ] **3. 实现**　由现有注册定义提供结果投影，通用默认值仅展示允许字段。目录依据文件清单、分页和截断判断完整度，结果是否为空独立于 refs。教材页、网页正文、文件切片、目录与操作效果各按领域规则验证。refs 保留可复核的依赖标识，不把它们都显示成引文。

- [ ] **4. 实现**　把页码、联网与文件判断移到对应领域适配器，保留原工具名、参数约束和可见条件。按实际送出窗口登记 T07 依赖。用 inspect_titles 探针和 SQL 计数验证新增工具无需增加核心分支或重复查询权限，外发前的授权复核仍保留。

- [ ] **5. 验证**　`python -m pytest -q tests/test_tool_facts.py tests/test_general_agent_flow.py tests/test_mixed_evidence.py tests/test_library_pages.py`。须全过。

- [ ] **6. 本地提交**　`git commit -m "Project typed result facts without treating directories as citations"`。

### Task 9: 核对原始用户目标与必要成果

**Files:**　T09 · 依赖 T06–08
- Create: `src/study_route/agent/completion.py`
  - `tests/test_goal_delivery.py`
- Modify: `src/study_route/` 下的 `runtime/tasks.py`、`runtime/interactions.py`、`tools/interaction_tools.py`、`activities/progress.py`、`agent/chat_model.py`、`runtime/store.py`
- Test: `tests/test_goal_delivery.py`

**Interfaces:**
- Consumes: T03 snapshot，T08 ToolFact，T06 可见效果，`interactions.set_plan`
- Produces: `completion.assess(goal:dict, facts:tuple[ToolFact,...], review:dict | None) -> Decision，Decision(state:str,missing:tuple[str,...])`，`tasks.revise(db,task_id:str,expected_revision:int,goal:dict) -> int`

- [ ] **1. 先写失败测试**　原话“追加一行，再整理计划”，第一次仅登记追加。核对时模型补报缺项。另测用户取消第二项、问候、无效标题、目录缺讲和文件成功后答复失败。

```python
# test_omitted_second_goal
assert original in final_input and decision.missing == ("整理计划",)  # R4
assert decision.state == "continue" and append_count == 1
# test_no_review_or_fake_success
assert no_review.state == "partial" and no_receipt.state != "complete"
assert greeting.state == "complete" and missing_lecture == "02"
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/test_goal_delivery.py::test_omitted_second_goal`。预期失败，计划打勾就报完成或问候被要求提供引文。

- [ ] **3. 实现**　在 tasks.py 保存原句、已接受修订、必要成果和验证方式。把计划步骤 ID、父步骤、预期成果和修订原因关联到原 set_plan 的修订号。模型可用原生 update_plan 修订显示步骤，不得删除业务约束或授权写入。第一项写入前校验目标，纠正标题不能吞掉有效行动。在 tools/interaction_tools.py 仅为复合目标注册 declare_goal，参数 items 对应 quote、kind、check 三个字符串的记录列表。用既有答复结构的可选 review 携带逐项结论和遗漏，模型信息不能单独证明交付。

- [ ] **4. 实现**　末次输入带原话、有效更正和已核实事实。复合任务或存在外部效果时要求语义复核。缺已知项返回 continue，需用户决定返回 wait，证据或额度不足返回 partial，全部核实才 complete。回答失败时展示独立回执。对模型两次漏项仍由独立样本判定。

- [ ] **5. 实现**　在首个外部效果前固化可确定的约束，保留依据和修订号。若原文受限，禁止把它发回模型，改为交付已验证部分。不能核对的新目标先澄清。无须计划的直接问答跳过登记，异常“依据不足”最多修正一次。

- [ ] **6. 验证**　`python -m pytest -q tests/test_goal_delivery.py tests/test_plan_annotations.py tests/test_chat_modes_grounding.py`。须全过。

- [ ] **7. 本地提交**　`git commit -m "Check user obligations independently of progress captions"`。

### Task 10: 把一套决策循环接到真实活动入口

**Files:**　T10 · 依赖 T01–09
- Create: `src/study_route/agent/loop.py`
  - `tests/test_agent_loop.py`
- Modify: `src/study_route/` 下的 `activities/chat_turn.py`、`activities/tool_steps.py`、`tools/searches.py`、`agent/chat_model.py`、`runtime/gateway.py`、`app.py`、`runtime/tool_budget.py`、`api/chat_settings.py`
  - `tests/chat_activity_client.py`
- Test: `tests/test_agent_loop.py`

**Interfaces:**
- Consumes: T02 decide、T04 boundary、T05 reserve、T07 record、T08 fact、T09 assess，`Execution.model(step,invoke,*,max_tokens,authorized) -> dict`
- Produces: `agent/loop.py 的 run(execution:Execution,request:StepInput,frozen:dict) -> Outcome，沿用 chat_turn.workflow(execution:Execution,request:StepInput) -> Outcome`

- [ ] **1. 先写失败测试**　经 chat_client 注入协议 4，在 runs/activity 提交问候、查询为空后改词、始终为空、先追加后整理、普通追问与暂停恢复。取实际发送序列和效果。

```python
# test_adapt_after_empty_then_stop
assert queries == ["链表", "单链表"] and empty_outcome != "complete"
assert success_after_change and direct_greeting_tools == []
# test_reopen_and_finish
assert committed == 1 and remaining_steps == ["整理计划"]
assert paired_once and old_request_replays == 0 and wait_preserved
# test_manual_cancellation
assert sends_after_cancel == commits_after_cancel == 0
# test_call_id_reused_across_turns  R1
assert first_read_count == 1 and conflicting_delete_count == 0
# test_only_current_grants
assert hidden_name not in model_bytes and deleted_link not in published_links
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/test_agent_loop.py::test_adapt_after_empty_then_stop`。预期失败，原入口拒绝协议 4，或发生空转、丢失缺项。

- [ ] **3. 实现**　仅在测试注入的网关上选用 4，沿用 chat_tool_protocol 注入点并使工具注册、可见性和 stage_cap 识别 4。让 chat_turn 加载冻结上下文，提供现有工具宿主、授权钩子、引用和发布服务。loop 不持有数据库连接，运行层在决策和实际发送前重新取边界。

- [ ] **4. 实现**　一次决策经 Execution.model 和 T02，再按 describe → bind → execute → fact 接回一个动作。记录同一任务见过的调用 ID。ask_user 进入原等待，update_plan 只修订计划，最终内容经 assess 与引用核验。

- [ ] **5. 实现**　运行层在命令、计划、工具、等待、对账和交付落检查点。用 restore 核对绑定，用 already_applied 加任务内行动身份核对同一用户意图、版本和目标，跨回合以实际效果 ID 复用回执。独立的新用户目标可再次操作。不能配对时用有效事实另起决策。

- [ ] **6. 实现**　按目标修订、缺项与原因累计无进展次数。一次有针对性的变更仍无进展就报告阻塞，继续独立工作。授权拒绝、未知效果、未知费用不试发。仅在明确未发送、问题可修正时才能再次发请求。

- [ ] **7. 验证**　`python -m pytest -q tests/test_agent_loop.py tests/test_goal_delivery.py tests/test_committed_results.py tests/test_task_commands.py`。须全过。

- [ ] **8. 本地提交**　`git commit -m "Drive chat through a single evidence-aware native decision loop"`。

### Task 11: 用继续待答题验证专项交接

**Files:**　T11 · 依赖 T04、T05、T10
- Create: `tests/test_task_handoff.py`
- Modify: `src/study_route/` 下的 `activities/learning_handoff.py`、`activities/runtime_bridge.py`、`activities/paths.py`、`api/chat_history.py`、`api/path_views.py`、`tools/interaction_tools.py`、`runtime/tasks.py`、`tools/searches.py`
  - `tests/test_learning_handoff.py`
- Test: `tests/test_task_handoff.py`

**Interfaces:**
- Consumes: T10 run，`learning_handoff.candidates/propose/resolve/home，paths.pending_issues，既有 learning_home 和提交检查`
- Produces: `learning_handoff.resume(db,pid:str,task_id:str,item:dict) -> dict`，以 resume_learning 注册待答交接，返回 state、issue_id、next、refs。仅接受 path、topic、session 三个可选字符串

- [ ] **1. 先写失败测试**　两条路径同题名，比较手动进入和聊天指定原题的记录。提示后继续、版本过期、取消、明确答题、重复点击分别验证。

```python
# test_one_pending_question
assert chat_issue == manual_issue == original_issue
assert parent_id == in_reply_to and hint_submissions == 0
assert explicit_submissions == 1 and child_spend == parent_delta
# test_stale_or_ambiguous_handoff
assert ambiguous_waits and stale_status == 409 and sends_after_cancel == 0
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/test_task_handoff.py::test_one_pending_question`。预期失败，只能从旧 plan 阶段取提议或手动路径丢失原题身份。

- [ ] **3. 实现**　在现有候选匹配中保留 session_id、question_id、issue_id、parent_id、paper_id、目标和资料版本。仅唯一有效的待答项可继续。运行中的任务用受控任务引用重查，不能伪造 completed 回合取旧链接。手动入口和消息链接都复核同一记录及当前可见性，旧已完成消息仍可读。

- [ ] **4. 实现**　在现有工具注册中声明输入、许可、等待、继续、取消和应交成果。给子步骤关联父任务并复用总账。保留原确认，显式答题才提交。交接完成只满足对应一项，未接入的流程不发布。

- [ ] **5. 验证**　`python -m pytest -q tests/test_task_handoff.py tests/test_learning_handoff.py tests/test_task_budget.py`。须全过。

- [ ] **6. 本地提交**　`git commit -m "Resume the same pending learning record from chat and manual entry"`。

### Task 12: 给会话提供可恢复的任务列表和命令

**Files:**　T12 · 依赖 T03–11
- Create: `src/study_route/api/chat_tasks.py`
  - `tests/test_task_api.py`
- Modify: `src/study_route/` 下的 `app.py`、`api/activity_views.py`、`api/chat_history.py`、`api/chat_settings.py`、`activities/progress.py`、`runtime/contracts.py`、`runtime/service.py`、`workflows.py`、`api/path_views.py`
  - `web/src/api/generated.ts`
  - `tests/test_api_contract.py`
- Test: `tests/test_task_api.py`

**Interfaces:**
- Consumes: T03 snapshot、T04 apply、T05 remaining、T06 project，`TurnService.admit_locked(db,project_id,req)，RunPage、ChatRuntimeStatus`
- Produces: `api/chat_tasks.py 的 task_routes(open_db:Callable,runtime:TurnService) -> APIRouter。相对 /api/projects/{project_id} 增加 GET /chats/{session_id}/tasks → TaskList 和 POST /chats/{session_id}/tasks/{task_id}/commands(TaskCommand) → TaskView`，`TaskView(task_id:str,revision:int,state:str,position:int|None,plan:list[dict],progress:list[dict],results:list[dict],missing:list[str],budget:dict,scope_diff:list[str],allowed:list[str])`

- [ ] **1. 先写失败测试**　用 TestClient 提交 31 条历史和一条待确认任务，A 页保留旧卡，B 页取消。另测请求重发、同名异项目、无权查看、预算修订、接收方变化与跨页恢复。

```python
# test_stale_card_is_not_authority
assert pending_id in server_task_ids and pending_id not in latest_30  # R5
assert (stale_status, writes) == (409, 0)
# test_isolated_task_and_receipt
assert original_task == replay_task and other_project_status == 404
assert secret_filename not in response_text and not resumed_without_consent
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/test_task_api.py::test_stale_card_is_not_authority`。预期失败，任务只能从最近消息推断或旧卡仍有权提交。

- [ ] **3. 实现**　任务路由注册在 /chats/{session_id:path} 兜底路径之前，明确限定所属项目、会话及路径和请求体的任务 ID。活动提交和 /runs/activity/receipts/{request_id} 关联同一 task_id。重复命令返回同一结果，写入确认仍走原交互接口并核对修订。

- [ ] **4. 实现**　workflows.py 与 progress.py 提供状态、成果和预算投影。旧回执缺任务字段也可读。金额显示预留上界和已知费用，未知时不写零。

- [ ] **5. 实现**　配置和继续请求可显式提交任务限额、许可选择与接收方修订。服务端重验并更新仅该任务的快照。生成公开类型并验证，前端不得自行拼装权限。selection 与 limits 只接受已声明字段，拒绝客户端提供的执行状态、价格与凭据。

- [ ] **6. 验证**　`python -m pytest -q tests/test_task_api.py tests/test_api_contract.py tests/test_runtime_bridge.py && node web/scripts/check-api.mjs`。须全过。

- [ ] **7. 本地提交**　`git commit -m "Expose revisioned session tasks and visible outcomes through the activity API"`。

### Task 13: 让评测和追踪识别原生往返

**Files:**　T13 · 依赖 T01–02、T05、T08、T10
- Create: `tests/evaluation/test_native_transport.py`
- Modify: `evals/` 下的 `transport.py`、`observations.py`、`preflight.py`、`profile.py`、`sandbox.py`、`capabilities.py`、`runner.py`、`revisions.py`
  - `src/study_route/` 下的 `tracing/calls.py`、`tracing/markers.py`、`tracing/redact.py`
  - `tests/evaluation/` 下的 `test_transport.py`、`test_sandbox.py`
  - `tests/test_trace_calls.py`
- Test: `tests/evaluation/test_native_transport.py`

**Interfaces:**
- Consumes: T01 decode、T02 messages、T08 ToolFact，`CallKey(turn_id,step,generation,attempt)，observations.dispatch/receipt，preflight.issues/inspect`
- Produces: `evals/transport.py 的 _decode(request:httpx.Request,route:Route,entry:str) -> tuple[_Body,Obj]`，`observations.native_events(packet:dict,reply:dict) -> tuple[dict,...]，只投影已净化的事件`

- [ ] **1. 先写失败测试**　录制合法往返、错配、孤立结果、重复 ID、嵌套敏感参数、不可见工具、被拒的提议、错误响应有用量、纯文本和独立评委请求。

```python
# test_native_pair_validation_before_send
assert (valid_sends, invalid_sends) == (1, 0)
assert proposals == 1 and executions == 0 and usage_charged
# test_trace_cannot_leak_nested_values
assert not any(x in exported for x in (key, private_body, raw_args, reasoning))
assert judge_unchanged and simulator_unchanged
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/evaluation/test_native_transport.py::test_native_pair_validation_before_send`。预期失败，只允许 system/user 两条消息或拒绝有效 tool_calls。

- [ ] **3. 实现**　按角色选择解码器。聊天核对工具定义和权限快照、消息次序、历史调用与唯一结果配对、路由、最大输出和预算。响应共用 T01 无副作用语法检查。保留专项、评委及模拟用户独立规则。

- [ ] **4. 实现**　以请求、任务修订、CallKey、脱敏调用关联值和行动标识串联提议、拒绝、实际开工、回执、证据窗口和交付。仅从实际执行记录计调用。无效响应保留用量，详细追踪也执行字段白名单。工具参数、正文和提供方原始 ID 不能进入报告。产品运行时不导入 evals。

- [ ] **5. 实现**　固定预检覆盖 T02 五项能力，评测批次冻结代码、协议、配置、模型、授权、价格、额度和样本摘要。原生配置只允许新批次，旧协议不续发。

- [ ] **6. 验证**　`python -m pytest -q tests/evaluation/test_native_transport.py tests/evaluation/test_transport.py tests/evaluation/test_sandbox.py tests/test_trace_calls.py tests/test_trace_store.py`。须全过。

- [ ] **7. 本地提交**　`git commit -m "Validate native pairs and trace actual dispatch without sensitive payloads"`。

### Task 14: 保持独立判分、补证和旧报告可读

**Files:**　T14 · 依赖 T08–10、T13
- Create: `tests/evaluation/test_native_diagnosis.py`
- Modify: `evals/` 下的 `evidence.py`、`product_reader.py`、`probes.py`、`diagnosis.py`、`checks.py`、`replay.py`、`export.py`、`report.py`、`report.js`、`recovery.py`
  - `tests/evaluation/` 下的 `fixed_model.py`、`reference_model.py`、`test_plan_observations.py`、`test_diagnosis.py`、`test_replay_export.py`
- Test: `tests/evaluation/test_native_diagnosis.py`

**Interfaces:**
- Consumes: T13 dispatch/receipt 和实际回执，`evidence.verified_observation(j,cid,call,events)、probes._gateway/_OnePassage、replay/export`
- Produces: `evals/diagnosis.py 的 classify(events:tuple[dict,...],delivery:dict) -> str，evals/probes.py 的 comparable(original_hash:str,rebuilt:bytes,matches:int) -> bool`

- [ ] **1. 先写失败测试**　用有 5 项、无正文引文的目录、已提交但回答失败、未采集事件、空检索、无实际调用、提前结束、工具失败、无效评委和脚本中断建独立样本。用两处同文和改一字的请求测试补证。

```python
# test_classify_original_observation
assert listing_count == 5 and citation_count == 0
assert reasons == ["unrecorded", "empty", "not_called", "early_stop",
                   "tool_failed", "judge_invalid", "script_interrupted"]
assert actual_writes == 1 and not complete_delivery
# test_incomparable_probe_and_legacy_export
assert comparable(digest, original, 1) and not comparable(digest, original, 2)
assert not comparable(digest, changed, 1) and (probe_sends, legacy_sends) == (0, 0)
assert old_report_readable and exported_rows == old_rows
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/evaluation/test_native_diagnosis.py::test_classify_original_observation`。预期失败，非空目录被当作无结果，或未知证据仍会发出补证。

- [ ] **3. 实现**　按实际请求中的目录项与片段分别计数。独立读取文件版本、差异、链接页、回执与交付物。分别标注首试、重复、提示后完成和失效样本，保留未测与原因未知，禁用自评成功替代真实验收。

- [ ] **4. 实现**　只在隔离合成数据上复建原阶段。授权、原请求字节的 SHA-256和唯一证据窗口同时匹配才可补证，已见证据标重复。历史批次仅查看和导出，拒绝恢复发送。

- [ ] **5. 实现**　迁移固定模型和参考模型到原生信封，保持题库、判分条件、原失败样本和固定对照一致。报告明确协议与程序变量，不能把所有差异归给模型。

- [ ] **6. 验证**　`python -m pytest -q tests/evaluation/test_native_diagnosis.py tests/evaluation/test_diagnosis.py tests/evaluation/test_plan_observations.py tests/evaluation/test_replay_export.py tests/evaluation/test_report.py tests/evaluation/test_regression.py`。须全过。

- [ ] **7. 本地提交**　`git commit -m "Keep independent delivery evidence and refuse incomparable replays"`。

### Task 15: 让聊天页能插话、看成果和恢复任务

**Files:**　T15 · 依赖 T11–12
- Create: `web/src/study/TaskPanel.tsx`
  - `web/tests/browser/agentTasks.spec.ts`
- Modify: `web/` 下的 `src/api/client.ts`、`src/settings/Settings.tsx`
  - `web/src/study/` 下的 `ChatThread.tsx`、`ChatMessage.tsx`、`ChatHome.tsx`、`ToolProgress.tsx`、`chatSubmission.ts`、`runProgress.ts`、`useRunProgress.ts`、`StudyHome.tsx`、`QuestionHint.tsx`
- Test: `web/tests/browser/agentTasks.spec.ts`

**Interfaces:**
- Consumes: T12 TaskList、TaskView、TaskCommand 和已有工具响应接口，T11 learning_home
- Produces: `client.ts 的 listTasks(pid:string,sid:string):Promise<TaskList> 和 commandTask(pid:string,sid:string,cmd:TaskCommand):Promise<TaskView>`，`TaskPanel({items,onCommand}:TaskPanelProps):React.JSX.Element，TaskPanelProps 包含 items:TaskView[] 与 onCommand:(cmd:TaskCommand)=>Promise<void>`

- [ ] **1. 先写失败测试**　Playwright 通过既有页面路由与模拟 API 构造 31 条历史、待确认卡、另一标签页取消、撤权、重试和接收方变化。

```typescript
// queue survives reload
await page.reload()
await expect(page.getByText('等待确认', {exact: true})).toBeVisible() // R5
await expect(page.getByRole('textbox').first()).toBeEnabled()
// stale card and hidden file
await expect(page.getByText('已取消', {exact: true})).toBeVisible()
expect(writeRequests).toHaveLength(0)
await expect(page.getByText('受限.md')).toHaveCount(0)
// changed recipient needs a choice
expect(automaticSends).toBe(0)
```

- [ ] **2. 确认红灯**　`(cd web && npm run test:browser -- tests/browser/agentTasks.spec.ts -g "queue survives reload")`。预期失败，刷新后队列消失或忙碌时无法输入。

- [ ] **3. 实现**　让 ChatThread 首屏和重连按会话取服务端队列，独立于历史分页。按 request_id 对账，多条未定命令各自恢复。任务面板按 task_id 更新，忽略过时响应，遇 409 刷新并保留未提交文字。

- [ ] **4. 实现**　区分解释、补充、改目标、新任务、插队、暂停、继续和取消，按允许的动作呈现。分列计划、实际操作、成果、缺项和可打开链接。普通聊天无多余进度卡，文字模型提示能力边界。

- [ ] **5. 实现**　显示接收方、选择变化及任务额度，区分调用量、计费上界与实际费用。授权调整要明确作用于哪个任务。继续原题与手动入口指向同一记录，提示与提交答案按钮独立。

- [ ] **6. 验证**　`(cd web && npm run check && npm run test:browser -- tests/browser/agentTasks.spec.ts tests/browser/toolProgress.spec.ts tests/browser/chatStatus.spec.ts tests/browser/learning.spec.ts)`。须全过。

- [ ] **7. 本地提交**　`git commit -m "Show authoritative task progress and scoped intervention controls"`。

### Task 16: 隔离环境从消息框走到原页和文件

**Files:**　T16 · 依赖 T10–15
- Create: `tests/test_native_acceptance.py`
- Modify: `tests/e2e/` 下的 `general_tools.mjs`、`general_tools_fixture.py`、`chat_process.mjs`、`chat_process_server.py`、`learning-handoff.mjs`、`chat_web_fixture.py`、`chat_web_workflow.mjs`、`integration_fixture.py`、`test_migration_workflows.py`、`evaluation_entry.mjs`
  - `tests/evaluation/` 下的 `test_parity.py`、`test_regression.py`
- Test: `tests/test_native_acceptance.py`

**Interfaces:**
- Consumes: T02 NativeScript、T10 workflow、T12 TaskView、T15 TaskPanel，`tests/evaluation/fixed_model.py 和 evals/chat.py 的 Chat`
- Produces: `tests/test_native_acceptance.py 的 test_delivery_from_activity(tmp_path:Path) -> None`，浏览器与批跑各自持有独立的合成数据库，按可观察结果对照

- [ ] **1. 先写失败测试**　从同一初态分别走真实 HTTP、构建后的聊天页和离线评测。先建专门回归“追加一次、第三份读不到、恢复并重算”，再跑下方矩阵。

```python
# test_delivery_from_activity
assert (version, actual_writes, waiting_for) == (2, 1, ["C"])
assert visible_receipt and recomputed == {"C", "M"} and repeated_writes == 0
# test_page_and_artifacts
assert (code, opened_page, last_room) == ("MICA730", 2, "B617")
assert missing == ["02"] and textbook_page == 42 and downloaded == stored_bytes
# test_extension_is_local
assert probe_executions == 1 and extra_permission_queries == 0
# test_ordinary_inputs
assert chat_ok and attachment_ok and import_ok and selection_ok
assert library_off_after_reload and unauthorized_refs == [] and unrelated_writes == 0
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/test_native_acceptance.py::test_delivery_from_activity`。预期失败，跨回合恢复遗漏交付、发生重复写入或网页仍发送旧动作格式。

- [ ] **3. 实现**　固定模型只替换外部响应，保留真实 UI、worker、路由、数据库、文件与解析。先用注入协议 4 的隔离装配，禁用非回环网络，模型与网页使用本地桩。按下表逐组演示，核对发送次数、旧正文缺席、磁盘字节和事件链。

- [ ] **4. 实现**　扩展浏览器对照到刷新、撤权和旧卡。检查页面发出的活动请求及 GET 回执与独立批跑的目标一致。强制 Chromium 运行 F01、A03、D01、H02，保留一般流程、学习提示和提交重试。

- [ ] **5. 实现**　单独审查只读探针的改动面与 SQL 记录。加入它仅需工具定义、注册、事实投影和测试。若循环、权限 SQL 或领域读取出现同义分支，回到 T08 修正。

#### T16 验收矩阵

每行用独立测试实例。至少留存任务修订、实际调用数、可见回执、产物摘要和预期差异。复用 `evals/bank/v1.jsonl`、`evals/bank/materials.json`、`evals/bank/rubrics.json` 的合成输入与已发布断言，不因换协议改答案。

| 流程 | 验收证据 |
|---|---|
| A01、A02、A05 和普通入口 | 问候直答，要求等候时不提前做，只分析时不写。分别验证附件、导入续聊、阅读选段和关库刷新。文字模型不出现虚构工具成果 |
| B01、D02、F02 | 第 33 份讲义第 2 页签到码 MICA730，点击实际打开该页。翻到末份记录读出 B617。完整目录可判精讲缺第 02 讲，首屏不得下此结论 |
| C05、E04、F01、F04、F06 | 仅发送获准的公开查询，个人与工作区偏好不串用。教材第 42 页与固定网页正文分别可核。逐项下载并比对文件，三份变更合并无漏项 |
| D03、D04、D05 与故障变体 | T06 四种追加均得到同一字节。另存保留原件，列目录后删除经确认且只删草稿。模拟提交后断网、回答失败与重复确认，重开无重复 |
| G01、G02 与另设先引用再覆盖 | 核验修订范围和未改内容，另跑原始先读变体，正式题不替代它。外部先改、两工作区切换、同目录撤权、关库、第三份换版各自验证 |
| 任务与专项 | 双客户端插话、插队、改回原接收方、待确认、停机、未结费用和租约过期分别过 T03–07 断言。提示不代提交，批准不代答题，旧卡不可复用 |
| 独立归因 | 模型漏登再修复、连续漏登、程序早停、无效评委、模拟用户中断分开报告。新工具不改核心。旧报告可导出，跨协议重放零发送 |

以上 16 个题号是固定对照子集，另用独立变体排查故障。若以后获得单独实测授权，再冻结试验范围、变量、价格、可用余额及未知费用。当前不发送，也不沿用旧试验的付费额度。

- [ ] **6. 验证**　`python -m pytest -q tests/test_native_acceptance.py tests/e2e/test_migration_workflows.py && make check-evals && node tests/e2e/general_tools.mjs && node tests/e2e/chat_process.mjs && node tests/e2e/chat_web_workflow.mjs && node tests/e2e/run_browser.mjs --learning-submit-retry`。须全过。

- [ ] **7. 本地提交**　`git commit -m "Prove delivery and recovery through browser and activity requests"`。

### Task 17: 统一默认装配，删除旧执行入口并演练回退

**Files:**　T17 · 依赖 T16 全部通过
- Create: `tests/test_agent_cutover.py`
  - `docs/superpowers/agent-core-progress.md`
- Modify: `src/study_route/` 下的 `app.py`、`activities/chat_turn.py`、`agent/chat_model.py`、`agent/model.py`、`agent/turn_gateway.py`、`tools/searches.py`、`runtime/gateway.py`、`runtime/tool_budget.py`、`runtime/service.py`、`api/chat_settings.py`、`tracing/markers.py`
  - `evals/` 下的 `sandbox.py`、`probes.py`
  - `tests/` 下的 `chat_activity_client.py`、`test_chat_tool_planning.py`、`test_chat_turn_http.py`、`test_workspace_writes.py`、`test_chat_legacy_context.py`、`test_agent_memory.py`、`test_chat_output_budget.py`、`test_chat_reasoning.py`、`test_chat_turn_policy.py`、`test_chat_web_settings.py`、`test_chat_web_v2.py`、`test_general_agent_flow.py`、`test_mixed_evidence.py`、`test_organizer.py`、`test_public_search.py`、`test_tool_budget.py`、`test_tool_effects.py`、`test_tool_waits.py`、`test_web_fetch.py`、`test_workspace_files.py`、`test_agent_loop.py`、`test_native_acceptance.py`、`test_task_api.py`
  - `tests/e2e/` 下的 `general_tools_fixture.py`、`chat_process_server.py`、`chat_web_fixture.py`、`integration_fixture.py`
  - `web/src/api/generated.ts`
  - `scripts/verify_chat_turn.py`
  - `tests/evaluation/test_parity.py`
- Test: `tests/test_agent_cutover.py`

**Interfaces:**
- Consumes: T10 run、T11 resume、T12 TaskView、T13–14 冻结记录、T16 同一验收矩阵，`既有脚本 scripts/make_chat_legacy_fixture.py`
- Produces: `默认 create_app 与 CLI 共用 workflow(execution:Execution,request:StepInput) -> Outcome。新聊天仅用 NATIVE_TOOL_PROTOCOL = 4。历史回执只读，生成本地候选和演练记录`

- [ ] **1. 先写失败测试**　分别用默认应用、CLI、纯文本模型、切换前合成库、旧等待卡和旧评测批次启动。以受控停机后副本检查切换与回退。

```python
# test_one_native_entry_and_legacy_reads
assert default_protocol == cli_protocol == 4 and engine == 2
assert not text_action_executed and old_reads == expected_history
assert (old_wait_resends, unconfirmed_effects) == (0, 0)
# test_restore_snapshot_in_isolation
assert snapshot_hashes == restored_hashes and post_switch_ledger_preserved
```

- [ ] **2. 确认红灯**　`python -m pytest -q tests/test_agent_cutover.py::test_one_native_entry_and_legacy_reads`。预期失败，默认仍为协议 3，或旧任务被重新认领。

#### T17 先保留原版快照

- [ ] 只在临时目录复刻旧版。以执行起点 SHA 从另一独立检出运行旧版合成场景，准备已完成、等待确认、已发送结果未知、写入已提交未答复四类记录。停接新请求，旧版按原协议收尾，逐条列出未决项，不能安全收尾的标待核对。
- [ ] 关闭旧副本所有写入进程，一致保存旧代码提交、锁文件、合成配置、数据库与日志文件、工作区原件、索引和权限元数据。核验文件摘要、SQLite 完整性、下载字节与回执数量。原快照只读，另建可写测试副本切换，避免跨副本共享可变文件。
- [ ] **3. 实现**　把默认装配、CLI、测试与评测同时指向唯一循环。协议版本只标识持久化记录。移除注入切换开关、旧动作提示与解析、decide_tools 及重复结束逻辑。保留文字问答、引用核验、评委及专项合法结构化输出。

- [ ] **4. 实现**　把存量测试中的脚本迁为原生返回，保留拒绝文本动作与历史只读样本，删除 T16 临时注入。按清单逐处核查残留和旧任务处置。重跑 T16 的完整矩阵，不能靠删断言、跳过或放宽授权通过。脚本 verify_chat_turn.py 改用新协议，旧版夹具仅在旧检出生成。

#### T17 兼容检查与回退

- [ ] 在新版副本启动默认服务。历史可查看，未决写入有明确标记，启动至用户发新命令前零模型发送。逐个检查下列搜索结果。产品旧函数、动作提示、旧路由开关和评测旧发包分支均应为零。仅允许历史读取、独立协议字段及拒绝测试，记录保留原因。

```bash
git grep -nE 'decide_tools|_TOOL_PLAN|_NormalizedToolPlan|_ToolPlan|chat_tool_protocol|tool_protocol_version|GENERAL_TOOL_PROTOCOL|use_tool' -- src evals scripts tests || test "$?" -eq 1
git diff --check 5981b921e50e812487e730b43453eab60af12e43
```

- [ ] 以重复写入、越权、预算可绕过、成果不可核或历史不可读任一现象触发停止。即使全部通过也模拟一次停止。封存切换后的整套数据及账本，以起点程序和原快照的新副本启动旧版。核实原消息、回执、权限和文件摘要，列出切换后新增的效果，逐项人工对账。禁止旧版写新版库、覆盖新增数据或自动重播。
- [ ] 全部分段通过后做整分支审查。复核旧服务是否仍可执行、权限是否重复查询、用户看到的状态能否由事实核实、上限能否被重开绕过。只交付本地提交、变更清单、验证结果和未测项。真实切换另行决定。

- [ ] **5. 实现**　回退演练通过后，进度文档记录起点、候选代码树、协议、环境、命令、退出码、未测项、回执与回退证据位置。提交后用 git rev-parse HEAD 报告本地提交，不写自指哈希。

- [ ] **6. 验证**　`python -m pytest -q tests/test_agent_cutover.py tests/test_chat_legacy_context.py && make check && make check-evals && make e2e && node tests/e2e/chat_process.mjs && git diff --check`。须全过。

- [ ] **7. 本地提交**　`git commit -m "Cut over to one native agent path and retain historical receipts"`。

## 交接索引

| 设计范围 | 对应工作及验收 |
|---|---|
| §1–3 目标、职责与唯一工作流，决定 1、2、11 | T03、T08–10、T16–17。独立目标、混合规划、探针和旧入口清理 |
| §4 原生调用，决定 12 | T01–02、T10、T13、T16。单步单调用，文本模式不执行工具 |
| §5 目标、行动及成果，决定 3、5 | T03、T06、T08–09、T12、T15。原话核对、回执和展示分开 |
| §6 恢复与会话，决定 6、9、10 | T03–04、T07、T10、T12、T15–16。只有无冲突的插队可自动接回 |
| §7 权限、费用与恢复，决定 4、7 | T04–07、T10、T13。沿用默认总额、无进展修正一次、未知费用停发 |
| §8 专项与扩展，决定 8 | T08、T11、T15–16。继续待答题与手动共享一条业务记录 |
| §9–10 评测、切换与本轮边界 | T13–17。分离模型和程序证据，先验后删，副本回退 |

执行时每项提交记录红灯现象、绿灯命令与退出码、审查结论和剩余风险。若必须破坏性修改工具参数、权限含义、已有前端契约或旧回执读取，先暂停该变更，报告具体调用方、影响和回退办法。验收时单列无法实测的供应商能力、线上效果与真实账单。
