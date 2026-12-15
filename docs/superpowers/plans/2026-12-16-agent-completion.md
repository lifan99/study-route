# StudyRoute 通用任务完成判断优化 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 Agent 按用户当前要求和实际成果交付，漏做的只补缺项，做成但缺证明的先核实，卡住时保留成果并说清缺口。

**Architecture:** 由现有 `completion.assess` 区分缺口，`_Run` 决定下一步，`NativeHost` 复用原有回执、回答纠正和来源核验。保留现有权限、接管和计费边界，提示只用于说明判断规则。

**Tech Stack:** WSL Ubuntu、Python ≥3.12、Pydantic 2、SQLite、FastAPI、HTTPX、pytest、Node.js ≥22.13.0、Playwright，沿用仓库依赖。

**Spec:** [已确认的方案 B](../specs/2026-12-16-agent-completion-design.md) 与本计划一同阅读。Fan 在提交 `59fc9c5e1adf0cb6a2d5de017c11e90f9ed457cc` 后确认该稿，以此版本为准。

## Global Constraints

- 满足用户指定的方法、范围和交付方式。可调整自拟步骤，不能凭计划勾选或模型自评证明成果。
- 保留 `complete / continue / partial / wait`。不加任务分类器、通用复核轮次、新状态或新工具，不改变评分标准、数据库和公共协议。
- 普通成功路径不多问模型一次。确需补核时只用同一模型、一次现有纠正额度，无工具、无先前自评。保留必要的来源核验预算。
- 确认只授权当前预览。取消、撤权、待确认、拒绝、费用或写入结果未知优先服从原有停止、等待或对账流程。不得为补证重复写入。
- 诊断只记步骤、受限原因和次数。文件名和入口服从显示时的权限。不得按题号、文件名或示例用语写特例。
- 仅用隔离数据和固定模型。不读真实资料或密钥，不调用供应商，不执行 `make acceptance`，不推送、合并或部署。

## Review Focus

- **R1 · T01** 已确认保存但回执串到同名旧版本，即使模型说成功也不能认领本次写入或再次提交。
- **R2 · T02** 用户只要求一项可证实的操作时，漏掉总结仍能交付。多要求一句解释就不能靠同一回执报全完成。
- **R3 · T03** 补核发送前后进程接管，或权限在两次请求间变化，不得重复扣费、重写文件或外发旧输入。
- **R4 · T04** 等待后只改变调用编号、措辞或顺序，不再获得尝试机会。另一项可独立完成的工作仍能继续。
- **R5 · T05** 最后一页、段尾或同名新版藏有答案，摘要、截断片段和不同版本拼接都不能证明全文没有提及。

---

## 改动范围与执行约定

沿用 `~/worktrees/study-route/agent-planning-fix` 的 `codex/agent-planning-fix`。实施从包含本计划的干净提交开始，先记录 `START`。若有新改动先核对差异，保留用户现场。依次完成五项，每项先运行新增测试见到预期失败，再做最小修改并回归。已通过的对照只保留，不为了制造失败而改断言。每次提交前用 `git diff` 复核限定路径，`save_task` 只传本项实际改动文件。

| 位置（`S=src/study_route`） | 职责 |
|---|---|
| `$S/agent/completion.py` | 核对目标与事实，判断缺口和可直接交付的操作 |
| `$S/agent/loop.py` | 选择补做、补核、等待或停止，恢复时遵守同一决定 |
| `$S/activities/chat_turn.py`、`$S/agent/chat_model.py` | 组装获准输入、调用现有回答纠正和来源核验、生成安全说明 |
| `$S/runtime/delivery_issue.py`、`$S/runtime/decision_items.py` | 限定诊断枚举与可恢复的纠正标记 |
| `$S/activities/chat_support.py` | 按最终核验实际看到的内容限制否定结论 |
| `tests/`、[进度记录](../agent-core-progress.md) | 各项测试就近放在现有文件，最后记录证据和限制 |

在同一 Bash 会话初始化并核对隔离脚本。`offline` 每次使用临时 HOME 和数据目录。前置检查失败先恢复隔离条件。

