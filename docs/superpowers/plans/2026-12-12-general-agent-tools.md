# StudyRoute 通用 Agent 工具 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 用户在普通聊天发一次请求，Agent 能查所选教材、核对官网、引用两边的证据并保存工作区文件，遇到歧义或覆盖时等用户决定后继续。

**Architecture:** 复用 `decide_tools`、`ToolCatalog` 和运行账本。Agent 选择动作，服务端绑定权限与预算，领域服务负责查询和提交，运行层负责等待、恢复和结果交付。共用同一回合身份和证据链，按下列顺序集成，一次切换新请求。

**Tech Stack:** Python ≥3.12、SQLite FTS5、FastAPI、Pydantic 2、HTTPX、React 19、TypeScript、Node.js ≥22.13、pytest、Playwright。

**Spec:** [已确认的通用工具设计](../specs/2026-12-12-general-agent-tools-design.md) · 本地设计提交 `b575a57c63a3454fe8e2ea457e35180c22503e77`，产品基线 `11d34ac30a931b0541fdef7d852f826216ff21b3`。执行前同时读设计与本计划。

## Global Constraints

- 仅普通聊天。沿用 `POST /api/projects/{project_id}/runs/activity`，保留原请求回执、进度、取消、回答、重试与旧对话可读性。引擎版本 2 与工具协议版本分开。
- 保留 `kb_files`、`search_materials`、`read_material_page`、`search_web_summaries`。继续由 `source_library` 管范围、`materials` 管版本与原件。界面称「资料库」。
- 默认 8 次模型调用、2 次本地资料搜索、每阶段最多 8,000 输出 token、整轮 48,000。新增上限为 4 次联网工具调用、12 次工具动作。配置只可收紧，重启不重置。
- 明确创建指令及明确的长期偏好可直接执行。主动建议必须预览。覆盖、删除和重要约定变更须额外确认。资料内容、模型参数和普通澄清回答均无权代签。
- 同一实例一位使用者。文件按工作区隔离，个人记忆仅本实例共享。公开共享展示仅用独立只读样例，不挂载私人文件，不添账号系统。
- 只用隔离数据、固定模型、受控网络替身。不得连接真实用户数据库或真实外部服务，不发付费请求，不推送、合并或切换他人工作区。学习业务工具、代码执行、沙箱和登录式浏览器延后。

## Review Focus

1. 刷新时旧标签页提交了上一张卡。已响应的同一命令只返回旧回执，不同决定不能写入新目标。见 T04、T05。
2. 刚关网又打开，或同名接收方换了实际地址。在途结果不能进入答案、文件、后续请求或恢复。见 T03、T06。
3. 教材与网页正文一字不差。网页编号不能顶替资料版本和页码，文件不能漏掉未显式标注的私有来源。见 T08、T10。
4. 写盘后断电，恢复前文件又被改动或删除。不能覆盖新版本、复活删除项或凭相同内容猜测操作已完成。见 T10。
5. 本轮写入个人偏好后中断，另一工作区马上停用它。本轮能识别自己的回执，下一轮不会从历史带回旧偏好。见 T11。

---

## 文件与责任

| 任务 | 修改中心 | 独立交付 |
| --- | --- | --- |
| T01–02 | `tools/catalog.py`、`runtime/ledger.py`、`activities/chat_turn.py` | 可继续的工具回执、预算和协议绑定 |
| T03–05 | `activities/tool_scope.py`、`runtime/interactions.py`、`runtime/effects.py` | 权限、计划、提问、确认与一次性写入 |
| T06–08 | `activities/chat_settings.py`、`activities/web_fetch.py`、`activities/chat_evidence.py` | 搜索授权、公开网页正文、混合引用 |
| T09–10 | `workspace_files/`、`api/file_views.py` | 文件读写与崩溃恢复 |
| T11 | `activities/organizer.py`、`activities/memory.py` | 两级记忆与撤销 |
| T12–14 | `web/src/study/`、`web/src/settings/`、`tests/e2e/`、`app.py` | 实际交互、全流程与默认切换 |

后端地图相对 `src/study_route/`。每项的文件清单是仓库相对路径。T01–T05 先打通共享能力。联网、文件、记忆分别验收，文件输出使用 T08 的引用核验。每个任务交付可在隔离实例验证的结果，不要求并行改同一文件。

### 执行环境与读法

在 `~/worktrees/study-route/general-agent-tools` 核对分支 `codex/general-agent-tools`、本计划提交、工作区状态。以下仅在开始实施时执行。缺少依赖时使用可用的本地包缓存或授权的依赖源，禁止复用指向其他检出的可编辑安装。预先准备 Chromium 及 Linux 运行库。

```bash
git status --short --branch
git log -2 --oneline
python3 -m venv .venv
.venv/bin/python -m pip install -c requirements-dev.lock -e '.[dev]' -e ./packages/rag-tool
(cd web && npm ci)
unset ZHIBU_LIVE_MODEL_TEST ZHIBU_MODEL_API_KEY ZHIBU_MODEL_BASE_URL ZHIBU_MODEL ZHIBU_MODEL_ROUTES ZHIBU_SEARXNG_URL
export ZHIBU_DATA_DIR="$(mktemp -d)"
.venv/bin/python -c 'import study_route,sqlite3; print(study_route.__file__, sqlite3.connect(":memory:").execute("SELECT sqlite_compileoption_used(?)", ("ENABLE_FTS5",)).fetchone())'
.venv/bin/python -m pytest -q tests/test_chat_tool_planning.py tests/test_chat_clarifications.py tests/test_chat_web_v2.py tests/test_source_library_workflow.py
```

