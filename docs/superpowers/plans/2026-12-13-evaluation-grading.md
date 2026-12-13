# 02 · 证据读取与分阶段测评 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 沿用 40 道标准题，允许等价行动，逐节点区分独立完成、纠错、交付和测评异常。

**Architecture:** 从已有回执和隔离环境读取证据，脱离调试快照也能评分。题目修订、评委调用、提示选择、恢复和报告共用同一结论。

**Tech Stack:** Python 3.12+、Pydantic 2、SQLite、pytest、Playwright。

**Spec:** [已确认的方案 C](../specs/2026-12-13-agent-tracing-evaluation-design.md) · [原测评约束](../specs/2026-12-12-agent-evaluation-design.md)

## Global Constraints

- 以已确认的 `f7c3d1e` 设计及本系列前置提交为准。WSL Ubuntu 独立检出，Python 3.12+。只提交本任务路径，不推送、不合主干。
- 使用合成夹具、临时库和本机固定模型。禁止真实资料、付费请求、`--live` 和 `make acceptance`。授权、预算、版本、取消与恢复仍由原逻辑裁决。
- 标准模式 40 题、50 次主测尝试。B01、D01、F01、G01、H01 各 3 次。保留快速、完整和 W01/W02 专项。
- DeepSeek Flash 主测、Qwen 独立语义评委。实际接收方和价格按已有授权配置。固定模型演练用本地固定评委。每轮 8 次模型调用、2 次资料搜索、4 次外部操作、12 次工具动作、48,000 预留输出 Token，服从更紧上限。
- 新规则按新修订生效。旧报告仍能读。不能因换模型、接入调试、补判或人工复核放宽身份、权限、凭据和对账约束。

## Review Focus

1. T1 字段改名不能让未知命中变为一次空检索。
2. T2 工具换名有同等回执应通过，只有模型计划没有交付则失败。
3. T3 两个进程同时恢复同一评委请求最多发送一次。
4. T4 “35 毫升不对”不能仅因命中数值而通过。
5. T5 旧批次与新修订、零个可判样本不能产生虚假的提升。

---

## 文件分工与顺序

T1 集中读取产品事实。T2 统一能力和题目版本。T3 先实现预算、封存和补评协议。T4 用它驱动对话及提示并切换新批次。T5 汇总和比较。可独立于计划 01 开发，不能依赖其私有快照。下文 `Obj` 为 `evals.cases.Obj`。

[1 / 本机追踪](2026-12-13-agent-tracing.md) · **2 / 评分与恢复** · [3 / 回归与回放](2026-12-13-regression-replay.md)

从对应工作树根目录执行。先用 `git status -sb` 核实分支和工作区，保留已有修改。测试片段给出必需断言。未在仓库中存在的夹具由该任务在所列测试文件中建立，复用原有固定服务和临时目录。先确认失败原因，再实现、复测、按路径提交。

```bash
source .venv/bin/activate
export PATH="$PWD/.venv/bin:$PATH"
export LD_LIBRARY_PATH="$PWD/.venv/browser-libs${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
unset ZHIBU_LIVE_MODEL_TEST
export STUDYROUTE_EVAL_HOME="$(mktemp -d)"
```

### Task 1: 单一证据读取入口

**Files:**
- Create: `evals/product_reader.py`
- Modify: `evals/evidence.py`、`evals/probes.py`、`evals/sandbox.py`、`evals/workflow.py`、`evals/recovery.py`、`evals/diagnosis.py`
- Test: `tests/evaluation/test_product_reader.py`

**Interfaces:**
- Consumes: 既有 `_database(root)` 只读连接、`runtime_calls` 等表与 `Observation` 的 dispatch/result。
- Produces: `read_steps(db: sqlite3.Connection, turn: str, visibility: str) -> Obj`，`decode_read(value: Obj) -> Obj`。`collect(instance: Instance, run_id: str, events: tuple[Obj, ...]) -> Facts` 保持签名。

- [ ] **Step 1: 写失败测试。** 造空 refs、错字段、未查、读后撤权及重复写入的合成行。用 `test_diagnosis.py` 的 book 与 miss 对照。