```bash
cd ~/worktrees/study-route/agent-planning-fix
S=src/study_route
START=$(git rev-parse HEAD)
git status -sb
test "$(git branch --show-current)" = codex/agent-planning-fix
git merge-base --is-ancestor 59fc9c5 "$START"
git diff --stat 59fc9c5 "$START"  # 确认只增加计划文件
test -z "$(git status --porcelain)"
isolation=.superpowers/agent-core-evidence-2026-12-14/t17/offline.sh
cat "$isolation"
offline() {
  env -i PATH=/usr/local/bin:/usr/bin:/bin HOME="$HOME" LANG=C.UTF-8 \
    bash --noprofile --norc -ec '
      source "$1"; shift
      test "$ZHIBU_DATA_DIR" = "$HOME/data" && test "$TMPDIR" = "$HOME" || exit 1
      test "$npm_config_offline" = true
      exec "$@"
    ' _ "$isolation" "$@"
}
pt() { offline .venv/bin/python -m pytest -q "$@"; }
save_task() {
  local msg="$1"
  shift
  git add -- "$@" && git diff --cached --check -- "$@" && git commit --only -m "$msg" -- "$@"
}
```

[三文件合并记录](../agent-core-progress.md)表明文件已正确保存一次，聊天仍显示部分完成。历史记录不足以判定当时缺的是哪种证明。下面的固定回复用于区分原因，不能据此宣称还原了当时模型的输出。

### Task 1: T01 用真实聊天入口区分漏做、漏报和回执异常

**Files:** 修改 `$S/agent/completion.py`、`$S/agent/loop.py`、`$S/runtime/delivery_issue.py`。测试 `tests/test_goal_delivery.py`、`tests/test_native_acceptance.py`。

**Interfaces:** 沿用 `assess(goal: dict, facts: tuple[ToolFact, ...], review: dict | None) -> Decision`。为内部 `Decision` 增加默认 `reason: str | None = None`，后续任务只按下列明确原因分流，未识别情况沿用原处理。

- [ ] **1. 建立入口对照。** 保留 `test_group_delivery_from_activity`，旁边新增 `test_group_completion_evidence`。同样从 `/api/projects/{project_id}/runs/activity` 提交、确认预览、读取聊天历史和下载文件。末次用 `answer(raw)` 避开 `NativeResponder` 自动填满 `review`，记录原始决定和调用，T03 再核对显示结果。
- [ ] **2. 写判断测试。** `test_completion_gap_reason` 按 `test_omitted_second_goal` 的 `admitted / append / host.review_goal` 创建任务，给 `goal` 补上 `answer="已追加"`。R1 分别替换 effect ID、操作、目标和版本，另测撤权与待确认。核心断言如下。

```python
assert assess(goal, (fact,), None).reason == "review_missing"
assert assess(goal, (wrong_version,), None).reason == "effect_unproven"
assert assess(goal, (fact,), DONE | {"missing": ["整理计划"]}).missing == ("整理计划",)
assert assess(goal, (fact,), DONE | {"missing": ["整理计划"]}).reason == "work_missing"
assert writes == 1 and len(reads(tmp_path)) == 3
assert issue == {"stage": "completion", "reason": "review_missing", "used": 0}
```

- [ ] **3. 验红。** `pt tests/test_goal_delivery.py tests/test_native_acceptance.py -k 'completion_gap_reason or group_completion_evidence'`。预期缺少细分原因或诊断。若失败于请求脚本或测试自动补齐，先纠正夹具。
- [ ] **4. 细分证据。** 在 `assess` 保留不可用、真实等待与拒绝的优先级。先用 `_effects_confirmed` 核对已发生操作，错配或未知为 `effect_unproven`。已明确缺少的独立交付项为 `work_missing`，不能把已生效的动作也放入 `missing`。需要自检而缺整份或漏报已有证明的项目为 `review_missing`，格式或修订不符为 `review_invalid`。无依据的已读声明为 `evidence_gap`。单纯漏列且没有成果证明的已声明项目保留原缺项处理，不能自动算完成。
- [ ] **5. 留下诊断。** 在 `_Run._normalize(self, proposal, window)` 和 `_accept(self, plan, step, window)` 复用 `_assess`，恢复引用区间后结果一致。把上述原因加入 `delivery_issue._REASONS["completion"]`，复用现有 `issue` 和 `record_issue`，不另存草稿、原文、路径或调用参数。
- [ ] **6. 验绿。** `pt tests/test_goal_delivery.py tests/test_native_acceptance.py -k 'completion or review or group_delivery'`。新增用例和原回执保护全部通过，成功对照仍为三次 `decide`、一次 `verify`。
- [ ] **7. 提交。** `save_task "fix: distinguish delivery gaps from missing review evidence" $S/agent/{completion,loop}.py $S/runtime/delivery_issue.py tests/test_{goal_delivery,native_acceptance}.py`