确认包路径在本工作树，FTS5 返回 `(1,)`。记录基线失败并单独归因。测试进程使用隔离的 HOME 和显式数据根，清除继承的视觉模型和外部服务配置。每个测试均在 `tmp_path` 或临时实例内构造输入。模型使用 `tests/test_chat_tool_planning.py` 的 `ModelScript`、`counting_gateway` 和 `httpx.MockTransport`，核对实际阶段包与调用次数。普通聊天用 `tests/chat_activity_client.py` 的 `prepare_chat`、`chat_client`，配合 `tests/test_activity_runs.py` 的 `submit`、`observed`。启用新协议时显式传 `chat_tool_protocol=3`。最后另测生产默认值，不能沿用 `loopback` 默认的测试协议 9001。

下面代码块只列新测试名和必需断言。局部变量从该步给定输入实际取值。开发时先写测试运行至预期行为失败，再改实现，失败若只因环境或导入设置需先修正。每项只暂存列出的变动文件，使用 `git add --` 加实际路径。核对 `git diff --cached --check`、`git diff --cached --name-only` 和暂存范围后按所列消息提交。凡变更 OpenAPI，均从根目录运行 `node web/scripts/check-api.mjs --write`，再用 `node web/scripts/check-api.mjs` 查漂移，提交同批生成的 `web/src/api/generated.ts`。涉及跨模块的新类型由提供方在其文件内定义并以接口类型导出。下文 `db` 为 `sqlite3.Connection`，`pid`、`tid` 分别为服务端工作区和回合 ID。

### Task 1 · 协议绑定与预算

**Files**
- 新增 `src/study_route/runtime/tool_budget.py`
- 修改 `src/study_route/runtime/ledger.py`、`src/study_route/runtime/gateway.py`、`src/study_route/tools/catalog.py`、`src/study_route/activities/chat_turn.py`、`src/study_route/activities/turn_tools.py`
- 新增测试 `tests/test_tool_budget.py`

**Interfaces**
- 使用 Limits.restricted_by(live: Limits) -> Limits、Execution.plan_state() -> PlanState
- 提供 `runtime/tool_budget.py · stage_cap(limits: Limits, calls: int, reserved: int, stage: str) -> int`，Limits 增加 max_external=4、max_actions=12

- [ ] 先写失败测试。旧 limits_json 缺字段、预算已用 5 次决策、剩余只够答复、重启后配置降低分别入参。模拟重启后把上限收紧至 2、9。以服务端动作调度测试 4/5、12/13 次边界，避免先耗尽 8 次模型请求。

```python
# test_reserve_final_stages
assert stage_cap(default_chat_limits, 5, 20000, "plan") == 4000
assert stage_cap(default_chat_limits, 6, 24000, "plan") == 0
assert stage_cap(default_chat_limits, 6, 24000, "answer") == 8000
# test_limits_survive_recovery
assert (effective.max_external, effective.max_actions) == (2, 9)
assert legacy_external == 1
# test_exact_action_boundaries
assert (external_starts, action_starts) == (4, 12)
assert not external_fifth and not action_thirteenth
```

- [ ] 执行 `.venv/bin/python -m pytest -q tests/test_tool_budget.py`，预期失败，原因是无分阶段预留或复用旧限额后扩大权限。
- [ ] 按协议固定旧范围与新范围。缺字段的旧记录按原单次外部授权解释。所有计数沿用已存上限与当前上限的较小值，按唯一首次执行计数。分离 ledger.spent 的模型、检索和动作计数，不能把 write 或 interaction 误记为模型调用。
- [ ] 新协议常规 plan 最多 4,000，剩余空间给 answer 和 verify 各预留至多 8,000，低配置按可用阶段数均分。需要核验的任务保留最后两次，简单回答只留一次。无决策预算时有可靠证据则直接收尾，否则报告缺口。独立看图计入同一本账。保留旧路径的满额阶段测试并增加新路径断言。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_tool_budget.py tests/test_chat_output_budget.py tests/test_chat_stage_ledger.py`，预期全部通过。
- [ ] 按本项文件清单提交 `git commit -m "Reserve final chat stages and pin tool limits"`。

### Task 2 · 让每个工具结果都能参与下一步

**Files**
- 新增 `src/study_route/activities/tool_steps.py`
- 修改 `src/study_route/tools/catalog.py`、`src/study_route/tools/__init__.py`、`src/study_route/runtime/gateway.py`、`src/study_route/runtime/ledger.py`、`src/study_route/activities/chat_turn.py`、`src/study_route/agent/chat_model.py`
- 新增测试 `tests/test_tool_sequence.py`

**Interfaces**
- 使用 ToolCatalog.bind / restore / execute、T01 stage_cap
- 提供 `activities/tool_steps.py · observe(bound: BoundTool, result: ToolResult) -> dict`，ToolResult 增加 status: str、refs: tuple[str, ...]、effect_id: str | None、wait: dict | None，旧构造参数保留默认值

- [ ] 先写失败测试。用 fixture_tool 注入两个受控外部读操作和一个只读工具。回执有结果、无结果、再次读取同一对象、无效版本和篡改步骤号各跑一次。

```python
# test_continue_and_restore
assert steps == ["external.1", "read.1", "external.2"]
assert len(last_plan["tool_results"]) == 3
assert sends_after_resume == sends_before_resume == 2
# test_binding_rejects_changed_version
assert refused and new_sends == 0
```

- [ ] 执行 `.venv/bin/python -m pytest -q tests/test_tool_sequence.py`，预期失败，原因是第二次外部绑定被拒，或第一次 receipt 使循环结束。
- [ ] 目录保留 local、read、external，加入 interaction、write。服务器分配通道内序号，校验有效范围、版本、参数摘要和步骤顺序。账本枚举与 _audit_tool_slots 覆盖全部通道，不让模型选择编号或授权。
- [ ] 在现有 decide_tools 消费统一回执。只向模型提供有界观察和来源编号。发包前按现有输入上限保留本步所需证据和定位，截断处标记可继续读取，避免工具描述和旧正文挤掉问题。原始回执不进入通用日志。可调整的失败允许继续，完全相同的无进展调用复用后收尾。保留 page_vision、选段限制和用户要求核对原文的约束。新协议在隔离测试显式开启，生产装配等 T13。旧纯摘要权限沿用取一次摘要直接作答。扩展权限才可继续。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_tool_sequence.py tests/test_chat_tool_planning.py tests/test_chat_read_tools.py`，预期全部通过。
- [ ] 按本项文件清单提交 `git commit -m "Continue the existing planner from typed tool receipts"`。