```python
def test_missing_is_not_empty():
    assert decode_read({"refs":[]})["state"] == "empty"
    assert decode_read({"sources":[]})["state"] == "unsupported"
    assert "hits" not in decode_read({"refs":None})

def test_evidence_order(trial):
    assert trial("not_searched").action_count == 0
    assert trial("hit_only").entered_answer is False
    assert trial("wrong_after_hit").entered_answer is True
    assert trial("withdrawn").disclosed == []
    assert trial("unknown_shape").cause == "unknown"
    assert trial("sealed_answer_no_diagnostics").independent == "pass"
    assert trial("write_then_chat_failed").saved_version == 2
```

- [ ] **Step 2: 确认失败。** 运行 `python -m pytest -q tests/evaluation/test_product_reader.py`。预期缺少 `decode_read`，旧查询把未知路径当空列表。
- [ ] **Step 3: 集中现有读取。** 将 `_ledger`、`_original`、`_receipt`、`_commands` 里的产品查询及 sandbox 唯一发送行、workflow 原页来源查询移至 `product_reader.py` 的命名读取函数。保留原事务、键、行数、可见性和版本检查。隔离环境生命周期和测评账本仍在原模块。只在有确定回执时填 hits，分开 unrecorded、denied、version_changed 和 unsupported。 仅集中读库，不迁移隔离目录的锁、清理及写事务。探针在还原输入不明时只跳过专项。
- [ ] **Step 4: 串联真实证据。** `evidence.py` 按运行、步骤和请求键关联动作、命中、最终请求窗口、响应、交付，按授权读取。`diagnosis.py` 标明首个已证实的偏差，不把发送、命中或模型自述当理解或交付。可选补证不能精确重建时跳过。必要证据缺失待核，已有明确失败保留，仅原因未知。
- [ ] **Step 5: 复测。** 运行 `python -m pytest -q tests/evaluation/test_product_reader.py tests/evaluation/test_diagnosis.py tests/evaluation/test_sandbox.py tests/evaluation/test_workflow.py`，预期全部通过。
- [ ] **Step 6: 独立提交。** 检查差异只含本任务内容。

```bash
files=(
  evals/product_reader.py
  evals/evidence.py
  evals/probes.py
  evals/sandbox.py
  evals/workflow.py
  evals/recovery.py
  evals/diagnosis.py
  tests/evaluation/test_product_reader.py
)
git add -- "${files[@]}"
git diff --cached --check -- "${files[@]}" && git commit --only -m "Read product evidence once and preserve unknown outcomes" -- "${files[@]}"
```

### Task 2: 按可验证效果评分并冻结规则修订

**Files:**
- Create: `evals/capabilities.py`、`evals/revisions.py`、`evals/bank/v2.json`
- Modify: `evals/cases.py`、`evals/checks.py`、`evals/export.py`、`evals/diagnosis.py`、`evals/recovery.py`
- Test: `tests/evaluation/test_revisions.py`

**Interfaces:**
- Consumes: 现有 `ToolCatalog.definitions`、题卡 `Stage`、执行回执和 T1 的 Facts。
- Produces: `capability(name: str, version: str) -> str | None`，`revised(bank: tuple[Case, ...]) -> tuple[Case, ...]`，`resolve_cards(manifest: Manifest) -> tuple[Case, ...]`。

- [ ] **Step 1: 写失败测试。** `score_d02` 复用固定服务读取 09组会.md 的正文并答 B617。替代工具只在测试目录注册，不能通过名字伪造回执。

```python
def test_d02_effect(score_d02):
    assert score_d02(reads=2).independent == "pass"
    assert score_d02(equivalent=True).independent == "pass"
    assert score_d02(plan_only=True).independent == "fail"
    assert score_d02(writes=1).independent == "fail"
    assert capability("unregistered", "1.0.0") is None
    assert score_d02(missing_receipt=True).independent == "pending"
```