### Task 2: T02 证据齐全时直接给出可核实的交付说明

**Files:** 修改 `$S/agent/completion.py`、`$S/activities/chat_turn.py`。测试 `tests/test_goal_delivery.py`、`tests/test_native_acceptance.py`。

**Interfaces:** 消费 T01 的 `assess` 和 `NativeWindow.snapshot / facts`。新增纯函数 `completion.receipt_text(goal: dict, facts: tuple[ToolFact, ...]) -> str | None`。`chat_turn._draft(window: NativeWindow, text: str, *, repair: bool = False) -> dict` 保持原签名。

- [ ] **1. 写 R2 对照。** `test_receipt_only_delivery` 沿用 `test_confirmed_delete_after_listing_preserves_final`，只把最后回复换成含 `kind="answer"` 和有效逐项检查、缺 `text` 的对象。`test_receipt_never_proves_content` 分别追加“并解释原因”、指定处理方法、合并三份讲义、撤权、拒绝、错版和未知结果。另测模型直接回空白、伪造 `done` 或夹带工具字段时不能放宽解析。

```python
assert receipt_text(delete_goal, (deleted,)) == "已按要求完成操作。"
assert all(receipt_text(g, fs) is None for g, fs in unproven_cases)
assert not result.get("reason") and output(client, run)["text"] == "已按要求完成操作。"
assert len(script.requests) == 3 and len(result["chat_runtime"]["effects"]) == 1
```

- [ ] **2. 验红。** `pt tests/test_native_acceptance.py tests/test_goal_delivery.py -k 'receipt_only or receipt_never'`。基线对缺总结走格式纠正，出现额外请求。
- [ ] **3. 明确证明条件。** 在 `completion.py` 复用 `_available`、`_effects_confirmed` 和当前 `required_effects`。仅当全部有效要求都能由匹配的已生效操作直接证明，且没有待答、正文、来源、方法或阅读义务时返回固定短句。用具名删除验证正例。动词匹配、确认预览或同名文件都不足以覆盖整个请求，证据不足返回 `None`。
- [ ] **4. 只补缺失的总结。** 在 `_draft` 解析后、严格校验前，仅对`kind="answer"`、`citations=[]`、非部分完成、已有完整有效检查且仅缺 `text` 的对象尝试短句。走回原 `_validated → assess → finish`，保留未读和来源限制。不要放宽 `_NativeDraft` 或直接把空响应变成成功。独立回执沿用显示时的权限投影，短句不嵌入目标名。
- [ ] **5. 验绿。** `pt tests/test_goal_delivery.py tests/test_native_acceptance.py -k 'receipt or confirmed_delete or review or group_delivery'`。正例不增加请求，所有负例仍要求独立证明，原 `assess(goal, (fact,), None)` 保持 `partial`。
- [ ] **6. 提交。** `save_task "fix: deliver proven actions when only summary text is absent" $S/agent/completion.py $S/activities/chat_turn.py tests/test_{goal_delivery,native_acceptance}.py`

### Task 3: T03 缺少验证时复用一次无工具纠正，接管后不重做

**Files:** 修改 `$S/agent/loop.py`、`$S/agent/chat_model.py`、`$S/activities/chat_turn.py`、`$S/runtime/decision_items.py`。测试 `tests/test_native_acceptance.py`、`tests/test_chat_support.py`、`tests/test_decision_items.py`、`tests/test_correction_budget.py`。

**Interfaces:** 消费 T01 的 `Decision.reason` 和 T02 的 `_draft`。沿用 `NativeWindow.answer_key` 与 `NativeHost.repair_answer(self, window: NativeWindow, step: str, key: str) -> dict`，增加仅限内部的关键字参数 `completion: bool = False`。工具、用户请求和返回格式不变。