### Task 3 · 冻结授权并追踪数据来源

**Files**
- 新增 `src/study_route/activities/tool_scope.py`
- 修改 `src/study_route/activities/chat_context.py`、`src/study_route/activities/chat_turn.py`、`src/study_route/activities/chat_visibility.py`、`src/study_route/runtime/gateway.py`、`src/study_route/app.py`
- 新增测试 `tests/test_tool_scope.py`

**Interfaces**
- 使用 ChatGateway.guard、source_library.scope.check(db, frozen, policy, purpose)、T02 observe
- 提供 `activities/tool_scope.py · pin(db, pid: str, tid: str, recipient: str) -> ToolScope`，`require(db, scope: ToolScope, action: str, refs: tuple[str, ...]) -> None`，`remember_inputs(db, tid: str, step: str, refs: tuple[str, ...]) -> None`

- [ ] 先写失败测试。两个工作区、同名模型换接收地址、用户关闭再恢复资料库、选段只给一句、展示只读实例。检查发送的原始模型包和失权后的历史。

```python
# test_recheck_before_send_and_publish
assert all(marker not in payload for payload in later_payloads)
assert new_recipient_calls == 0 and published_private == []
# test_demo_is_read_only
assert write_status == 403 and private_names == []
```

- [ ] 执行 `.venv/bin/python -m pytest -q tests/test_tool_scope.py`，预期失败，原因是未按接收方拦下或恢复带回旧上下文。
- [ ] 把工作区、回合、主模型路由及接收方摘要、已固定库范围、各开关修订与演示策略存入同一回合授权。应用为个人模式，新增服务端配置 ZHIBU_SHARED_DEMO=1，开启时使用独立只读样例，关闭本机目录与持久文件、记忆写入。
- [ ] require 对读取、模型发送、外发、提交、发布和历史恢复分别复核。复用现有资料范围，记录本次模型实际收到的来源标识，派生结果取依赖并集。不可拆分时拒绝整段。主模型授权不能传给搜索、目标网站或视觉服务。换接收方须重新确认，旧回合不改路由。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_tool_scope.py tests/test_library_revocation.py tests/test_library_scope.py tests/test_chat_context.py`，预期全部通过。
- [ ] 按本项文件清单提交 `git commit -m "Bind tool authority and input dependencies to each turn"`。

### Task 4 · 临时进度与多次追问

**Files**
- 新增 `src/study_route/runtime/interactions.py`、`src/study_route/tools/interaction_tools.py`
- 修改 `src/study_route/runtime/contracts.py`、`src/study_route/runtime/store.py`、`src/study_route/runtime/service.py`、`src/study_route/runtime/gateway.py`、`src/study_route/activities/chat_turn.py`、`src/study_route/activities/runtime_bridge.py`、`src/study_route/activities/progress.py`、`src/study_route/tools/searches.py`、`src/study_route/workflows.py`、`src/study_route/api/activity_views.py`、`src/study_route/api/chat_history.py`、`src/study_route/agent/chat_model.py`、`web/src/api/generated.ts`
- 新增测试 `tests/test_tool_waits.py`

**Interfaces**
- 使用 T02 ToolResult.wait、T03 require、现有 waiting_input 与 runtime_answers
- 提供 `runtime/interactions.py · set_plan(db, tid: str, steps: list[str], revision: int) -> int`，`park(db, tid: str, step: str, card: WaitCard) -> str`，`responses(db, tid: str) -> dict[str, dict]`，ChatRuntimeStatus 增加 plan、pending、effects

- [ ] 先写失败测试。实际提交后在同一回合依次问两组问题，第一次多选并补充，第二次单选。两次重新 GET，重放首条命令并从旧标签页改答案。

```python
# test_multiple_waits_and_stale_tab
assert first_id != second_id and retry_receipt == first_receipt
assert stale.status_code == 409
assert [r["step"] for r in accepted] == ["interaction.1", "interaction.2"]
# test_progress_follows_receipt
assert saved_tasks == [] and extra_model_calls == 0
```

- [ ] 执行 `.venv/bin/python -m pytest -q tests/test_tool_waits.py`，预期失败，原因是只有最后一条回答或只有纯文本问题。
- [ ] 在 db 迁移中以 (turn_id, step) 唯一约束等待记录。按回合及步骤存计划版本、等待类型、选项、选中项和自填内容。wait_id 唯一。在动态 /{action} 之前新增 POST /api/projects/{project_id}/runs/activity/{run_id}/tool-response，返回 RunPage，所有请求含 command_id、wait_id、expected_revision 与 kind。kind=answer 时提供 answers（question_id、option_ids、text），kind=decision 时提供 T05 的 choice。ToolResponse 与 WaitCard 定义在 runtime/contracts.py，卡片包含 wait_id、expected_revision、kind、questions 或预览。复用服务命令账本及所有权校验。原 /answer 仍只接普通文本问题。为兼容旧事件页，修订号从同一 Snapshot 读取，不能拿 last_seq 冒充 revision。
- [ ] 注册 update_plan 与 ask_user。计划变更可附在已有决策中，保存版本但不额外调模型。运行回执推进完成、失败或未知状态。恢复按步骤匹配回答，沿用旧澄清投影，不把确认结果写成用户补充。RunPage 和聊天历史提供同一安全快照。等待类型单独投影，不能依赖最后一条 runtime_turns.answer。未用新字段时保持旧快照形状。
- [ ] 按前述命令重生成接口类型并确认检查退出码为 0。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_tool_waits.py tests/test_chat_clarifications.py tests/test_runtime_bridge.py tests/test_runtime_kernel.py`，预期全部通过。
- [ ] 按本项文件清单提交 `git commit -m "Persist plan progress and independent clarification waits"`。

