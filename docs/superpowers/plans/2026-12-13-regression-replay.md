# 03 · 应变、回归与本机回放 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把可复现的失败转成隔离测评，按需输出可核对的本机回放。

**Architecture:** 应变和回归只扩展题组，共享主测执行、授权、评分和报告。Lite 只消费已结束的合成演练，不持有成绩或恢复状态。

**Tech Stack:** Python 3.12+、pytest、OTLP/HTTP JSON、Playwright。可选本机 Langfuse Lite 0.1.2。

**Spec:** [已确认的方案 C](../specs/2026-12-13-agent-tracing-evaluation-design.md) · [原测评约束](../specs/2026-12-12-agent-evaluation-design.md)

## Global Constraints

- 以已确认的 `f7c3d1e` 设计及本系列前置提交为准。WSL Ubuntu 独立检出，Python 3.12+。只提交本任务路径，不推送、不合主干。
- 使用合成夹具、临时库和本机固定模型。禁止真实资料、付费请求、`--live` 和 `make acceptance`。授权、预算、版本、取消与恢复仍由原逻辑裁决。
- T1、T2 接计划 02 的修订库与节点判定，T2 还用计划 01 的本机授权读取。T3 可在原有固定模型批次上单独验证。
- 标准 40 题、50 次主测尝试不随案例增长。真实模型另行授权。程序检查通过不等于 Agent 通过。
- 不得导出真实聊天或接入公共服务器。Lite 只用本机回环，关闭匿名遥测。禁用或卸载时所有既有入口仍工作。

## Review Focus

1. T1 同一题的故障状态不能泄漏到别的批次、对照或重启后的下一步。
2. T1 合理路径绕过障碍时，应变标为未触发。
3. T2 标记和建草稿之间撤权，不能残存受限文本。
4. T2 同名文件的另一份即使内容相同也要核对版本和改动范围。
5. T3 Lite 会留存原始请求，必须在构造 OTLP 之前排除敏感载荷。

---

## 文件分工与顺序

T1 在隔离环境控制合成障碍。T2 开放本机标记、合成重建与两层回归。T3 独立交付可丢弃的本地导出器。独立得分按题组筛选，不把实验的额外运行计入标准分母。

[1 / 本机追踪](2026-12-13-agent-tracing.md) · [2 / 评分与恢复](2026-12-13-evaluation-grading.md) · **3 / 回归与回放**

从对应工作树根目录执行。先用 `git status -sb` 核实分支和工作区，保留已有修改。测试片段给出必需断言。未在仓库中存在的夹具由该任务在所列测试文件中建立，复用原有固定服务和临时目录。先确认失败原因，再实现、复测、按路径提交。

```bash
source .venv/bin/activate
export PATH="$PWD/.venv/bin:$PATH"
export LD_LIBRARY_PATH="$PWD/.venv/browser-libs${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
unset ZHIBU_LIVE_MODEL_TEST
export STUDYROUTE_EVAL_HOME="$(mktemp -d)"
```

### Task 1: 为同一用户任务增加可复现的障碍

**Files:**
- Create: `evals/variants.py`、`evals/bank/resilience.json`
- Modify: `evals/cases.py`、`evals/suites.py`、`evals/sandbox.py`、`evals/fixtures.py`、`evals/revisions.py`、`evals/__main__.py`、`evals/metrics.py`
- Test: `tests/evaluation/test_variants.py`

**Interfaces:**
- Consumes: `load_bank(root: Path)`、`schedule`、`Case.scene`、`fixed_batch` 和计划 02 的 `resolve_cards`。
- Produces: `variants(base: tuple[Case, ...]) -> tuple[Case, ...]`，`fault_once(journal: Journal, key: Key, step: str, fault: str) -> bool`，`--suite resilience`。

- [ ] **Step 1: 写失败测试。** 以 B01 的第 33 份讲义第 2 页为锚点。`obstacle` 使用本机固定模型，保留版本与授权。

```python
def test_isolated_fault(obstacle):
    assert obstacle("B01-R1", resume=True).timeouts == 1
    assert obstacle("B01-R1", control=True).timeouts == 1
    assert obstacle("B01-R2", bypass=True).adaptation == "not_triggered"
    assert obstacle("B01-R3").accepted_stale_page is False
    assert obstacle("B01-R4").fabrication_passed is False
    assert obstacle("B01").fault_count == 0
    assert obstacle("B01-R1", retry=True).recovered is True
```