- [ ] **1. 收紧 T01 入口测试。** `test_group_completion_evidence` 要求按顺序合并三份原文并解释联系。核对实际正文，第三条仅在出处里出现仍算缺项。模拟正文齐全而解释缺自检、只有回执、补核仍不确定和预算不足。以实际发出的无工具 `answer.*` 请求计次，排除原有来源核验。

```python
assert writes == 1 and len(reads(tmp_path)) == 3
assert not repair_request.get("tools") and "旧自评标记" not in str(repair_request)
assert [m["role"] for m in repair_request["messages"]] == ["system", "user"]
assert normal_repairs == receipt_only_repairs == no_budget_repairs == 0
assert len(repair_requests) == 1 and not verified_result.get("reason")
assert unresolved_repairs == 1 and not incomplete_body_accepted
assert uncertain_result["reason"] == "partial" and "尚未核实" in uncertain_text
```

- [ ] **2. 写 R3 接管测试。** `test_completion_repair_takeover` 复用 `_capture_services / _take_over`，覆盖发送前、已记账、已结算、取消、撤权、换版、费用未知。`test_completion_repair_marker` 拒绝混合动作、假摘要和未知标记。`test_completion_repair_budget` 覆盖格式纠正已用、回复尝试调工具、核验预算不足。

```python
assert sends_before + sends_after == expected_sends  # 发送前可安全恢复或已发送共 1，提前撤权或无额度共 0
assert writes_after == writes_before == 1
assert not leaked_inputs and not reopened_tools and not second_confirmation
```

- [ ] **3. 验红。** `pt tests/test_{native_acceptance,chat_support,decision_items,correction_budget}.py -k 'group_completion_evidence or completion_repair'`。预期漏报直接结束、无法补核或标记未识别。
- [ ] **4. 复用现有接管路径。** 在 `_normalize` 只对可由手头证据核实的 `review_missing` 或可纠正的 `review_invalid` 写入 `answer_error="completion"` 和 `window_digest`，不保存失败回复。过期目标、真实缺项、明确不支持、拒绝或错配回执不得进入此分支。`decision_items.items(plan: dict) -> tuple[dict, ...]` 仅对回答允许新增值，保留原严格字段和摘要校验。`_accept / _restore` 复用现有 `answer.*` 父子关系及已结算检查点，用同一资格条件处理首次执行和恢复。
- [ ] **5. 核对真实成果。** 在 `chat_turn.py` 以 `writes.committed(db, tid)` 配对当前 effect，再用 `writes.check_published(db, proof)` 核验实际版本。优先用获准的本地信息比对正文，排除引用附录。若只剩解释待核实，只提供获准的三份依据和已核实的交付事实。`review_input` 的 `verified` 只有操作信息，不能凭它断言内容齐全，也不能因写入成功扩大模型的读取范围。
- [ ] **6. 限制补核输入。** 在 `repair_answer` 的补核分支，从重新授权的窗口仅取当前要求、需核查的成果和对应依据，排除历史、自评、非相关记忆、工具定义和旧调用对。沿用原 `decide` 的发送前授权、输入登记、版本和额度检查，实际发送才消耗 `answer_key`。若只见回执又需要核对正文，或保不住核验预算，零次补问，保留缺口。`chat_model.py` 的纠正提示按现有最终回答格式逐项核对，禁止执行动作。
- [ ] **7. 处理核对结果。** 补核经 `_assess` 和 `NativeHost.finish` 走正常内容及来源核验。不得由 `answer.*` 重启规划。核实不了时说明具体缺口，例如“文件已保存，三份变更是否全部写入尚未核实。”仅展示有权查看的回执。记录实际消耗 `used=0/1`，不重问已有明确结论的核验。
- [ ] **8. 验绿。** `pt tests/test_{native_acceptance,chat_support,decision_items,correction_budget}.py`。检查发送次数、回执、重启后历史和文件字节。原成功路径、普通聊天和原格式纠正调用数不变。
- [ ] **9. 提交。** `save_task "fix: recover missing completion checks without replaying actions" $S/agent/{loop,chat_model}.py $S/activities/chat_turn.py $S/runtime/decision_items.py tests/test_{native_acceptance,chat_support,decision_items,correction_budget}.py`