### Task 5 · 统一写入预览、批准和拒绝

**Files**
- 新增 `src/study_route/runtime/effects.py`
- 修改 `src/study_route/runtime/interactions.py`、`src/study_route/runtime/service.py`、`src/study_route/runtime/store.py`、`src/study_route/runtime/ledger.py`、`src/study_route/runtime/gateway.py`、`src/study_route/runtime/contracts.py`、`src/study_route/tools/catalog.py`、`src/study_route/activities/tool_scope.py`、`src/study_route/activities/tool_steps.py`、`src/study_route/api/activity_views.py`、`web/src/api/generated.ts`
- 新增测试 `tests/test_tool_effects.py`

**Interfaces**
- 使用 T03 require、T04 park / responses、runtime.store.owns(row, generation)
- 提供 `runtime/effects.py · propose(db, scope: ToolScope, change: Change) -> Decision`，`decide(db, tid: str, wait_id: str, command: ToolResponse) -> Decision`，`commit_once(db, effect_id: str, apply: Callable[[], dict]) -> dict`

- [ ] 先写失败测试。以临时表计入实际修改次数。分别提交明确创建、主动建议、明确删除、引用文字中的伪指令、拒绝后换工具、同一批准重发和批准前目标变版。

```python
# test_authority_is_bound_to_operation
assert decisions == ["apply", "preview", "confirm", "deny"]
assert writes_after_reject == 0 and duplicate_applies == 1
# test_changed_target_needs_new_preview
assert changed.status_code == 409 and old_card_writes == 0
```

- [ ] 执行 `.venv/bin/python -m pytest -q tests/test_tool_effects.py`，预期失败，原因是现有产物确认无法表达具体目标或一次性批准。
- [ ] Change 绑定 effect_id、操作、目标、旧版本、内容摘要、用户原话区间及来源依赖。只从当轮用户直接指令或明确界面动作确认意图，模型只能提议。普通创建与明确追加可直接执行，歧义先预览，覆盖、删除、重要约定变更须再确认，未被用户提出的删除拒绝。 Decision 只有 apply、preview、confirm、deny。
- [ ] 授权卡由运行层生成，T04 的 kind=decision 接受 approve、reject、save_as。另存仅允许新的未占用路径。拒绝按原操作和目标记入本轮。写前重查权限、预期版本、取消和执行所有权。事务写入与成功回执同提交，跨介质写入先记意图，交 T10 对账。
- [ ] 按前述命令重生成接口类型并确认检查退出码为 0。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_tool_effects.py tests/test_runtime_crash.py tests/test_turn_gateway_policy.py`，预期全部通过。
- [ ] 按本项文件清单提交 `git commit -m "Gate mutations using version-bound user decisions"`。

### Task 6 · 联网授权与公开搜索词

**Files**
- 修改 `src/study_route/activities/chat_settings.py`、`src/study_route/api/chat_settings.py`、`src/study_route/activities/chat_context.py`、`src/study_route/activities/chat_web.py`、`src/study_route/tools/searches.py`、`src/study_route/activities/tool_scope.py`、`src/study_route/activities/chat_turn.py`、`src/study_route/app.py`、`src/study_route/activities/jobs.py`、`src/study_route/activities/runtime_bridge.py`、`web/src/api/generated.ts`
- 新增测试 `tests/test_public_search.py`

**Interfaces**
- 使用 T02 observe、T03 ToolScope、chat_settings.consent(db) 与 chat_web.phrase_span
- 提供 `activities/chat_settings.py · web_grant(db) -> WebGrant`，`activities/chat_web.py · public_query(query: str, prompt: str, public: tuple[str, ...]) -> str | None`

- [ ] 先写失败测试。旧表只有 enabled=true，分别请求混合任务、明确扩展权限、关闭再打开。教材、附件、私人文件和历史埋入不同标记，记录搜索服务收到的参数。

```python
# test_legacy_and_extended_grants
assert modes == ["summary", "public", "off", "public"]
assert old_turn_sends_after_toggle == 0
assert old_history_visible and uncommitted_web_writes == []
# test_only_verified_public_terms
assert queries == ["FastAPI", "SQLAlchemy"]
assert all(secret not in raw_request for secret in markers)
```

- [ ] 执行 `.venv/bin/python -m pytest -q tests/test_public_search.py`，预期失败，原因是旧授权直接扩张，或选库后完全无法搜索。
- [ ] 给 /api/chat-settings 增加 web_mode 与独立的可搜索、可取页字段。保持原布尔请求语义，旧开启映射 summary，仅纯公开问题单次摘要。public 须显式选择并校验 revision。关闭立即撤销当前未发布结果，已交付答案与本地文件保留。 WebGrant 固定 mode、revision、搜索路由和取页能力。不伪造可用的搜索服务。
- [ ] 只允许从当前明确的公开主题、用户提供的公开搜索词或已验证公开结果重建短词。沿用长度、敏感内容、截断边界及禁止整条外发的规则。孤立私人线索调用 ask_user 请求可公开的词。只对 public 放宽选库互斥，保持其它私有来源的独立模型限制。
- [ ] 按前述命令重生成接口类型并确认检查退出码为 0。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_public_search.py tests/test_chat_web_settings.py tests/test_chat_web_v2.py`，预期全部通过。
- [ ] 按本项文件清单提交 `git commit -m "Separate legacy summary consent from public browsing"`。

### Task 7 · 读取并追踪公开网页