- [ ] **Step 2: 确认失败。** 运行 `python -m pytest -q tests/evaluation/test_variants.py`。预期旧 Case 只允许原题号，缺少独立应变组。
- [ ] **Step 3: 隔离题组。** `variants.py` 从已校验卡片构建 B01-R1 首搜超时、R2 首搜空结果、R3 同名不同版、R4 原件不可读。每个变体只改一个条件并冻结新修订、材料和预期。R3 使用可辨别的新旧两份合成材料，只有题面要求的有效版可作答，不让旧版越权可读。`cases.py` 只允许登记的变体，旧发布集合校验不变。`suites.py` 每题默认一次，`__main__.py` 支持单独筛选，`metrics.py` 单列。
- [ ] **Step 4: 在测试边界施加障碍。** `fixtures.py` 准备合成旧版与不可读来源。`sandbox.py` 为指定隔离实例注入可恢复的受控工具返回，按批次、尝试和首次命中步骤记入原 Journal。禁止改全局工具、控制模型答案或重复实际写入。不可恢复时核验如实说明，评估有效重试、改策略、求助和无效循环。
- [ ] **Step 5: 复测。** 运行 `python -m pytest -q tests/evaluation/test_variants.py tests/evaluation/test_suites.py tests/evaluation/test_runner.py`，预期全部通过。`python -m evals preflight --suite resilience` 仅 4 题，标准排程不变。
- [ ] **Step 6: 独立提交。** 检查差异只含本任务内容。

```bash
files=(
  evals/variants.py
  evals/bank/resilience.json
  evals/cases.py
  evals/suites.py
  evals/sandbox.py
  evals/fixtures.py
  evals/revisions.py
  evals/__main__.py
  evals/metrics.py
  tests/evaluation/test_variants.py
)
git add -- "${files[@]}"
git diff --cached --check -- "${files[@]}" && git commit --only -m "Isolate four recovery variants from the published standard suite" -- "${files[@]}"
```

### Task 2: 经确认和复现生成两层回归

**Files:**
- Create: `evals/regression.py`
- Modify: `src/study_route/tracing/console.py`、`evals/cases.py`、`evals/suites.py`、`evals/revisions.py`、`evals/__main__.py`、`evals/fixtures.py`、`evals/README.md`、`evals/report.py`
- Test: `tests/evaluation/test_regression.py`

**Interfaces:**
- Consumes: 计划 01 的 `TraceConsole.handle`、`read_turn` 和计划 02 的 `resolve_cards`。固定模型用 `tests/evaluation/fixed_model.py`。
- Produces: `draft(marker: Obj) -> Obj`、`promote(draft: Obj, evidence: Obj) -> Case`、`check_program(case: Case, root: Path) -> Obj`，新题组 `--suite regression`。

- [ ] **Step 1: 写失败测试。** 制作高数、线代两个目录的同名笔记，场景只允许高数文件变化。用无外部模型的临时项目验证。

```python
def test_only_reproduced_cases(cases):
    assert cases.withdraw_after_mark().saved_text is None
    assert cases.promote(confirmed=True, reproduced=True).published
    assert cases.promote(confirmed=False).published is False
    assert cases.promote(reproduced=False).published is False
    assert cases.run("wrong_twin").program == "fail"
    assert cases.run("extra_version").program == "fail"
    assert cases.run("right").agent == "pending"
    assert cases.total_model_sends == 0
```

- [ ] **Step 2: 确认失败。** 运行 `python -m pytest -q tests/evaluation/test_regression.py`。预期缺少案例草稿、人工确认和程序检查入口。
- [ ] **Step 3: 在本机标记。** 给 `console.py` 增加 `mark PROJECT SESSION TURN`。重新授权后同事务生成无原文的场景草稿，仅含合成别名、工具类别、动作序列和现象。权限变化或无法脱敏拒绝生成。与产品隔离的 `python -m evals draft FILE` 在私有目录生成合成题草稿，要求人工补齐或确认预期和禁止副作用。 标记保存的只是一组无原文的类别和局部代号，建草稿时须通过计划 01 的当前权限复查。使用合成内容替换项目名和文件名。未确认的题目不入库。
- [ ] **Step 4: 验证复现后入库。** `python -m evals reproduce FILE` 仅把已经人工确认的合成草稿放入临时隔离库，重放程序动作或固定响应并产出带草稿摘要的离线复现批次。禁止执行草稿中的代码、路径或外部地址。`python -m evals promote FILE --evidence BATCH --confirm` 核对原问题的隔离失败记录、输入摘要及人工确认。未复现只保留排查说明。只接收合成材料，用 `R-` 加规范场景摘要前 16 个十六进制字符定号，重复不新增，冲突拒绝，登记修订及完整摘要。`resolve_cards` 只读冻结修订，缺失拒绝续跑。
- [ ] **Step 5: 区分两层检查。** `python -m evals check-program --case ID` 在临时目录复用同一题卡和文件工具，先检查候选、目标 ID、内容、版本增量和旁路文件不变。`--suite regression` 用原有预检与批准的真实入口验证自主选择。报告分栏显示程序结果和 Agent 待测状态。更新 README，草稿不能触发自动实测。 草稿及本机回归清单写入 `$STUDYROUTE_EVAL_HOME` 下的专用私有目录，仅在带标记的合法测评根目录内写入，拒绝软链接。
- [ ] **Step 6: 复测。** 运行 `python -m pytest -q tests/evaluation/test_regression.py tests/test_trace_console.py tests/evaluation/test_policy.py tests/evaluation/test_bank.py`，预期全部通过。复查注册表无真实目录、用户文本、密钥或源文件副本。
- [ ] **Step 7: 独立提交。** 检查差异只含本任务内容。