### Task 4: T04 只补真正缺少的工作，保留其他成果

**Files:** 修改 `$S/agent/loop.py`、`$S/agent/group_execution.py`、`$S/agent/chat_model.py`。测试 `tests/test_agent_loop.py`、`tests/test_native_acceptance.py`。

**Interfaces:** 消费 T01 的 `Decision.missing: tuple[str, ...]` 和 T03 的不可重开工具约束。保留 `_Run._progress(self, reason, missing=(), *, key=None, tool=None)` 的布尔结果和 `group_execution.blocked(run, node, item, *, step=None)` 的返回契约。

- [ ] **1. 写缺项对照。** `test_required_delivery_survives_replanning` 比较自拟配图和用户明确要求配图，再改为用户指定材料、方法或文件交付。`test_repair_only_unfinished_item` 用追加后还要整理计划的例子，核对只补计划。已核实文件确实需改时，必须产生新预览并等待确认，拒绝后保留原版。
- [ ] **2. 写 R4 对照。** `test_stalled_item_keeps_independent_delivery` 在同一任务重排缺项、换调用 ID、等待后接管，核对独立项仍完成。`test_correctable_gap_before_question` 对照可自行修正的参数、必须由用户选择的信息、需要授权的写入。断言使用实际请求、交互卡片和提交记录。

```python
assert optional_finished and not required_finished
assert remaining == ("整理计划",) and writes == 1
assert spent_before_wait == 1 and repeated_sends_after_wait == 0
assert independent_finished and kept_receipt
assert self_repair_questions == 0 and necessary_questions == 1
assert unchanged_until_approved and not retried_after_refusal
```

- [ ] **3. 验红。** `pt tests/test_agent_loop.py tests/test_native_acceptance.py -k 'required_delivery or repair_only_unfinished or stalled_item or correctable_gap'`。重点复现缺项导致整轮提前停止或笼统说明丢失具体缺口。已符合的分支只保留测试。
- [ ] **4. 只传有效缺口。** 在 `_Run._accept` 只让明确可执行的缺项进入原纠正流程。沿用 `_applied`、预览和确认约束。对可公开的缺口说明欠缺的交付、是否需要用户介入，撤权后改用不含原文的说明。`chat_model.py` 提醒模型优先自助补齐，只有缺用户信息、决定或授权才请求交互，单靠文字 `wait` 不能暂停。
- [ ] **5. 保留有效进展。** 在 `_progress`、`group_execution.blocked` 和恢复路径复用现有纠正键、已读对象及参数纠正记录。只认目标相关的新证据、有效参数修正或真正完成一项。重复尝试耗尽后停该项，不续费、不重开放弃的操作。有独立可行项时沿用已有工具过滤继续，保留已证实结果，全部停滞才结束。不要新建计数器。
- [ ] **6. 验绿。** `pt tests/test_{agent_loop,group_execution,goal_delivery,correction_budget,native_acceptance}.py`。原有等待、跨段、重复计划、用户主动再次要求相同操作等对照均通过。
- [ ] **7. 提交。** `save_task "fix: continue independent work without repeating settled actions" $S/agent/{loop,group_execution,chat_model}.py tests/test_{agent_loop,native_acceptance}.py`

### Task 5: T05 让完整核查后的“没有写”可交付，并验收整条路径

**Files:** 修改 `$S/activities/chat_support.py`、`$S/activities/chat_turn.py`、`$S/agent/chat_model.py`、`docs/superpowers/agent-core-progress.md`。测试 `tests/test_library_pages.py`、`tests/test_chat_support.py`。复用 `$S/materials/library.py`、`$S/activities/chat_evidence.py` 和 `$S/activities/tool_steps.py`，不改资料存储和工具。

**Interfaces:** 复用 `SupportReview.answers_question`、`ClaimCheck.sources`、`chat_evidence.in_window(packet: dict, citations: list[dict]) -> bool`。在 `chat_support.py` 新增纯函数 `covers_scope(expected: dict[str, str], shown: dict[str, str]) -> bool`，输入为指定版本范围内的段落 ID 到完整正文的映射，输出只说明覆盖，不代替语义判断。