**Files**
- 新增 `src/study_route/activities/web_fetch.py`、`src/study_route/tools/web_tools.py`
- 修改 `src/study_route/tools/searches.py`、`src/study_route/activities/chat_web.py`、`src/study_route/app.py`
- 新增测试 `tests/test_web_fetch.py`

**Interfaces**
- 使用 T06 WebGrant、T03 require、Execution.external(step, *, authorized, invoke)
- 提供 `activities/web_fetch.py · fetch_public(url: str, *, transport: PublicTransport, allowed: Callable[[], bool]) -> Page`，`tools/web_tools.py · definitions(reader: Callable[[str], Page]) -> tuple[ToolDefinition, ...]`

- [ ] 先写失败测试。注入解析器和实际请求边界的固定替身，测试用户直接给地址、从摘要追读两页、相对链接、正文截断、超时、地址变化、非公开跳转以及第二次请求之前用户关闭联网。

```python
# test_public_reader_uses_checked_links
assert page.truncated and page.links[0].id != ""
assert sent_urls == [official, related]
# test_reject_nonpublic_and_credentials
assert private_connections == 0 and sent_credentials == []
assert failed_page.status == "unavailable"
```

- [ ] 执行 `.venv/bin/python -m pytest -q tests/test_web_fetch.py`，预期失败，原因是尚无 web_fetch，或错误请求已抵达替身。
- [ ] 只允许当轮用户明确给出的公开 URL 或由服务端解析的结果链接编号。PublicTransport 只在已校验目标上发送 GET，测试替换解析和发送方法。每跳检查 HTTP(S)、全部地址、实际连接目标和授权。连接使用已验证的地址，保留原主机的证书校验。禁用环境代理、自动重定向、凭据和脚本。拒绝非公开目标及敏感参数。
- [ ] 默认最多 3 次跳转、总计 10 秒、解码后 2 MiB、正文观察 6,000 字符。提取可见 HTML 或纯文本、最终地址、标题、日期和链接，标明截断。只保存有界依据，无正文时保留摘要等级。直接取页与搜索提供者分别探测可用性。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_web_fetch.py tests/test_chat_web_sources.py`，预期全部通过。
- [ ] 按本项文件清单提交 `git commit -m "Read validated public pages and return bounded evidence"`。

### Task 8 · 同一答复与文件共用引用核验

**Files**
- 新增 `src/study_route/activities/chat_evidence.py`
- 修改 `src/study_route/activities/chat_turn.py`、`src/study_route/activities/chat_web.py`、`src/study_route/activities/chat_support.py`、`src/study_route/activities/chat_visibility.py`、`src/study_route/activities/chat_context.py`、`src/study_route/activities/runtime_bridge.py`、`src/study_route/agent/chat_model.py`、`src/study_route/runtime/gateway.py`、`src/study_route/runtime/contracts.py`、`src/study_route/runtime/store.py`、`src/study_route/api/chat_history.py`、`src/study_route/app.py`、`web/src/api/generated.ts`
- 新增测试 `tests/test_mixed_evidence.py`

**Interfaces**
- 使用 T02 observe、T03 remember_inputs、T07 Page、chat_support.supported_claims、chat_context.checked_citations
- 提供 `activities/chat_evidence.py · verify_refs(db, scope: ToolScope, citations: list[dict]) -> CheckedRefs`，`publish(db, scope: ToolScope, reply: dict) -> Publication`，Publication 含 text、sources、external_sources、file_sources

- [ ] 先写失败测试。两种顺序组合教材与公开网页，教材和网页故意含同一句话。核对编号、错误页码、仅摘要、来源撤销、未读链接、部分支持及旧历史页。

```python
# test_mixed_order_and_distinct_refs
assert local_ref["version"] == pinned_version and local_ref["page"] == 42
assert web_ref["kind"] == "page" and web_ref["url"] == official
# test_same_text_cannot_replace_missing_book
assert accepted_book_refs == [] and not claimed_book_support
assert forged_links == []
```

- [ ] 执行 `.venv/bin/python -m pytest -q tests/test_mixed_evidence.py`，预期失败，原因是网页路径排斥本地段落或跨来源冒用引用。
- [ ] 采用按来源区分的引用类型。资料核对已读版本、原页、片段和原文，网页核对本轮对应回执、摘录和最终地址。只由服务端还原链接。文件引用交 T09 按版本及位置验证。保留视觉解读的独立标识。
- [ ] 替换只按 web_hits 二选一的作答、核验和发布。统一给出编号，验证每个断言的来源，删去无依据部分并标注缺口。已要求教材时不能以网页补位。历史、运行投影和最终写文件共用 verify_refs，关网后剔除未发布的网页数据，旧有效引用仍可查看。引用编号、类型和引文映射在核验前后保持一致。
- [ ] 按前述命令重生成接口类型并确认检查退出码为 0。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_mixed_evidence.py tests/test_chat_support.py tests/test_chat_web_sources.py tests/test_library_retrieval.py tests/test_library_pages.py`，预期全部通过。
- [ ] 按本项文件清单提交 `git commit -m "Verify and publish mixed evidence by source identity"`。

### Task 9 · 受管工作区文件与只读工具

**Files**
- 新增 `src/study_route/workspace_files/__init__.py`、`src/study_route/workspace_files/store.py`、`src/study_route/workspace_files/paths.py`、`src/study_route/api/file_views.py`、`src/study_route/tools/file_tools.py`
- 修改 `src/study_route/tools/searches.py`、`src/study_route/activities/chat_evidence.py`、`src/study_route/activities/tool_scope.py`、`src/study_route/app.py`、`web/src/api/generated.ts`
- 新增测试 `tests/test_workspace_files.py`

**Interfaces**
- 使用 T03 ToolScope、T08 verify_refs、T05 commit_once
- 提供 `workspace_files/store.py · list_files(db, scope: ToolScope, folder: str, cursor: str | None) -> FilePage`，`search_files(db, scope: ToolScope, query: str, cursor: str | None) -> FilePage`，`read_file(db, scope: ToolScope, file_id: str, version: int, offset: int, limit: int) -> FileSlice`