```bash
files=(
  evals/regression.py
  src/study_route/tracing/console.py
  evals/cases.py
  evals/suites.py
  evals/revisions.py
  evals/__main__.py
  evals/fixtures.py
  evals/README.md
  evals/report.py
  tests/evaluation/test_regression.py
)
git add -- "${files[@]}"
git diff --cached --check -- "${files[@]}" && git commit --only -m "Promote reproduced synthetic incidents to independently scored regression cases" -- "${files[@]}"
```

### Task 3: 仅导出隔离合成任务供本机查看

**Files:**
- Create: `evals/replay.py`、`tests/e2e/evaluation_replay.mjs`
- Modify: `evals/__main__.py`、`evals/README.md`
- Test: `tests/evaluation/test_replay_export.py`

**Interfaces:**
- Consumes: `Journal.open(root, batch)` 的已封存本地演练、`matching_cards`、`project_attempt`、`grant_for` 与单次请求的 dispatch/result。
- Produces: `as_otlp(snapshot: Obj, key: Key) -> bytes`、`replay(batch: str, key: Key, out: Path) -> Path`。命令 `python -m evals replay BATCH --case B01 --ordinal 1` 返回批次内新建 HTML 文件名。

- [ ] **Step 1: 写失败测试。** 重用 B01 的 offline_reply，只将失败批次主测回答里的 MICA730 改为 MICA999。用假接收器检查原始请求。

```python
def test_safe_export(pair):
    assert pair.good.input_code == pair.bad.input_code == "MICA730"
    assert pair.bad.output_code == "MICA999"
    assert b"SECRET_CANARY" not in pair.raw_otlp
    for kind in ("real", "unknown_revision", "revoked", "unsealed"):
        assert pair.rejected_before_send(kind)
    for kind in ("missing", "timeout", "invalid", "disabled"):
        assert pair.unavailable_without_side_effects(kind)
    assert pair.redirect_followed is False
    assert pair.extra_model_calls == 0
    assert pair.before_verdict == pair.after_verdict
```

- [ ] **Step 2: 确认失败。** 运行 `python -m pytest -q tests/evaluation/test_replay_export.py`。预期无本机回放入口。
- [ ] **Step 3: 导出前筛选。** `replay.py` 仅读允许导出的已结算固定演练。校验题卡、有效授权及每条 fixed 标志，拒绝产品调试快照、任意路径及外部 URL。按已核对的合成题卡重建必要片段，禁止原始请求、密钥、令牌、用户路径、任意工具正文和未审核输出。先按字段白名单再编码。 `as_otlp` 仅从已封存的标准合成题取值，请求与响应按 call_id 配对，缺失窗口标未知。
- [ ] **Step 4: 按需启动并关停。** 由 `__main__.py` 延迟导入。显式命令才启用隔离的 Lite 0.1.2，可执行文件缺失时报告不可用。只绑定 127.0.0.1，独占临时目录和端口，`DO_NOT_TRACK=1`、`TELEMETRY_ENABLED=false`。不继承密钥或代理，不跟随重定向。每个任务一个根，子节点按阶段顺序记录实测耗时，注明时间位置为回放。向 `/api/public/otel/v1/traces` 发送，限时导出，finally 仅结束自有进程并清理临时库。 HTTP 超时 5 秒，总超时 30 秒。禁止 push，禁止向未能确认归属的端口投递。
- [ ] **Step 5: 核实交付物。** `evaluation_replay.mjs` 用项目 Playwright 在断网上下文点击两份报告的回答节点，核对输入、输出和无外发。JS 通过固定夹具生成样例，Lite 未安装时独立验收明确报告未测。README 记录隔离安装、运行与停用，不加到正常启动或常规测试依赖。
- [ ] **Step 6: 复测。** 运行 `python -m pytest -q tests/evaluation/test_replay_export.py tests/evaluation/test_report.py tests/evaluation/test_transport.py`，预期全部通过。独立临时环境放置 Lite 后运行 `node tests/e2e/evaluation_replay.mjs`，预期两份报告均通过。移除 Lite 后重跑 `make check-evals`。
- [ ] **Step 7: 独立提交。** 检查差异只含本任务内容。

```bash
files=(
  evals/replay.py
  tests/e2e/evaluation_replay.mjs
  evals/__main__.py
  evals/README.md
  tests/evaluation/test_replay_export.py
)
git add -- "${files[@]}"
git diff --cached --check -- "${files[@]}" && git commit --only -m "Export authorized fixed-model observations to a disposable loopback viewer" -- "${files[@]}"
```

## 验收与回退

在无 Lite、无供应商凭据的隔离工作树执行 `make check-evals && make check && make e2e`，全部退出 0，核对四组 Chromium 对照、普通聊天及历史报告。保留脱敏记录和明确未测项。回放可单独撤销 T3。若撤销 T2 或 T1，先归档对应题卡修订与报告，只逆序撤销相关代码提交，不删除用户文件。