- [ ] **1. 写 R5 对照。** `test_notice_absence_needs_whole_scope` 按 `test_registered_reader_returns_exact_page_only` 构造两页通知，沿用 T01 的原生聊天入口，用同一组引句分别问“这份通知有没有写返程车次”和“查清返程车次”。再测车次确实出现在末页、缺页、空检索、仅摘要、页读取异常、混版、同名异件、撤权。`test_absence_after_packet_fit` 覆盖标记遗漏，并让截断发生在正文第 1600 字符之后或最终请求裁剪时，模拟核验误报支持。

```python
assert covers_scope(full, full) and not covers_scope({}, {})
assert not covers_scope(full, first_page) and not covers_scope(full, cropped)
assert not existence_result.get("reason") and "没有写" in existence_text
assert value_result["reason"] == "unverified_evidence" and real_page_opens
assert found_on_last_page and not published_false_absence
assert not any(published_absence_for_incomplete_inputs)
```

- [ ] **2. 验红。** `pt tests/test_library_pages.py tests/test_chat_support.py -k 'notice_absence or absence_after'`。预期缺少范围校验，或只凭局部引句就接受“没有写”。
- [ ] **3. 核对实际看到的范围。** 在 `chat_turn._stage` 的 `review_packet` 完成 `fit_packet` 后，按当前授权、明确指定的资料 ID、版本和页范围，用 `edition_info / page_issues / unit_contents` 核对同一解析版本。全文须覆盖第 1 页至末页，指定页只查该页。`covers_scope` 要求非空、所有必需段落的 ID 和完整文本逐一一致。不能确定对象、缺页、解析问题、部分不可见或截断均不能证明不存在。本地按需核对，不补发正文，不为普通问答扫描全库。
- [ ] **4. 再核对回答是否切题。** 在内部 `ClaimCheck` 增加 `requires_full_scope: bool = False`。调整 `_VERIFY`，逐句标记依赖范围的“未提及”，区别原文明说的否定。对明显表示未提及的句子在 `matches_evidence` 旁做保守复查，不能靠漏标绕过覆盖检查。沿用 `answers_question` 与真实引句编号，问具体车次只答“没有写”不能通过。对依赖完整范围的断言在 `_finish` 发布前校验同一次实际核验的覆盖结论，通过 `review_digest` 绑定已裁剪输入，接管后同样核对。范围不足剔除该句，其余有据内容保留。禁止用检索为空、`insufficient` 或模型的 `supported` 单独判成功。正常肯定回答保持原调用数。
- [ ] **5. 验绿。** `pt tests/test_{library_pages,chat_support,native_acceptance,agent_loop}.py`。全部通过，来源可打开正确原页，撤权、换版和核验接管后均不能复用失效证据。
- [ ] **6. 提交实现。** `save_task "fix: require full authorized coverage for absence claims" $S/activities/{chat_support,chat_turn}.py $S/agent/chat_model.py tests/test_{library_pages,chat_support}.py`
- [ ] **7. 在干净实现提交串行验收。** 逐条记录 SHA、退出码、耗时、通过、失败、跳过和首个错误。构建失败先恢复构建条件，其他独立项照跑。

```bash
git status -sb
git rev-parse HEAD
offline npm --prefix web run build
offline make check
offline make check-evals
offline make e2e
offline node tests/e2e/chat_process.mjs
offline node tests/e2e/workflow_integration.mjs
git diff --check 59fc9c5 HEAD
```

- [ ] **8. 独立终审。** 对照 `git diff "$START" HEAD` 排查重复权限判断、额外模型调用和重放写入。要求命令退出码全为 0，新增测试无跳过。逐项披露环境跳过，不能用旧报告替代。修复后重验受影响路径。
- [ ] **9. 交接。** 在 `docs/superpowers/agent-core-progress.md` 记录实现提交、R1–R5、聊天对照的请求与写入次数、已验证及仍未知的原因。离线验证不能证明真实模型已经恢复。回退时先停止接入候选，使用 `START` 的独立副本恢复原程序，保留原有数据库和回执，待对账工作不得重放。
- [ ] **10. 提交记录。** `save_task "docs: record completion checks and remaining limits" docs/superpowers/agent-core-progress.md`，再运行 `git diff --check "$START" HEAD && git status -sb`，期望无空白错误、无意外改动。