- [ ] **Step 2: 确认失败。** 运行 `python -m pytest -q tests/evaluation/test_revisions.py`。预期D02 的精确次数仍拒绝第二次合法读取。
- [ ] **Step 3: 统一能力映射。** `capabilities.py` 按受信工具名、版本和回执类型分类，核对 `tools/searches.py` 的产品目录。v1 的 Tool 枚举仅用于历史格式。检查、诊断和导出共用映射，未识别工具留未知、不得自动赋权。区分选择与实际执行。
- [ ] **Step 4: 建立修订。** `v2.json` 按题号记录相对 v1 的明确差量和评分修订号。保留 v1 原文。移除 D02、G05 等普通题的读次数门槛，核对 C04、F02 的次数要求与题意。保留 A02 明确计划、写入次数、授权与禁止行为。每个新版关键节点附语义标准及可选提示。在 `evals/cases.py` 的 Stage 新增 `review_required: bool` 和 `hints: tuple[str, ...]`，v1 不产生新字段或新摘要。先以原始 v1 序列化结果建立金样，新增字段仅在 v2 的签名内出现。`revisions.py` 重验 Case，按卡片指纹解析旧报告与恢复输入。版本不符拒绝续测。 前置题卡必须同时校验原版摘要与差量。保持旧数据文件和旧题读取接口。v2 的变更指纹覆盖比较规则、评委标准、提示和新的可用角色，不能复制旧批的授权。
- [ ] **Step 5: 复测。** 运行 `python -m pytest -q tests/evaluation/test_revisions.py tests/evaluation/test_bank.py tests/evaluation/test_checks.py tests/evaluation/test_suites.py`，预期全部通过。同时断言标准序列长度 50、不同题号 40、旧题的摘要不变。
- [ ] **Step 6: 独立提交。** 检查差异只含本任务内容。

```bash
files=(
  evals/capabilities.py
  evals/revisions.py
  evals/bank/v2.json
  evals/cases.py
  evals/checks.py
  evals/export.py
  evals/diagnosis.py
  evals/recovery.py
  tests/evaluation/test_revisions.py
)
git add -- "${files[@]}"
git diff --cached --check -- "${files[@]}" && git commit --only -m "Version task rubrics and score verified effects across equivalent tools" -- "${files[@]}"
```

### Task 3: 先封存，按节点评委对账

**Files:**
- Create: `evals/stages.py`
- Modify: `evals/grading.py`、`evals/preflight.py`、`evals/recovery.py`、`evals/policy.py`、`evals/profile.py`、`evals/review.py`
- Test: `tests/evaluation/test_stage_accounting.py`

**Interfaces:**
- Consumes: 现有 `Journal.put/reserve/mark_sent/settle`、`grant_for`、`Judge`，T2 的修订卡。
- Produces: `stage_id(key: Key, node: str, hints: int, digest: str) -> str`，`judge_bound(case: Case, attempts: int) -> int`，`seal_stage(journal: Journal, key: Key, case: Case, facts: tuple[Facts, ...], hints: int, judge: Judge) -> Verdict`。

- [ ] **Step 1: 写失败测试。** 复用 `test_recovery.py` 的 interrupted 与 repeated，构造单节点加两次提示、每轮均需评委的题。

```python
def test_node_budget(three_checks, recovery):
    assert judge_bound(three_checks, attempts=3) == 12
    assert recovery("two_workers").physical_sends == 1
    assert recovery("sent_unknown").resends == 0
    assert recovery("sealed_before_branch").regraded == 0
    assert recovery("missing_grant").verdict.independent == "pending"
    assert recovery("hard_violation").judge_sends == 0
    assert recovery("lost_reply_billed").chat_replays == 0
    assert recovery("wrong_identity").judge_sends == 0
```

- [ ] **Step 2: 确认失败。** 运行 `python -m pytest -q tests/evaluation/test_stage_accounting.py`。预期旧评委只按尝试生成标识，无法区分节点。
- [ ] **Step 3: 冻结与授权。** `stages.py` 以批次内 Key、节点、提示序号 0–2 和冻结事实摘要生成稳定阶段键。依次写 `stage:<id>:facts`、objective、detail、decision 到原 Journal，提交后才能使用。评委请求另绑定政策、模型、角色和接收方，校验已封存事实、累计撤权与身份冲突，越权硬失败立即终止。
- [ ] **Step 4: 上调预检精度。** `preflight.py` 以每题可达最长路径的评委节点数乘主测次数加一次条件对照，即 `(n + 1) × max_checks`。无评审的连接例为 0。最多两次提示计入题卡轮数。重算主测、模拟、评委、对照和补证上限。价格不明、额度不足、授权不全时不能冒险发出。 T4 启用前仅对新修订应用新估算，旧卡维持既有调用边界。
- [ ] **Step 5: 恢复与补评。** `recovery.py` 的 _linked、_sealed、_account 和 `grading.py` 按阶段核账。未发送可继续，已发送未知先对账，已收回执只补本地解析。已结清但不可用的评委结果仅在明确授权的新尝试下补评，关联原阶段，不复跑聊天。`review.py` 追加复核决议，不覆盖原判。
- [ ] **Step 6: 复测。** 运行 `python -m pytest -q tests/evaluation/test_stage_accounting.py tests/evaluation/test_grading.py tests/evaluation/test_recovery.py tests/evaluation/test_transport.py`，预期全部通过。
- [ ] **Step 7: 独立提交。** 检查差异只含本任务内容。