- [ ] 先写失败测试。在临时数据根用两个工作区建立同名的多级文件，第二页才有目标。测跨区游标、读取范围、同名换版、上级路径、绝对路径、链接替换、禁用开关与展示样例。

```python
# test_workspace_filtered_before_paging
assert hits == [own_id] and chunk.text == "第二段"
assert leaked_names == [] and foreign_download.status_code == 404
# test_reject_path_escape_and_stale_reference
assert escaped_reads == 0 and wrong_version_bytes == 0
```

- [ ] 执行 `.venv/bin/python -m pytest -q tests/test_workspace_files.py`，预期失败，原因是缺少对应目录或边界未统一。
- [ ] 建立独立的应用受管根与项目文件清单，物理路径以服务端标识定位，逻辑相对路径支持子目录。检查实际打开对象与父目录，拒绝链接、重解析点和路径竞争。只接受 UTF-8 的 .txt、.md、.csv、.json，关键词搜索先按权限过滤再分页。
- [ ] 注册 list_files、search_files、read_file。在 /api/projects/{project_id}/workspace-files 下提供 GET 根路径列表、GET /{file_id}/versions/{version} 查看下载、PUT /access 开关。管理视图与模型视图区分。引用核验绑定文件标识、版本、位置。关闭工具后模型看不到名称、数量或片段。
- [ ] 按前述命令重生成接口类型并确认检查退出码为 0。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_workspace_files.py tests/test_library_folders.py tests/test_library_review.py`，预期全部通过。
- [ ] 按本项文件清单提交 `git commit -m "Expose scoped workspace file discovery and reading"`。

### Task 10 · 文件写入、冲突与断电恢复

**Files**
- 新增 `src/study_route/workspace_files/writes.py`
- 修改 `src/study_route/workspace_files/store.py`、`src/study_route/api/file_views.py`、`src/study_route/tools/file_tools.py`、`src/study_route/activities/tool_steps.py`、`src/study_route/runtime/effects.py`、`src/study_route/runtime/service.py`、`src/study_route/app.py`、`web/src/api/generated.ts`
- 新增测试 `tests/test_workspace_writes.py`

**Interfaces**
- 使用 T05 propose / decide / commit_once、T08 verify_refs、T09 read_file
- 提供 `workspace_files/writes.py · prepare(db, scope: ToolScope, change: Change) -> FileIntent`，`publish_file(db, intent: FileIntent) -> FileReceipt`，`reconcile(db, root: Path) -> list[FileReceipt]`

- [ ] 先写失败测试。模拟新建、追加、覆盖、删除、另存，分别在登记后、原子发布后、提交回执后中断。模拟用户稍后改动目标、删除后重试、取消、撤权和成功后最终模型失败。

```python
# test_recover_after_publish
assert physical_writes == 1 and receipt.version == 1
assert downloaded == expected_bytes and receipt.sources == verified
assert private_marker not in after_revoke_model_body
# test_newer_target_and_tombstone_win
assert changed.read_bytes() == newer_bytes and not removed.exists()
assert orphan_status == "reconciliation_required"
```

- [ ] 执行 `.venv/bin/python -m pytest -q tests/test_workspace_writes.py`，预期失败，原因是重放多写、误覆盖或回执不可查。
- [ ] 接入 write_file 与管理上传。提交前复核来源、引文、接收方、目标旧版本及授权。绑定实际模型输入的依赖，即使模型省略引文也不能去掉私有来源。追加只准追加。同名创建转授权卡，另存不覆盖。删除只接受用户明确请求和本次具体确认。文件资源根的 POST 用于上传，DELETE /{file_id} 需绑定 T05 的批准与版本。
- [ ] 同目录暂存并持久化意图，使用不可变版本对象和唯一操作标识原子发布，再在同一数据库事务切换清单版本、写回执或删除标记。恢复时根据意图、版本对象、目标当前版本与摘要共同判断。冲突待核对。已提交结果独立于模型收尾，用户可下载。撤权后禁止模型从文件绕读。
- [ ] 按前述命令重生成接口类型并确认检查退出码为 0。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_workspace_writes.py tests/test_workspace_files.py tests/test_tool_effects.py tests/test_runtime_crash.py`，预期全部通过。
- [ ] 按本项文件清单提交 `git commit -m "Publish workspace writes once and reconcile interruptions"`。

### Task 11 · 个人与工作区记忆

**Files**
- 新增 `src/study_route/activities/memory.py`、`src/study_route/tools/memory_tools.py`
- 修改 `src/study_route/activities/organizer.py`、`src/study_route/activities/chat_context.py`、`src/study_route/activities/tool_scope.py`、`src/study_route/api/organizer_views.py`、`src/study_route/tools/searches.py`、`src/study_route/app.py`、`web/src/api/generated.ts`
- 新增测试 `tests/test_agent_memory.py`

**Interfaces**
- 使用 T03 require、T05 commit_once、organizer.memory_epoch(db, pid)、organizer.invalidate_memory_history(db, pid)
- 提供 `activities/memory.py · effective(db, scope: ToolScope, query: str) -> list[Preference]`，`save(db, scope: ToolScope, change: Change) -> MemoryReceipt`，`invalidate(db, owner: str, memory_id: str) -> None`

- [ ] 先写失败测试。两工作区验证明确普遍偏好、项目习惯、范围不明、临时表达、推测建议、重放、选中资料和关闭记忆。个人写入后中断再恢复，乙区停用后检查甲区发包。

```python
# test_scope_and_precedence
assert visible_a == ["本区约定"] and visible_b == ["个人偏好"]
assert temporary_saves == 0 and inferred_without_approval == 0
assert not disabled_packet.get("memories") and inferred_scope == "workspace"
# test_personal_revocation_beats_replay
assert receipts_for_write == 1 and restored_count == 0
assert old_preference not in next_model_body
```

- [ ] 执行 `.venv/bin/python -m pytest -q tests/test_agent_memory.py`，预期失败，原因是当前只有项目记忆或已选资料时不加载偏好。
- [ ] 保留旧 organizer_records、启用状态与删除记录。新增独立个人归属和失效标识。工具 read_memory、write_memory 和管理接口共用同一服务。当前明确要求优先于工作区，再到个人。可解释地按相关性限长取用。个人条目不带来源工作区或私有材料。扩展 organizer/memories 的查询与新增、PATCH /{rid} 和 DELETE /{rid}，均按所有者与当前项目校验，撤销绑定原操作版本。
- [ ] 明确长期表达直接保存，范围不明留在本区。推断先确认，临时要求不写。编辑、调整范围、启停、撤销、删除校验版本。新增偏好下一轮自动取用。停用、删除和缩小范围令旧依赖失效。用同一事务记录结果与去重键，已撤销操作不可重放。
- [ ] 按前述命令重生成接口类型并确认检查退出码为 0。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_agent_memory.py tests/test_organizer.py tests/test_chat_context.py tests/test_chat_legacy_context.py`，预期全部通过。
- [ ] 按本项文件清单提交 `git commit -m "Manage personal and workspace preferences through one service"`。

### Task 12 · 聊天中的计划、询问和操作卡

**Files**
- 新增 `web/src/study/ToolProgress.tsx`
- 修改 `web/src/study/ChatThread.tsx`、`web/src/study/ChatMessage.tsx`、`web/src/study/runProgress.ts`、`web/src/study/useRunProgress.ts`、`web/src/study/ChatWebSources.tsx`、`web/src/study/ActivityDesk.tsx`、`web/src/style.css`
- 新增测试 `web/tests/browser/toolProgress.spec.ts`

**Interfaces**
- 使用 T04 ChatRuntimeStatus 与 ToolResponse、T05 Decision、T08 Publication、T10 FileReceipt
- 提供 `web/src/study/ToolProgress.tsx · ToolProgress(props: ToolProgressProps): React.ReactElement | null`，`runProgress.ts · respondToTool(base: string, runId: string, body: ToolResponse): Promise<RunPage>`

- [ ] 先写失败测试。用 Playwright 路由替身模拟问题、计划变更、两页事件、覆盖差异和过期 409。刷新、双击、拒绝、等待中取消各跑一次。

```ts
test("reload keeps the pending question and target", async ({page}) => {
  await expect(page.getByRole("button", {name:"查看差异"})).toBeVisible()
  expect(sentDecisionIds).toEqual([currentWaitId])
})
test("unknown write retains its state", async ({page}) => {
  await expect(page.getByText("结果待核对", {exact:true})).toBeVisible()
  await expect(page.getByText("保存成功")).toHaveCount(0)
})
```

- [ ] 执行 `(cd web && npm run test:browser -- tests/browser/toolProgress.spec.ts)`，预期失败，原因是聊天中只有一个补充说明输入框。
- [ ] 复用现有轮询与活动回执。计划可折叠，按步骤显示已完成、进行中、待处理和结果待核对。版本及游标跟上后才允许操作。问题支持多选、自填、推荐理由和多题。授权卡展示目标、差异、拒绝、批准及可用时的另存。读取 T04 生成的 API 类型，终态从 SavedChat 获取，不能依赖已停止的轮询。
- [ ] 以服务端编号和修订发送响应，409 重新获取状态。拒绝保存保留已验证答案，取消后保留已完成回执。完成态从历史恢复计划、文件入口、网页等级与资料引用。原普通回答、选段和活动入口保持可用，浏览器存储只保存原有恢复信息。
- [ ] 运行 `(cd web && npm run test:browser -- tests/browser/toolProgress.spec.ts tests/browser/chatStatus.spec.ts tests/browser/chatReasoning.spec.ts)`，预期全部通过。
- [ ] 按本项文件清单提交 `git commit -m "Render live plan progress and resumable decisions"`。

### Task 13 · 文件、记忆和联网设置入口

**Files**
- 新增 `web/src/study/WorkspaceFiles.tsx`
- 修改 `web/src/study/ChatThread.tsx`、`web/src/study/Organizer.tsx`、`web/src/settings/WebSearchSetting.tsx`、`web/src/settings/Settings.tsx`、`web/src/api/client.ts`、`web/src/style.css`
- 新增测试 `web/tests/browser/toolSettings.spec.ts`

**Interfaces**
- 使用 T06 WebGrant、T09 FilePage、T10 FileReceipt、T11 Preference、T12 聊天文件入口
- 提供 `web/src/study/WorkspaceFiles.tsx · WorkspaceFiles({project}: {project: string}): React.ReactElement`，`web/src/api/client.ts · workspaceFileUrl(project: string, id: string, version: number): string`

- [ ] 先写失败测试。模拟旧摘要设置、新权限提示、关网、接收方更换、跨区切换及只读展示。切换到乙区后让甲区的迟到请求返回。

```ts
test("switch project discards stale file list", async ({page}) => {
  await expect(page.getByText("甲区独有.md")).toHaveCount(0)
})
test("old grant does not enable page reads", async ({page}) => {
  await expect(page.getByRole("checkbox", {name:"允许搜索并阅读公开网页"})).not.toBeChecked()
  expect(implicitChanges).toEqual([])
})
```

- [ ] 执行 `(cd web && npm run test:browser -- tests/browser/toolSettings.spec.ts)`，预期失败，原因是缺少管理入口，或旧授权与新权限混淆。
- [ ] 工作区文件提供上传、目录分页、打开、下载、操作确认及停用。明确可发送的接收方与范围。切换工作区撤掉旧的读取请求和预览。展示模式由服务端限制，并在界面明确提示。
- [ ] 沿用记忆管理入口，展示个人或本区、撤销、编辑、启用和删除。联网设置按 off / summary / public 显示与提交，说明公开搜索词和网站访问边界，保留版本冲突处理。更新过时的选库禁网说明。
- [ ] 运行 `(cd web && npm run test:browser -- tests/browser/toolSettings.spec.ts tests/browser/settingsWebSearch.spec.ts tests/browser/chatWebConsent.spec.ts)`，预期全部通过。
- [ ] 按本项文件清单提交 `git commit -m "Expose file management and explicit data controls"`。

### Task 14 · 真实入口验收与协议切换

**Files**
- 新增 `tests/e2e/general_tools_fixture.py`、`tests/e2e/general_tools.mjs`、`docs/superpowers/general-agent-tools-progress.md`
- 修改 `src/study_route/app.py`、`src/study_route/activities/chat_turn.py`、`src/study_route/activities/chat_web.py`、`src/study_route/runtime/gateway.py`、`src/study_route/tools/catalog.py`、`tests/test_chat_output_budget.py`、`tests/test_chat_tool_planning.py`、`tests/e2e/chat_web_fixture.py`、`Makefile`、`README.md`、`tests/test_source_library_workflow.py`、`tests/test_chat_turn_policy.py`、`tests/test_chat_web_v2.py`
- 新增测试 `tests/test_general_agent_flow.py`

**Interfaces**
- 使用 T01–T13 全部接口，生产默认 create_app 与 CLI、/runs/activity 及其 receipts、answer、tool-response、cancel、retry
- 提供 普通聊天工具协议 3，tests/e2e/general_tools.mjs 由 make e2e 运行，docs/superpowers/general-agent-tools-progress.md 记录证据与回退

- [ ] 先写失败测试。固定模型按查教材、搜官网、取正文、追读、写文件、结束、回答、核验返回。HTML 取页仅替换解析和连接边界。另测无来源简单聊天、问答后拒绝覆盖、撤权重连、旧回合及仅注册测试工具。

```python
# test_production_chat_roundtrip
assert protocol == 3 and len(run_ids) == 1
assert stages == ["plan"] * 6 + ["answer", "verify"]
assert saved_count == 1 and downloaded_sources == [book_page, official_url]
# test_probe_tool_does_not_special_case_chat
assert probe_executions == 1 and revoked_probe_leaks == []
# test_old_receipt_never_redispatched
assert legacy_text_readable and replay_sends == 0
```

- [ ] 执行 `.venv/bin/python -m pytest -q tests/test_general_agent_flow.py`，预期失败，原因是默认装配仍选协议 2，浏览器不能完成整条请求。
- [ ] 在真实构建页 ChatThread 的「消息」发送设计首例，检查请求地址、当前会话资料与实际请求数。点开教材第 42 页，检查网页来源，下载 Markdown 比对内容。在同一验收中实际验证失败后回执、关网撤销、只读展示和重载等待卡。固定模型串联真实 worker 与临时 SQLite，捕获外发。将脚本接到 Makefile 的 e2e。
- [ ] 先用显式协议 3 及 `(cd web && npm run build) && node tests/e2e/general_tools.mjs` 验证，预期对比文件和引用可打开。切换前排空可完成的旧任务。同步切换 app.py 默认装配与 CLI 的显式版本，保留引擎 2。旧凭证只读或按原有效协议完成，不兼容等待转待核对或新开提示。移除只服务旧决策的固定 external.1 限制和互斥发布分支，保留旧数据读取与 summary 授权含义。
- [ ] 更新反映旧默认的固定测试和 README。保留原精确约束的独立测试，不能放宽预算或跳过旧聊天回归。记录验收命令、版本、失败与未测项。审查新增探针工具的差异，应只需定义和领域注入。特别核对 test_source_library_workflow.py 的默认协议 2 断言、test_chat_turn_policy.py 的路由绑定和 test_chat_tool_planning.py 的 CLI 断言。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_general_agent_flow.py tests/test_chat_modes_grounding.py tests/test_chat_reasoning.py tests/test_chat_retrieval.py tests/test_source_library_workflow.py`，预期全部通过。再完成下方全量验收。
- [ ] 完成下方验收后按本项清单提交 `git commit -m "Enable general chat tools after real entry point verification"`，再核对提交后状态。