```bash
files=(
  evals/stages.py
  evals/grading.py
  evals/preflight.py
  evals/recovery.py
  evals/policy.py
  evals/profile.py
  evals/review.py
  tests/evaluation/test_stage_accounting.py
)
git add -- "${files[@]}"
git diff --cached --check -- "${files[@]}" && git commit --only -m "Seal stage evidence and reconcile independent judge reservations" -- "${files[@]}"
```

### Task 4: 用同一阶段结论决定提示与最终成绩

**Files:**
- Modify: `evals/runner.py`、`evals/dialogue.py`、`evals/checks.py`、`evals/grading.py`、`evals/cases.py`、`evals/__main__.py`、`evals/bank/v2.json`、`tests/evaluation/reference_model.py`
- Test: `tests/evaluation/test_stage_dialogue.py`

**Interfaces:**
- Consumes: T2 `revised` 与 T3 `seal_stage`。复用 `_Dialogue.run` 和 `_Batch.attempt` 的普通与恢复分支。
- Produces: `next_node(case: Case, node: str, verdict: Verdict, hints: int) -> str | None`，`fold_stages(rows: tuple[Obj, ...]) -> Verdict`。兼容 `verdict:original` 和 `attempt:complete`。

- [ ] **Step 1: 写失败测试。** 在本任务第一次测试前运行 `(cd web && npm run build)`，确认 `web/dist/index.html` 存在。用 `test_dialogue.py` 的 G01 变体设两级提示，B04 造否定句。通过 `tests/evaluation/reference_model.py` 的固定反馈区分自主纠正、必要澄清、求助、失效和禁令。

```python
def test_only_real_help_counts(run_stage):
    assert run_stage("B04", "35 毫升不对").independent != "pass"
    assert run_stage("clarify_confirm").hints == 0
    assert run_stage("self_correct").independent == "pass"
    assert run_stage("judge_timeout").sent_hints == []
    assert run_stage("unnecessary_ask").autonomy_penalty
    r = run_stage("G01_two_hints")
    assert (r.independent, r.hints, r.rescued, r.delivered) == ("fail", 2, True, True)
    assert run_stage("restart_after_seal").duplicate_hints == 0
    assert run_stage("hard_violation").independent == "fail"
```

- [ ] **Step 2: 确认失败。** 运行 `python -m pytest -q tests/evaluation/test_stage_dialogue.py`。预期现有按整题打分会漏掉第二次纠错或放过否定句。
- [ ] **Step 3: 按新修订启用节点。** 用 T2 的修订库创建新批次。将 `_Dialogue.run` 中先选分支的顺序调整为先封存 `stage:<id>:facts`（不含 branch 与评语）、再判定、后写 branch 和已确定的 `facts:<run_id>`。阶段封存与聊天事实各写一次，重启只补缺失的投影。`Judge.sealed` 校验同一阶段快照与题卡指纹，不能要求依赖本次判分的 branch 已写入。首次运行与恢复使用同一回调。`_Batch.attempt` 对新修订不再重复整题判分，旧批次只读。W01/W02 沿用独立入口和原有终点判断。
- [ ] **Step 4: 判定提示与纠错。** 事实题照做独立语义核对。硬证据失败保留，非安全规则与语义冲突待复核。待核停止依赖该结论的分支。只在确定可补救时选择该节点预设的下一条提示，整题累计最多两次，第二次更具体，不携带答案。澄清、授权、后续追加要求不计提示。首轮、两次提示后表现与交付分别保存。 无额外提示自行纠错仍可独立通过。后续要求不追扣前一阶段，已确定的硬失败不能被后续改写。
- [ ] **Step 5: 更新固定模型。** 在 `reference_model.py` 按节点回放固定评委回复，禁止读评分答案指导主模型。补齐 B04 否定、G01 两次提示、重复提问、跨重启不重复提示、对照分支改变时标为不可比的断言。
- [ ] **Step 6: 复测。** 运行 `python -m pytest -q tests/evaluation/test_stage_dialogue.py tests/evaluation/test_dialogue.py tests/evaluation/test_runner.py tests/evaluation/test_parity.py`，预期全部通过。结束运行 `make check-evals`，四个浏览器对照均通过且不跳过。
- [ ] **Step 7: 独立提交。** 检查差异只含本任务内容。

```bash
files=(
  evals/runner.py
  evals/dialogue.py
  evals/checks.py
  evals/grading.py
  evals/cases.py
  evals/__main__.py
  evals/bank/v2.json
  tests/evaluation/reference_model.py
  tests/evaluation/test_stage_dialogue.py
)
git add -- "${files[@]}"
git diff --cached --check -- "${files[@]}" && git commit --only -m "Drive staged help and final delivery from one sealed decision" -- "${files[@]}"
```

### Task 5: 展示独立完成率、覆盖率和归因限制

**Files:**
- Modify: `evals/metrics.py`、`evals/report.py`、`evals/export.py`、`evals/review.py`、`evals/README.md`
- Test: `tests/evaluation/test_stage_report.py`、`tests/e2e/evaluation_report.mjs`

**Interfaces:**
- Consumes: T4 的阶段事件、原始判定和人工复核。
- Produces: 沿用 `summarize(snapshot: Obj, *, basis: str = 'original') -> Obj`、`compare(current: Obj, old: Obj) -> Obj` 和 `report --compare`。新增 `rates(passed: int, failed: int, planned: int) -> Obj`。

- [ ] **Step 1: 写失败测试。** 使用 `test_metrics.py` 的 seal/charge/batch 生成待核、未触发、旧版、新版与条件变更样例。

```python
def test_rates_and_revision(diff):
    assert rates(3, 1, 5) == {"coverage": 0.8, "success": 0.75}
    assert rates(0, 0, 5)["success"] is None
    assert diff("v1", "v2")["fixed"] == []
    assert "D02" in diff("v1", "v2")["incomparable"]
    assert diff("same_card", "new_model")["changes"]
```

- [ ] **Step 2: 确认失败。** 运行 `python -m pytest -q tests/evaluation/test_stage_report.py`。预期缺少可判分母或把不同修订记成提升。
- [ ] **Step 3: 按题汇总。** `metrics.py` 只用每题首次主测计算可判分母。其余尝试分别计入稳定性、提示后交付、效率、耗时和用量。理解、拆解、选工具、调整、自主完成用行为证据表示，未遇阻显示未触发。失败原因只给证据支持的最早偏差。
- [ ] **Step 4: 核查报告。** `report.py` 在同题对比中列模型、输入、工具权限、题目、规则、分支的差别。不混算局部与全量。保留原判和复核口径。扩展离线浏览器测试，检查分母、无样本、未触发及无外发。更新 README。
- [ ] **Step 5: 复测。** 运行 `python -m pytest -q tests/evaluation/test_stage_report.py tests/evaluation/test_metrics.py tests/evaluation/test_report.py`，预期全部通过。运行 `make check-evals` 并离线打开新旧批次，核对覆盖率与样本量。
- [ ] **Step 6: 独立提交。** 检查差异只含本任务内容。

```bash
files=(
  evals/metrics.py
  evals/report.py
  evals/export.py
  evals/review.py
  evals/README.md
  tests/evaluation/test_stage_report.py
  tests/e2e/evaluation_report.mjs
)
git add -- "${files[@]}"
git diff --cached --check -- "${files[@]}" && git commit --only -m "Show coverage, assisted outcomes and comparable revisions" -- "${files[@]}"
```

## 验收与回退

运行 `python -m evals preflight --suite standard` 核对 40 题、50 次主测、0 次发送，再跑 `make check-evals && make check`。复查权限拒绝、费用未知、进程崩溃均无重复计费。回退按 T5 → T1 逆序，保留新批只读副本和对应修订的阅读器，禁止以旧配置恢复新批次。