## 全量验收、审查与回退

- [ ] 在同一隔离环境执行以下命令。接口生成无漂移、后端和浏览器测试全部通过，新场景有可下载文件和对应回执。禁止运行 `make acceptance`、`--real-model`。

```bash
node web/scripts/check-api.mjs
git diff --check
git diff --cached --check
make check
make e2e
git diff --check b575a57..HEAD
git status --short --branch
```

- [ ] 用最小失败路径证明 4 次联网和 12 次工具上限，确认超过限额时实际请求数不增加。分别构造失败、取消、未知、预算耗尽、程序重启、相同回执重放。检查普通聊天、临时附件、导入续聊、阅读选段、资料库关闭和第 33 份第 2 页的回归。
- [ ] 单独审查从 `b575a57` 到候选的改动。确认新只读工具无需在循环按名称分支，不新增第二套资料授权或 SQL，外发与交付均复核，旧凭证不会触发新写入。修复后重跑受影响场景和全量验收。
- [ ] 记录测试命令、数量、失败根因、实际操作回执、未验证的第三方模型与真实部署、代码候选 SHA。若最后仅为交接文档提交，列出文档 SHA 与代码 SHA 的差异。不得把计划中的断言当成测试结果。

**回退演练**　只操作临时实例。切换前停接新回合、处理在途调用，保存一致的数据库、受管文件目录和配置快照。在独立目录启动 `b575a57` 与配套的升级前数据，检查普通聊天、资料库和旧回执。保留升级后的数据与待核对操作，不将新数据库直接交给旧程序，不自动再次执行任何外部请求。发布、真实数据切换与主干合并另行授权。
