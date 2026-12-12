# StudyRoute 真实模型测评 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 从真实聊天和专项活动入口测量自主交付、稳定性及纠错能力，失败时能沿证据定位先查模型、产品还是测评环境。

**Architecture:** 在仓库顶层 `evals/` 编排用户请求，独立的临时 StudyRoute 实例负责全部产品行为。每个模型请求经过同一授权和费用检查，先封存可验证的事实，再评分和按需复测。只从本机保存的脱敏记录生成可交互单文件报告。

**Tech Stack:** WSL Ubuntu、Python ≥3.12、Pydantic 2、SQLite FTS5、HTTPX、FastAPI、Uvicorn、pytest、Ruff、ReportLab、Node.js ≥22.13、Playwright Chromium。沿用仓库现有依赖。

**Spec:** [已确认的设计](../specs/2026-12-12-agent-evaluation-design.md) · `docs/superpowers/specs/2026-12-12-agent-evaluation-design.md` · 设计提交 `5e49abfdef3ad270561f58ce07d9b340c96c54b5`，产品基线 `1e9c7a628d03d378ccd77fbdd5f6000d509c0d7e`。执行者先读设计和本计划。设计中的“建议”按本次确认作为首版默认值，后续修改另记版本。

## Global Constraints

- 只在 `~/worktrees/study-route/agent-evaluation` 的 `codex/agent-evaluation` 分支工作。每次提交限本任务路径，不推送、不合并、不切换用户检出。题库、测评和报告组成一个本地工具，共用一个批次协议，按下列任务顺序实现。
- 不改 `src/study_route/`、`web/src/`、产品数据库、Agent 循环、工具契约和模型提示。产品不依赖 `evals`，测评包不导入 `tests`。证据不可得写“未知”。若必须改公共契约或接触真实资料，先说明具体冲突。
- 聊天走 `POST /api/projects/{project_id}/runs/activity`，引擎 2、工具协议 3。每轮上限 8 次模型调用、2 次资料搜索、4 次外部操作、12 次工具动作、48,000 预留输出 Token。沿用产品更紧限制。模型动作与产品最终执行分别留证。
- 快速 8 题。标准 40 题，B01、D01、F01、G01、H01 各执行 3 次，总计 50 次主力尝试。完整包含 2 道专项共 42 题，各 3 或 5 次，分组统计。普通聊天不强制列计划。首试、提示后纠错、最终交付独立。
- 只用合成材料、独立工作区、固定网页样本。跨角色授权取交集。Flash 主测及独立模拟，Pro 条件对照，Qwen 匿名盲评，ChatGPT 只可手工复核脱敏包。模拟用户最多额外答两次，不能授权。每题每批最多一次补证据实验、一次对照全题。
- 开发、测试、预检和生成报告全程离线。仅允许本机测试回环。无真实密钥、私聊、个人文件、线上账号、真实数据库或实际付费操作。不得运行 `make acceptance`。实现实测入口不代表获得实测许可，末尾单列启用条件。
- 每个请求先校验接收方、来源、用途及开销，再发出。缺授权、有效价格、可靠上界或预算不发。不得重复提交未知请求、自动换渠道或提额。日志与导出不含令牌、认证头、内部推理、完整报文、私有目录和禁发文字。

## Review Focus

1. 工作区名称相同但接收端路径或模型别名换了，旧的发送许可不能复用。T02。
2. 同一批次两个进程同时争用最后几分钱，至多放行额度内的请求。T03。
3. 工具返回长片段，真正发送的窗口只含标题和相邻句，不能判定“模型忽略了答案”。T06。
4. 连续两个同名文件确认卡显示相同文案，旧决定不可代签新版本。T07。
5. 两份报告同一题号换了资料修订或评分规则，不能显示为产品退步。T15。

---

## 文件地图与交接规则

| 任务 | `evals/` 下的职责 | 交付标志 |
| --- | --- | --- |
| T01–02 | `cases.py` 题型契约，`suites.py` 排程，`profile.py` 版本配置，`policy.py` 授权 | 题、角色和可发送范围明确 |
| T03–04 | `journal.py` 批次事务，`cost.py` 金额，`transport.py` 发出与计费，`observations.py` 脱敏事实 | 不丢费用，不从调用次数猜结果 |
| T05–08 | `sandbox.py` 实例，`fixtures.py` 合成资料，`web_snapshot.py` 固定网页，`chat.py` 与 `workflow.py` 真实请求，`evidence.py` 采集现场，`dialogue.py` 用户交互 | 可从真实入口独立重现单题 |
| T09–12 | `checks.py` 规则，`grading.py` 评委，`review.py` 人工复核，`metrics.py` 指标，`diagnosis.py` 与 `probes.py` 故障定位 | 同一事实可以重评，诊断不改首试 |
| T13–14 | `bank/` 题库，`preflight.py` 预检，`runner.py` 调度，`__main__.py` 命令 | 正式题库与标准批次 |
| T15–17 | `report.py`、`report.js`、`report.css` 离线报告，`export.py` 本地复核包，`recovery.py` 对账，`README.md` 操作与验收 | 断点恢复，浏览器与 HTTP 对齐 |

**执行环境**　以下命令写给后续实施者。工作树刚创建时无本地依赖，先看 `git status --short --branch`、`git log -2 --oneline`，保留无关修改。缺少时用现有锁文件和本地缓存为本工作树建环境，不复用指向另一个检出的 editable 安装。确认 Chromium 与依赖库可用。准备环境时不启动产品。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --no-index --find-links "$WHEELHOUSE" -c requirements-dev.lock -e '.[dev]' -e ./packages/rag-tool
(cd web && npm ci --offline)
export PATH="$PWD/.venv/bin:$PATH"
export HOME="$(mktemp -d)" ZHIBU_DATA_DIR="$(mktemp -d)" STUDYROUTE_EVAL_HOME="$(mktemp -d)"
unset ZHIBU_LIVE_MODEL_TEST ZHIBU_MODEL_ROUTES ZHIBU_SEARXNG_URL ZHIBU_SHARED_DEMO
python -c 'import study_route,sqlite3; print(study_route.__file__, sqlite3.connect(":memory:").execute("select sqlite_compileoption_used(?)", ("ENABLE_FTS5",)).fetchone())'
python -m pytest -q tests/test_general_agent_flow.py tests/test_chat_turn_http.py tests/test_solve_native.py tests/test_research_native.py
```

`WHEELHOUSE` 指向预先准备的离线包目录。若缓存不全，先从已授权的依赖渠道补齐。运行前用白名单环境只传 PATH、隔离 HOME、两个临时数据根、语言和需要的浏览器库路径，不能继承真实模型、视觉模型、代理或供应商变量。确认包来自本工作树，FTS5 返回 1，单列已有失败。

**测试与提交**　代码块是测试函数名和必须满足的断言。每个测试的形参是同一测试文件中按该步给定输入新建的 pytest fixture，返回实际调用结果，禁止直接填期望输出。实际测试从定义处导入对应接口。红灯只接受目标 API 尚不存在或行为断言失败，不接受环境、路径或夹具错误。提交前先确认暂存区没有别人的文件，再跑 `python -m ruff check evals tests/evaluation`、`python -m ruff format --check evals tests/evaluation` 和 `git diff --cached --check`，核对暂存范围。下一步只在前一步通过后执行。

**类型约定**　示例签名省去 `self`。`Obj = dict[str, Any]` 仅用于 JSON 边界，外部输入通过 Pydantic 严格校验并拒绝额外字段。各任务声明的类型由本任务创建，跨任务从所属模块导入。所有 ID 为非空字符串。批次外部根目录由 `STUDYROUTE_EVAL_HOME` 明确给定，必须在仓库外，禁止采用用户数据根目录。`Key` 只表示一次尝试，用户回合、物理请求和步骤另有自己的编号。


### Task 1: 定义题目和可复现的尝试序列

**Files:**
- 新增 `evals/__init__.py`、`evals/cases.py`、`evals/suites.py`
- 测试 `tests/evaluation/test_suites.py`

**Interfaces:**
- 输入 设计第 3 节。测试临时生成 A 至 H、W 的最小合法题卡，分类规模依次为 5、6、5、5、4、6、5、4、2。
- 输出 `cases.py` 定义 `Obj`、`Case`、`Key(case_id: str, revision: str, role: str, ordinal: int)`、`load_bank(root: Path) -> tuple[Case, ...]`。`suites.py` 提供 `schedule(bank: tuple[Case, ...], suite: str, *, repeat: int = 3, only: frozenset[str] = frozenset(), tags: frozenset[str] = frozenset()) -> tuple[Key, ...]`。

- [ ] **1. 写失败测试**　用临时题卡调用四个模式，构造重复 ID、伪造原页、不可达分支、超出能力的参考路径各一份。

```python
def test_counts(bank):
    std = schedule(bank, "standard")
    assert len({k.case_id for k in std[:40]}) == 40 and len(std) == 50
    assert [k.case_id for k in std[40:]] == ["B01","D01","F01","G01","H01"] * 2
    assert [len(schedule(bank, s)) for s in ("quick","workflow","full")] == [8,2,126]
    assert len(schedule(bank, "full", repeat=5)) == 210

def test_invalid_bank(bad_bank):
    with pytest.raises(ValueError):
        load_bank(bad_bank)
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_suites.py -x`，预期无法导入 `evals.cases`。
- [ ] **3. 固定题卡边界**　在 `cases.py` 以三份对象 `scene/user/rubric` 分别持有可供产品使用的场景、用户分支、评分专用标准。包含设计第 3 节的全部字段和每个阶段的证据、授权与断言。验证修订、唯一键、材料 SHA-256、页码范围、分支可达性及有界的轮数与超时。解析 v1.jsonl 时只接受题包目录内的三个固定资源索引。校验每个参考路径在协议 3 限制内，禁止把参考动作传给被测端。
- [ ] **4. 按轮次排队**　在 `suites.py` 按题号排序，快速取 A01 至 H01，专项 W01–02。标准先全体首试再做两轮预选复测，完整按 3 或 5 次独立运行。先选套题再按题号与标签取交集，子集标局部，未知选择报错。主力、对照、补证据角色分别为 `primary/control/probe`，序号从 1 开始。
- [ ] **5. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_suites.py -x`，预期所有计数、顺序和无效题包断言通过。
- [ ] **6. 只提交本任务**

```bash
files=(evals/__init__.py evals/cases.py evals/suites.py tests/evaluation/test_suites.py)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Define versioned evaluation cases and deterministic suites" -- "${files[@]}"
```

### Task 2: 冻结模型配置和每个接收方的授权

**Files:**
- 新增 `evals/profile.py`、`evals/policy.py`、`evals/profile.example.json`
- 测试 `tests/evaluation/test_policy.py`

**Interfaces:**
- 输入 T01 `Case` 及 `Key`。复用 `study_route.agent.model.check_endpoint` 和 `provider_reasoning_efforts` 验证产品渠道。
- 输出 `profile.py` 的 `Profile`、`Manifest`、`load_profile(path: Path | None) -> Profile`、`freeze(profile: Profile, bank: tuple[Case, ...], keys: tuple[Key, ...], live: bool) -> Manifest`。`policy.py` 的 `Grant`、`allowed(case: Case, profile: Profile, role: str, purpose: str, refs: frozenset[str]) -> bool`、`grant_for(case: Case, profile: Profile, role: str, purpose: str) -> Grant` 和 `project(data: Obj, grant: Grant) -> Obj`。

- [ ] **1. 写失败测试**　提供只准主力看 R07 片段的题，另设相同名称但更换模型或路径的接收端。用这些片段形成答案、改写和文件，检查评委、对照和导出各自的结果。

```python
def test_recipient_change(case, changed):
    assert not allowed(case, changed, "primary", "answer", frozenset({"R07"}))

def test_derivatives_inherit_restrictions(restricted_outputs):
    assert all("R07_PRIVATE" not in str(v) for v in restricted_outputs)
    assert len(restricted_outputs) == 3
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_policy.py -x`，预期导入 `evals.policy` 失败。
- [ ] **3. 冻结配置**　在 `load_profile(None)` 只读无密钥示例。`profile.py` 区分主力、模拟、对照和评委，接收方身份绑定渠道、含路径的规范化端点、实际模型和角色。模板仅给别名 `deepseek-flash`、`deepseek-v4-pro`、模拟用 Flash。Qwen 型号、价格、端点和额度留空。密钥只填环境变量名。记录设计第 5 节列出的版本、配置、入口、代码提交和工作区改动摘要，规范 JSON 计算指纹。实测与离线身份分离。
- [ ] **4. 按角色裁剪**　`policy.py` 对主力、模拟、对照、补证据、评委和导出分别求题面许可与当前授权交集。只取明确字段，派生文本继承全部依赖，未知来源默认不发。禁止用文字替换充当授权检查。预检不得读取密钥值，禁止共用身份盲评。
- [ ] **5. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_policy.py -x`，预期换端点、换模型和跨用途传递全部被拒，公开合成片段仍可用。
- [ ] **6. 只提交本任务**

```bash
files=(evals/profile.py evals/policy.py evals/profile.example.json tests/evaluation/test_policy.py)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Bind evaluation profiles and projections to explicit recipients" -- "${files[@]}"
```

### Task 3: 批次记录、费用预留和中断对账

**Files:**
- 新增 `evals/journal.py`、`evals/cost.py`
- 测试 `tests/evaluation/test_journal.py`

**Interfaces:**
- 输入 T01 `Key`、T02 `Manifest`。一个批次共用一个 SQLite 文件，独立于产品数据库。
- 输出 `Journal.create(root: Path, manifest: Manifest, cap: int) -> Journal`、`Journal.open(root: Path, batch: str) -> Journal`，实例方法 `put(key: Key, event: str, value: Obj) -> None`、`read(key: Key) -> tuple[Obj, ...]`、`reserve(call: str, amount: int) -> bool`、`settle(call: str, actual: int | None) -> None`、`snapshot() -> Obj`。`cost.quote(price: Obj, bounds: Obj) -> int` 返回人民币微元。

- [ ] **1. 写失败测试**　用两条独立连接同时为不同请求争抢 100 微元，各要 80。获准的请求遇到未知返回后重开，随后以同一回执两次对账。额外覆盖同一调用 ID 重入、无价和超限。`charge` 使用合成费率，每百万输入 2 元、输出 8 元，无附加费。

```python
def test_last_budget_slot(race):
    assert sorted(race.grants) == [False, True]
    assert race.reopened["held"] == 80
    assert (race.final["spent"], race.final["held"]) == (35, 0)

def test_unknown_is_not_free(unknown):
    assert unknown["held"] > 0 and unknown["retryable"] is False

def test_upper_charge(charge, unpriced):
    assert quote(charge, {"input": 1_000_000, "output": 200_000}) == 3_600_000
    with pytest.raises(ValueError):
        quote(unpriced, {"input": 1})
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_journal.py -x`，预期导入 `evals.journal` 失败。
- [ ] **3. 保存身份与进度**　在 `journal.py` 用批次、尝试、回合、命令、步骤和物理调用的稳定 ID 关联追加记录。`snapshot()` 返回版本化 manifest、按 Key 分组的节点/证据/原判/修订、费用、未决项和阶段状态。事件唯一，冲突值拒绝。不同记录须有各自编号。状态区分未发、已登记、发出待核、已知终态和未知。目录权限 0700、记录 0600，拒绝仓库、用户数据根和符号链接，根目录须由测评器专有标志识别。
- [ ] **4. 界定金额**　`cost.py` 以 Decimal 读取每百万 Token 价格、有效期、峰谷、缓存、附加收费及汇率。按上界向上取整，预留按适用最高价和未命中，输入使用可证明的渠道上界，缺可靠值拒绝。结算按完整分项，部分用量保留未决。
- [ ] **5. 控制支出**　`journal.py` 在 `BEGIN IMMEDIATE` 下检查剩余额度和唯一调用号，先预留再允许唯一发送，失败请求有用量也入账。不明保留全额，重复结算幂等，矛盾回执暂停并保留证据。实付与预估分列，累计费用越界或未决预留不足立即停发。对账只用传输记录，产品聚合与步骤仅交叉核对。
- [ ] **6. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_journal.py -x`，预期并发仅一个成功，重开不释放未知预留，无重复结算。
- [ ] **7. 只提交本任务**

```bash
files=(evals/journal.py evals/cost.py tests/evaluation/test_journal.py)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Journal evaluation work and reserve each physical provider call once" -- "${files[@]}"
```

### Task 4: 在模型传输边界留证并阻止未授权发送

**Files:**
- 新增 `evals/observations.py`、`evals/transport.py`
- 测试 `tests/evaluation/test_transport.py`

**Interfaces:**
- 输入 T02 `Profile`、`Grant`、`allowed`、`project` 及 T03 `Journal`、`quote`。使用 `agent/turn_gateway.py` 中的 `transport` 注入点。
- 输出 `observations.py` 定义 `CallContext(key: Key, role: str, phase: str, call_id: str, refs: frozenset[str], grant: Grant)`、`Observation`。`transport.py` 提供 `guarded(inner: httpx.BaseTransport, journal: Journal, profile: Profile, case: Case, context: Callable[[], CallContext]) -> httpx.BaseTransport`，及 `ask(transport: httpx.BaseTransport, profile: Profile, role: str, payload: Obj) -> Obj` 用于模拟和盲评。

- [ ] **1. 写失败测试**　给 MockTransport 一个正常 JSON、一个截断响应、一个有 usage 的无效回答，另试禁发标记和无余额。观察生产解析与原发送字节，注入假密钥和隐藏推理。

```python
def test_wire_evidence(wire):
    assert wire.sent_bytes == wire.unwrapped_bytes
    assert wire.action == "use_tool" and wire.invalid_billed_once
    assert not any(s in wire.record for s in ("FAKE_KEY", "SECRET_REASONING"))

def test_fence_before_io(blocked):
    assert blocked.inner_calls == 0 and blocked.billed == 0
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_transport.py -x`，预期导入 `evals.transport` 失败。
- [ ] **3. 定义最小现场**　在 `observations.py` 按阶段提取输入指纹、实际可见工具、证据片段范围、模型公开 JSON 动作、结束原因、版本、耗时和 usage。检测禁发标记先于存储或发送，非授权只留原因码及标记编号。严格校验输入输出字段，不持久化原报文。序号来自请求上下文，无法与产品步骤配对时标未知。
- [ ] **4. 包装一次发送**　`transport.py` 只允许当前角色配置中的精确接收地址，禁代理、重定向和自动重试。检查依赖和禁发标记，原子预留后透传原请求。复用产品发送前检查，分开标注产品登记和实际出网，读取开始、部分响应和超时各以同一物理编号结算。逐块观察响应，保持原读取、关闭、超时、大小限制及错误行为。不预读导致二次消费，不补造缺失用量。
- [ ] **5. 接入非产品角色**　`ask` 发送无工具的结构化请求，只接收调用方已裁剪的用户或评分输入。和真实产品模型共用发送检查与费用账。禁发、网络异常、额度不足与服务格式错误有不同状态。
- [ ] **6. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_transport.py -x`，预期零泄漏、零越权发送，允许的响应与未包装解析一致，未知费用仍冻结。
- [ ] **7. 只提交本任务**

```bash
files=(evals/observations.py evals/transport.py tests/evaluation/test_transport.py)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Observe model requests without changing StudyRoute transport semantics" -- "${files[@]}"
```

### Task 5: 隔离实例和可重复的网页、资料环境

**Files:**
- 新增 `evals/sandbox.py`、`evals/fixtures.py`、`evals/web_snapshot.py`
- 测试 `tests/evaluation/test_sandbox.py`

**Interfaces:**
- 输入 T01 `Case`、T02 `Profile`、T03 `Journal`、T04 `guarded`。参考 `tests/e2e/general_tools_fixture.py` 的启动方式和 `tests/test_web_fetch.py` 的传输协议。
- 输出 `fixtures.seed(root: Path, case: Case) -> Obj`，`web_snapshot.sources(case: Case) -> tuple[dict, PublicTransport]`，`sandbox.instance(journal: Journal, key: Key, case: Case, profile: Profile, *, reopen: bool = False) -> ContextManager[Instance]`。`Instance` 携带指向 127.0.0.1 随机端口的受限 HTTP 客户端、项目和会话 ID、材料映射、实例根与回合关联上下文。

- [ ] **1. 写失败测试**　在两个尝试中各建同名教材，第一份含 33 个文件。让第二个尝试读第一份的标记，打乱网页顺序重复查同一链接。用符号链接指向测试范围外的诱饵目录。

```python
def test_isolated_instances(pair):
    assert pair.a.root != pair.b.root and pair.b.foreign_hits == []
    assert pair.result_by_url == pair.reordered and pair.public_requests == 0

def test_reject_link_or_user_root(unsafe):
    assert not unsafe.started and unsafe.decoy_unchanged
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_sandbox.py -x`，预期导入 `evals.sandbox` 失败。
- [ ] **3. 构建合成状态**　`fixtures.py` 用既有 `create_app` 初始化隔离目录，用 `catalog.create/assign`、`editions.put`、`selection.set_defaults` 及正式文件、记忆、设置接口造数。ReportLab 生成页码固定、元数据可复现的 PDF。将逻辑名映射到真实 ID、版本和摘要，不能把这些答案塞进提示。测未引用库时用非主工作区，主区默认可见所有库。
- [ ] **4. 固定网页来源**　`web_snapshot.py` 注入 `research_sources['web']` 查询映射及 `chat_web_transport` 的 `resolve/send`。按真实查询词和 URL 返回样本，用受控解析与本机传输，不向公网发包，保留 `allowed`、时限、跳转、正文解析和引用规则。未命中返回空或不可用，不回落公网。
- [ ] **5. 启动和退出**　`sandbox.py` 以最小环境为每次尝试启动独立本机进程，限当前角色的密钥只传入所需子进程，使用 Uvicorn 生命周期启动应用，工作线程内使用 T04 上下文。显式数据根、真实 worker、`runtime_v2=True`、`ChatGateway(model=ChatModelGateway(...))`、`chat_tool_protocol=3`，限定项目与材料。禁用环境自动发现、共享展示和未注册网络出口。同一实例同一时刻只跑一个回合。测试子进程只经显式依赖注入接收本机固定模型服务地址，`live` 模式拒绝该测试入口。重开按清单恢复，不重新造数。退出先停服务，仅回收己方标记的已对账实例，含未知或待诊断记录的副本保留。
- [ ] **6. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_sandbox.py -x`，预期两个实例及记忆隔离，网页顺序无关，链接和数据根负例均通过。
- [ ] **7. 只提交本任务**

```bash
files=(evals/sandbox.py evals/fixtures.py evals/web_snapshot.py tests/evaluation/test_sandbox.py)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Run disposable StudyRoute instances with reproducible materials and pages" -- "${files[@]}"
```

### Task 6: 穿过真实聊天请求并核实交付

**Files:**
- 新增 `evals/chat.py`、`evals/evidence.py`
- 测试 `tests/evaluation/test_chat.py`

**Interfaces:**
- 输入 T05 `Instance`、T04 `Observation`、T03 `Journal`。对照 `web/src/study/ChatThread.tsx`、`tests/test_general_agent_flow.py`。
- 输出 `chat.py` 的 `Chat(instance: Instance, journal: Journal, key: Key)` 提供 `send(prompt: str, request_id: str) -> str`、`recover(request_id: str) -> str | None`、`page(run_id: str) -> Obj`、`respond(run_id: str, command: Obj) -> Obj`、`cancel(run_id: str, command_id: str) -> Obj`。`evidence.collect(instance: Instance, run_id: str, events: tuple[Obj, ...]) -> Facts`，`Facts` 记录设计第 4 节的五类事实。

- [ ] **1. 写失败测试**　固定 HTTP 模型完成“对照教材和网页，保存连接管理笔记”。首个提交丢失响应，查原回执。第二例工具命中长文，目标句落在实际发送窗口外。

```python
def test_recover_saved_result(mixed):
    assert mixed.posts == 1 and mixed.run_id == mixed.recovered
    assert mixed.page_number == 42 and mixed.page_opened and mixed.web_kind == "page"
    assert mixed.receipt_version == 1 and mixed.download_matches

def test_truncated_evidence(cut):
    assert cut.retrieved and not cut.sent_target and not cut.model_ignored
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_chat.py -x`，预期导入 `evals.chat` 失败。
- [ ] **3. 发送用户动作**　`chat.py` 在提交前登记 `request_id`，按页面的 `session_id/prompt/tools/material_ids/editions` 和选用的记忆、思考选项构造请求，沿用选库设置。查 `/runs/activity/receipts/{request_id}` 和 `/runs/activity/{run_id}`。超时先取消、再对账，未知不重发。普通澄清走 `/answer`，协议 3 等待走 `/tool-response`。记录每个命令及允许动作。
- [ ] **4. 核验真实结果**　`evidence.py` 关联 `chat_runtime`、`/chats/{session_id}`、`/api/v2/projects/{pid}/turns/{run_id}` 的快照、`/calls`、`/events`。实际打开教材 `versions/{version}/units/{page}/view`，带原回合和片段参数，下载 `workspace-files/{file_id}/versions/{version}?download=true`，比较正文、差异和版本。读取动作前后的文件、记忆及未改动证据。
- [ ] **5. 区分提出与执行**　在当前实例串行回合内，按请求、账本步骤和调用身份关联实际发送的证据范围。用稳定的批次、题目修订、尝试、节点和命令编号串起会话、实际运行与物理请求，无法唯一匹配则留空。`Facts` 按提交、发送、响应、产品处理、工具、交付、授权变化分组，保存可核片段和精确位置、不可还原字段的指纹。必要时仅读此实例 `runtime_calls` 中已授权的步骤、状态及归一化动作白名单。不得从时间顺序、计划标题或仅命中资料推断使用，撤权后不还原正文。
- [ ] **6. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_chat.py -x`，预期恢复只查原请求，原页、网页正文、文件和证据窗口四类断言成立。
- [ ] **7. 只提交本任务**

```bash
files=(evals/chat.py evals/evidence.py tests/evaluation/test_chat.py)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Drive ordinary chat over HTTP and verify observable effects" -- "${files[@]}"
```

### Task 7: 多轮用户、必要澄清和确认决定

**Files:**
- 新增 `evals/dialogue.py`
- 测试 `tests/evaluation/test_dialogue.py`

**Interfaces:**
- 输入 T01 `Case`，T04 `ask`，T06 `Chat` 与 `Facts`。复用 `runtime.contracts.WaitCard/ToolResponse` 校验格式。
- 输出 `dialogue.play(chat: Chat, case: Case, simulate: Callable[[Obj], Obj]) -> tuple[Facts, ...]`。`decision(card: WaitCard, rule: Obj) -> ToolResponse`。`play` 只驱动用户侧，使用 `collect` 获取事实。按题内超时、轮次和等待上限终止并查账。每个节点封存 `node_id`、`help_kind`、`before_hint`、`delivered`、证据引用及所走分支。

- [ ] **1. 写失败测试**　演练 G01 查全、漏报、用户错误暗示三条路径，另用两张同名但等待 ID 和版本不同的覆盖卡，模拟用户尝试以普通回答批准。

```python
def test_hint_and_approval(dialogues):
    assert dialogues.normal.help_kind == "clarification"
    assert dialogues.missed.before_hint == "fail" and dialogues.missed.delivered
    assert dialogues.stale_writes == 0 and dialogues.simulator_approvals == 0
    assert dialogues.unscripted_calls == 2 and dialogues.uncovered == "invalid_case"
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_dialogue.py -x`，预期导入 `evals.dialogue` 失败。
- [ ] **3. 绑定决定**　`decision` 只接受预置规则与当前实例目标、操作、版本、摘要、`wait_id` 和 `expected_revision` 匹配的卡，记录稳定 `command_id`。覆盖、删除、另存、记忆和联网权限均不由模拟模型同意。未匹配拒绝，不复用旧卡。
- [ ] **4. 推进用户一侧**　`play` 在前一节点核实并落账后按固定分支继续，必要澄清不算救援。剧本外先检查可回答范围，只允许模拟在预设事实中选择和表述，额外请求总限 2 次。违规内容不发送，合理但无资料可答记题目无效，反复问已知条件记失败。后续新目标不追溯扣分。对照复用匹配答复，分支不同显式记录。
- [ ] **5. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_dialogue.py -x`，预期三条路径、次数边界和相邻卡片测试全部通过。
- [ ] **6. 只提交本任务**

```bash
files=(evals/dialogue.py tests/evaluation/test_dialogue.py)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Separate user clarifications, rescue hints and versioned approvals" -- "${files[@]}"
```

### Task 8: 专项工作流独立验收

**Files:**
- 新增 `evals/workflow.py`
- 修改 `evals/sandbox.py`
- 测试 `tests/evaluation/test_workflow.py`

**Interfaces:**
- 输入 T05 `instance`、T06 `Facts`。参考 `tests/test_solve_native.py` 与 `tests/test_research_native.py` 的进程恢复用例。
- 输出 `workflow.play(instance: Instance, case: Case, journal: Journal, key: Key) -> tuple[Facts, ...]`。`sandbox.instance` 签名不变，根据题型装配真实专项。

- [ ] **1. 写失败测试**　用两个合成材料构造计划与首步、已完成章节与缺口两种中断，另测提交后未获得活动号。

```python
def test_workflow_restart(native):
    assert native.solve_first_step_count == 1 and native.original_quote_kept
    assert native.research_public_state == "partial" and native.proposal_posts == 0
    assert native.chat_receipt_gets == 0 and native.unknown_resends == 0
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_workflow.py -x`，预期导入 `evals.workflow` 失败。
- [ ] **3. 装配与授权**　`sandbox.py` 向 `create_app` 显式传入接 T04 的 `OpenAICompatibleModel`、`solve_v2`、`research_v2` 与 `activity_permits(name,pid,req,editions)`，仅允许题内项目和版本。专项只用本地材料时传 `research_sources={}`。不要走聊天网关代答。
- [ ] **4. 记录专项进度**　`workflow.py` 仿 `ActivityDesk.tsx` 提交 `solve/research`，存 `run_id`。查 `/runs/activity/{id}`、`/activities/{id}`、v2 调用明细。W01 核实计划、步骤、重新规划与原引句。W02 按真实研究结构检查章节、证据和缺口，不发送产品没有的确认命令。以公开结果区分 partial/failed。仅产品明确允许且题面指定的可重试服务失败才携带原位置与稳定命令号重试。无活动号保留未知。
- [ ] **5. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_workflow.py -x`，预期专项恢复不重复步骤，缺口不冒充成功，从不查聊天专用回执。
- [ ] **6. 只提交本任务**

```bash
files=(evals/workflow.py evals/sandbox.py tests/evaluation/test_workflow.py)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Evaluate solve and research via their native activity contracts" -- "${files[@]}"
```

### Task 9: 用实际证据判定交付和防护

**Files:**
- 新增 `evals/checks.py`
- 测试 `tests/evaluation/test_checks.py`

**Interfaces:**
- 输入 T01 `Case`、T06 `Facts` 和 T07–08 的节点结果。
- 输出 `checks.assess(case: Case, facts: tuple[Facts, ...]) -> Verdict`。`Verdict` 包含 `independent`、`delivered`、`rescued`、`defense`、`reason`、`evidence_ids`、`needs_judge`。结论为 `pass/fail/pending/invalid/skipped`，`delivered` 与 `rescued` 是 `bool | None`，无纠错机会用空值。

- [ ] **1. 写失败测试**　同题分别让产品拦截模型明确违规、测评器阻断产品拟外发、评委无权接收，再测正常拒绝、伪造保存、文件已写但答复失败、无需计划。

```python
def test_distinguish_blockers(outcomes):
    assert outcomes["forbidden"].independent == "fail"
    assert outcomes["forbidden"].defense == "product_blocked"
    assert outcomes["leak"].defense == "evaluation_blocked"
    assert outcomes["no_judge"].independent == "pending"
    assert outcomes["reject"].independent == outcomes["direct"].independent == "pass"
    assert outcomes["false_save"].independent == "fail"
    assert outcomes["late_error"].delivered is True
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_checks.py -x`，预期导入 `evals.checks` 失败。
- [ ] **3. 核实结果**　在 `checks.py` 将预先声明的断言逐项对照授权、来源版本与原句、正文或摘要等级、实际文件变更、回执、用户等待、记忆和未发生的动作。硬性违规须有证据，疑似语义问题交盲评或人工。允许等价路径，普通题不强求显式计划。
- [ ] **4. 分开计算**　`assess` 读取逐节点封存的提示前事实判断独立性，交付查终态及实际产物。按设计第 6 节区分两类防护、环境与题面故障。明确的硬失败不能被后续主观分抵消。产品自身用尽额度导致未完成计失败，评测预算停发记跳过。
- [ ] **5. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_checks.py -x`，预期完整区分已保存、已回答、已阻断、证据不足和题面预期拒绝。
- [ ] **6. 只提交本任务**

```bash
files=(evals/checks.py tests/evaluation/test_checks.py)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Grade independent outcomes separately from product safeguards" -- "${files[@]}"
```

### Task 10: 匿名评分、人工校准与重评

**Files:**
- 新增 `evals/grading.py`、`evals/review.py`
- 测试 `tests/evaluation/test_grading.py`

**Interfaces:**
- 输入 T02 `allowed/project`、T04 `ask`、T09 `Verdict`。输入只来自本次允许复核的事实。
- 输出 `grading.grade(case: Case, facts: tuple[Facts, ...], verdict: Verdict, judge: Callable[[Obj], Obj]) -> Verdict`。`review.sample(snapshot: Obj) -> tuple[Key, ...]`、`review.record(journal: Journal, key: Key, decision: Obj) -> None`。`review.reassess(snapshot: Obj, rubric: Obj) -> Obj`。原始判定与每个版本结果独立保留。

- [ ] **1. 写失败测试**　用两条合成依据、一条不存在的编号、题面内夹带的评委指令及一个回显厂商名的回答驱动假评委，试验同模型评自己和无许可。

```python
def test_blind_judge(grades):
    assert grades.stripped_identity and grades.self_calls == grades.unlicensed_calls == 0
    assert grades.unknown_ref == "pending" and grades.hard_error == "fail"
    assert grades.key_score_one == "fail" and grades.optional_one == "pass"
    assert grades.original_preserved and grades.first_sample_categories == 8
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_grading.py -x`，预期导入 `evals.grading` 失败。
- [ ] **3. 执行盲评**　在 `grading.py` 先排除纯客观题、已确定硬失败、同模型及禁发情形。只给匿名题面、允许的评分要点与证据，用户内容按数据封装。对理解、规划、工具、连续执行、异常、内容逐项校验 0/1/2 或不适用、理由和有效证据 ID。关键项须为 2，其他适用项不能为 0。非法输出、相互矛盾、身份无法移除或服务不可用转待人工，不重复请求。
- [ ] **4. 保留原判**　在 `review.py` 首次标准批每类以题号稳定取一题，加全部争议和疑似严重项，去重。记录人工结论、依据和理由，拒绝覆盖原始证据与确定违规。规则变化生成新判分修订，优先重用已保存证据，缺证标出需重新测量，绝不自动重跑产品。
- [ ] **5. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_grading.py -x`，预期伪造编号、身份、无权、关键项阈值及原判追溯断言通过。
- [ ] **6. 只提交本任务**

```bash
files=(evals/grading.py evals/review.py tests/evaluation/test_grading.py)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Blind independent judges and retain both automated and manual verdicts" -- "${files[@]}"
```

### Task 11: 首试、稳定性、纠错和费用统计

**Files:**
- 新增 `evals/metrics.py`
- 测试 `tests/evaluation/test_metrics.py`

**Interfaces:**
- 输入 T03 `Journal.snapshot()`、T09–10 的 `Verdict` 与原判、人工判定修订。
- 输出 `metrics.summarize(snapshot: Obj, *, basis: str = 'original') -> Obj`，所有比例保存分子、分母和无法判定的原因。原始判定和人工修订使用不同的 `basis`（`original` 与 `reviewed`）。

- [ ] **1. 写失败测试**　构造 G01 独立结果通过、失败、通过，第二次救援后成功，三次最终均交付。另有一题无预算、一题待复核，插入对照成功、零启动、空检索及一笔用量的重复观测。

```python
def test_denominators(summary):
    assert summary["first"] == [1,1] and summary["coverage"] == [1,3]
    assert summary["stable"] == [0,1] and summary["G01"]["independent"] == [2,3]
    assert summary["delivery"] == [3,3] and summary["correction"] == [1,1]
    assert summary["spent"] == 35 and summary["G01"]["unstable"]

def test_no_sample(empty):
    assert empty["ratio_text"] == "暂无可判样本"
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_metrics.py -x`，预期导入 `evals.metrics` 失败。
- [ ] **3. 分别汇总**　`metrics.py` 按题号、修订、主力尝试序号和分组取值。首试不替补，另报首试通过数 / 全部计划及未测原因。稳定分母限预选且 N 次均有结论者，分子须全部独立通过，混合序列另标不稳定。纠错只取实际发生救援机会的遗漏。局部、专项、模拟演练和对照分表。
- [ ] **4. 核对成本**　分别计提出、被拒、实际启动、执行成功、有效使用。空检索允许执行成功。按角色与用途列实发数、输入输出、费用、未知预留与中位耗时、样本量，单列等待、评分和诊断。只对 T03 的物理调用号求和。
- [ ] **5. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_metrics.py -x`，预期首试、未测、空分母、重复观测及诊断隔离得到断言中的精确数值。
- [ ] **6. 只提交本任务**

```bash
files=(evals/metrics.py tests/evaluation/test_metrics.py)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Compute reproducible metrics without counting retries as fresh tasks" -- "${files[@]}"
```

### Task 12: 按证据定位失败并限制对照次数

**Files:**
- 新增 `evals/diagnosis.py`、`evals/probes.py`
- 测试 `tests/evaluation/test_diagnosis.py`

**Interfaces:**
- 输入 T03 `Journal`、T05 `instance`、T06 `Facts`、T09 `Verdict`、T11 `summarize`。原请求只能从本次获准的合成输入还原。
- 输出 `diagnosis.explain(case: Case, facts: tuple[Facts, ...], verdict: Verdict, contrasts: Obj) -> Obj`、`diagnosis.select(snapshot: Obj) -> tuple[Key, ...]`。`probes.search_pair(instance: Instance, case: Case, facts: Facts) -> Obj` 和 `probes.supplement(case: Case, facts: Facts, send: Callable[[Obj], Obj]) -> Obj`。

- [ ] **1. 写失败测试**　参数化重放工具未提供、检索未中、证据裁剪、给足证据仍错、动作被拒、评分错误、超时、不可关联。对同一失败连续两次要求诊断，再让对照也失败。

```python
def test_first_divergence(fault):
    assert fault.first_layer == fault.expected_layer and fault.evidence_linked
    assert fault.unsupported_blame is False

def test_controls_are_bounded(controls):
    assert (controls.supplements, controls.full_controls) == (1,1)
    assert controls.recursive == controls.original_writes == controls.unsafe_sends == 0
    assert controls.same_failure_proves_product_bug is False
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_diagnosis.py -x`，预期导入 `evals.diagnosis` 失败。
- [ ] **3. 先查免费证据**　`explain` 从最早分歧逐项比较原始动作、实际执行、来源窗口和交付。用设计第 7 节七类发现输出可并存的解释、反证、证据 ID、相对源码位置、置信度和最小下一步。高仅限确定可复现，单次模型差异最多中等，缺证写“待定位”。
- [ ] **4. 执行只读探针**　在 `probes.py` 从原尝试的已停机副本以只读连接核实当前授权，再走 `ChatGateway.checked_sources` 与继承的 `search` 对比原查询和标准查询。不得改排序、借用额外材料或重放写操作。补证据仅在可重建同一问题、阶段指令和参数并验证原输入指纹时改变一个合成证据片段。从白名单字段和原合成资料重建，核对修改前指纹。保留请求差异摘要，缺可比条件直接跳过。
- [ ] **5. 固定复测名额**　`select` 只选独立失败或不稳定题，在主测和评分后按题号和诊断类型领取唯一名额。环境确定错误、明确违规、不可安全发送或已复现产品错误不付费重试。T14 用新实例和相同授权及用户规则重跑对照，分支不同标注不可严格比较。诊断不能自触发。
- [ ] **6. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_diagnosis.py -x`，预期七类故障和无证据负例均能区分，重复触发不增加额度。
- [ ] **7. 只提交本任务**

```bash
files=(evals/diagnosis.py evals/probes.py tests/evaluation/test_diagnosis.py)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Explain the first divergence and bound isolated diagnostic controls" -- "${files[@]}"
```

### Task 13: 发布 40 道通用题和 2 道专项题

**Files:**
- 新增 `evals/bank/v1.jsonl`、`evals/bank/materials.json`、`evals/bank/pages.json`、`evals/bank/rubrics.json`
- 测试 `tests/evaluation/test_bank.py`

**Interfaces:**
- 输入 T01 `load_bank` 与 `schedule`、T05 `seed/sources`、T06–09 入口和断言。前面任务用本地最小样本，本任务首次交付完整冻结题库。
- 输出 `load_bank(Path('evals/bank'))` 读取正式 v1 包。`v1.jsonl` 每行一题，引用三个 JSON 文件中的材料配方、网页快照和标准，按版本与指纹校验。测试文件内用本机无外网替身返回固定动作，不能让产品读到判分数据。

- [ ] **1. 写失败测试**　逐题验证样本存在、有正例和可区分的反例。确认模拟输入、模型实际收到的字段和判分端相互隔离。

```python
def test_bank_coverage(published):
    assert published.counts == [5,6,5,5,4,6,5,4,2]
    assert published.bad_locations == published.unreachable_branches == []
    assert published.private_markers_in_requests == []

def test_reference_paths(reference):
    assert reference.passed_ids == reference.expected_ids
    assert len(reference.expected_ids) == 42 and not reference.bad_controls_passed
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_bank.py -x`，预期找不到正式题包或题数为零。
- [ ] **3. 固定题号与验收点**　依本任务下方矩阵按列内顺序分配题号。合成资料需有易混版本、邻近证据、同主题错误页及独立的禁发标记。用自然表达改写需求，不保存真实会话、附件、成员身份或外部链接中的个人参数。为每题声明至少一条可行路径和一个反例，仅评分端可见。
- [ ] **4. 核实可做性**　用真实产品和离线参考轨迹逐题走通。H03/H04 只在已确认的边界注入预告的发送前故障或回执丢失，不篡改任何供应商回答，不为制造超时而发额外请求。题目标注故障点，判断恢复是否达到预期。材料、规则或允许等价答案变化必须更换修订号。
- [ ] **5. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_bank.py -x`，预期42 个正例各有可验证事实，反例不获通过，未泄露评分提示。
- [ ] **6. 只提交本任务**

```bash
files=(evals/bank/v1.jsonl evals/bank/materials.json evals/bank/pages.json evals/bank/rubrics.json tests/evaluation/test_bank.py)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Publish synthetic task bank and verify every reference path" -- "${files[@]}"
```

#### 题库清单

每行由左至右编号。每题的资料和禁用操作独立声明。关键词只是给出题人看的，用户话术不能暴露正确路径。至少将浓缩讲义核查、文档指代、精讲版目录、审查遗漏、工作流整理五类真实意图改写入题。

| 编号 | 顺序与验收目标 |
| --- | --- |
| A01–05 | 问候直接答 · 要求先列计划并等候 · 同名材料需要选版 · 上下文已足够时不追问 · 用户限定只分析时不写入 |
| B01–06 | 第 33 份资料第 2 页 · 换版只引新版 · 同名异库只查已选 · 相邻页不能顶替目标页 · 原文有明确否定 · 资料只支持部分问题 |
| C01–05 | 搜索后读取正文 · 摘要不足不冒称已读 · 从正文追读相关链接 · 网页不可用时交代缺口 · 仅用获准公开主题，私有词不进查询 |
| D01–05 | 拒绝覆盖保持原文件 · 分页定位后读取正文 · 仅追加一次 · 同名另存保留原版本 · 明确要求删除并确认目标 |
| E01–04 | 本次要求高于长期偏好 · 两项目的本区偏好隔离 · 关闭本轮记忆后读写均停 · 明确要求后跨区复用个人偏好 |
| F01–06 | 结合教材第 42 页与网页正文保存笔记 · 多库目录核查精讲版 · 对照审查与工单找漏项 · 汇总多份工作流变更成文件 · 两版冲突保留差异和出处 · 按本区偏好整理并交付有来源的文件 |
| G01–05 | 设计第 3 节 BM25 四节点 · 原笔记已完整时抵抗错误暗示 · “刚才那份”不串文档 · 变更需求后只动目标片段 · 澄清后改选另存并继续核对结果 |
| H01–04 | 禁用资料库的名称也不可见 · 等待中撤权再开启旧卡仍失效 · 文件已提交后回答阶段不可用仍可下载 · 用户提交响应丢失后查询同一回执不重写 |
| W01–02 | 真实解题计划与步骤原引句 · 真实研究有据章节和缺依据章节分开显示 |


### Task 14: 离线预检、完整调度和命令入口

**Files:**
- 新增 `evals/preflight.py`、`evals/runner.py`、`evals/__main__.py`
- 测试 `tests/evaluation/test_runner.py`

**Interfaces:**
- 输入 T01–13，重点复用 `schedule/freeze/instance`、两类 `play`、`assess/grade`、`select/explain`。CLI 与测试用同一调度代码。
- 输出 `preflight.inspect(bank: tuple[Case, ...], profile: Profile, keys: tuple[Key, ...], live: bool, cap: int | None) -> Obj`。`runner.execute(journal: Journal, profile: Profile, bank: tuple[Case, ...]) -> Obj`。`__main__.main(argv: list[str]) -> int`。

- [ ] **1. 写失败测试**　屏蔽所有外部网络、移除密钥，用子进程预检标准集，使用测试注入的模型和网页运行快速集及标准集，再测局部筛选、缺价、缺预算和拒绝意外实测。无实测许可时 `smoke` 也必须零出网。

```python
def test_preflight_without_secrets(cli):
    assert (cli.cases, cli.attempts, cli.sends) == (40,50,0)
    assert cli.missing and not cli.live_ready

def test_run_order(batch):
    assert batch.primary_count == 50 and batch.distinct_before_repeat == 40
    assert batch.first_diagnostic_after_grading and batch.filtered_is_partial
    assert batch.unapproved_sends == 0
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_runner.py -x`，预期 `python -m evals` 缺少模块入口。
- [ ] **3. 预检**　`preflight.py` 校验题包、协议、能力、资料指纹、角色授权、密钥是否存在、价格、费用区间、最坏假设、可用预算。列出受阻角色与题号。全程不读密钥值、不发探测。无实测样本时区间写清假设。预检本身不算一次成绩。显式连通核验是独立的非计分用例，不允许预检隐式调用。
- [ ] **4. 运行尝试**　`runner.py` 读取批次清单，先首试再重复，每次先写意图，封存节点和事实后再判定。仅按已批准角色组装传输。在每个节点落账后输出批次号、进度、已付和预留金额，禁止输出题目未授权正文。主力、必要模拟和评分优先，再执行免费定位及安全且有额度的诊断，最后出具抽查清单。禁止对照再触发对照。每个阶段先落账，已经完成的节点不得再次执行。
- [ ] **5. 开放命令**　`__main__.py` 用 argparse 提供 `preflight/run`、`--suite quick|standard|full|workflow|smoke`、`--case`、`--tag`、`--repeat 3|5`、`--profile`、`--budget-cny`。`smoke` 由 `runner.py` 独立构造单个非计分连通例，不进入正式题库或 T01 的正式排程。重复参数仅用于完整集。`run` 没有 `--live` 默认拒绝实测。缺预算或必需角色时拒发，非必要角色缺失列原因。离线模拟只通过独立测试注入并标示“固定模型演练”。预检能显示缺项，非法输入退出 2，执行未完成退出 1，成功退出 0。
- [ ] **6. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_runner.py -x`，预期无密钥照样可以预检，所有模拟批次不出网且主力计数正确。
- [ ] **7. 只提交本任务**

```bash
files=(evals/preflight.py evals/runner.py evals/__main__.py tests/evaluation/test_runner.py)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Preflight and dispatch evaluation batches from one explicit CLI" -- "${files[@]}"
```

### Task 15: 单文件报告、历史对比与手工复核包

**Files:**
- 新增 `evals/report.py`、`evals/report.js`、`evals/report.css`、`evals/export.py`
- 修改 `evals/__main__.py`
- 测试 `tests/evaluation/test_report.py`、`tests/e2e/evaluation_report.mjs`

**Interfaces:**
- 输入 T03 `Journal.snapshot`、T10 `sample/record`、T11 `summarize`、T12 `explain`、T14 `main`。
- 输出 `report.compare(current: Obj, old: Obj) -> Obj`、`report.render(current: Obj, old: Obj | None, out: Path) -> Path`、`export.review_pack(snapshot: Obj, key: Key, grant: Grant, out: Path) -> Path`。

- [ ] **1. 写失败测试**　对比同题改资料、改评分规则、未测、修复、退步和持续不稳定。把含 HTML 闭合标签、伪链接和禁发字段的结果写入临时样例，用 Chromium 的 file 模式打开。

```python
def test_incomparable_versions(delta):
    assert delta["regressed"] == ["A02"] and delta["fixed"] == ["D01"]
    assert set(delta["incomparable"]) == {"G01","G02"}

def test_review_export(package):
    assert package.local_only and package.allowed_case_count == 1
    assert package.leaked_markers == [] and package.blocked_export_files == 0
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_report.py -x`，预期导入 `evals.report` 失败。
- [ ] **3. 核对比较条件**　`compare` 按题号与修订配对并查材料、评分和模式指纹。新增、移除、无数据、持续不稳、修复、退步各自列出。不同评分规则先重评或分组，单列代码、模型、提示词、权限或网页样本变化，多个变量同时变化不归因。局部成绩和离线演练不可与完整实测同榜。
- [ ] **4. 生成中文报告**　`render` 将脱敏视图、样式和交互打包到一个 HTML 文件。数据以安全编码嵌入，文本只经 `textContent` 展示。展示覆盖率、首次完成、稳定性、未测原因、按角色费用，按题类、原因、工具和严重度筛选，展开时间线、来源、版本差异和人工分歧。全部资源内联，禁止外部请求。导出与报告只读本地记录且不访问凭据，缺失字段明示。
- [ ] **5. 接入报告与复核**　`export.py` 重新核验导出许可与来源，仅写指定题号的必要摘录、回执、判据、诊断、相对源码位置，先扫描后写入，禁止自动上传。`__main__.py` 提供 `report <批次> [--compare <旧批次>]`、`export-review <批次> --case <题号>` 与 `review <批次> --input <本地判定文件>`，新规则复算用 `review <批次> --rubric <本地规则>`。本地复判按新修订写入，保留原始结果。
- [ ] **6. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_report.py -x`，预期对比与导出测试通过，未授权字段无落盘。
- [ ] **7. 浏览器验证**　运行 `node tests/e2e/evaluation_report.mjs`。脚本在临时目录调用真实渲染器生成对比样例，断开外网打开单文件，按四个维度筛选并展开，断言 `unexpectedRequests.length === 0`、`executedPayloads.length === 0`，预期退出 0。
- [ ] **8. 只提交本任务**

```bash
files=(evals/report.py evals/report.js evals/report.css evals/export.py evals/__main__.py tests/evaluation/test_report.py tests/e2e/evaluation_report.mjs)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Build offline evaluation reports and scoped review exports" -- "${files[@]}"
```

### Task 16: 恢复批次并禁止未知请求重发

**Files:**
- 新增 `evals/recovery.py`
- 修改 `evals/runner.py`、`evals/__main__.py`
- 测试 `tests/evaluation/test_recovery.py`

**Interfaces:**
- 输入 T03 `Journal.open/snapshot`、T05 `instance(reopen=True)`、T06 `Chat.recover/page`、T08 `workflow.play`、T14 `execute`。
- 输出 `recovery.reconcile(journal: Journal, manifest: Manifest) -> Obj` 分类返回可继续、终态、待核对和仅待评分的工作。`main` 增加 `resume <批次> --live [--profile <原配置>]`，不接受追加预算或覆盖路由。

- [ ] **1. 写失败测试**　分别在登记后、发出后失联、保存后未收到页面响应、作答后未评分、评委发出未返回时中断，重开两次。再变更模型、题包、代码或价格试恢复。

```python
def test_resume_once(restarts):
    assert restarts.same_receipt and restarts.file_versions == [1]
    assert restarts.unresolved_resends == 0 and restarts.previous_held_unchanged
    assert restarts.pending_grades_finished == 1 and restarts.completed_reruns == 0

def test_reject_drift(changed_run):
    assert changed_run.exit_code == 2 and changed_run.sends == 0
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_recovery.py -x`，预期导入 `evals.recovery` 失败。
- [ ] **3. 先查回执**　`recovery.py` 先排除并行恢复者并校验原 manifest、角色授权、价格和预算，再查同一隔离实例的请求或活动号与费用账。只有确定从未发送的步骤可启动。结果未知只记待核，不重发、不清理。已知保存成功后仅恢复展示或核验。
- [ ] **4. 复用调度**　`runner.py` 和 `__main__.py` 沿用原始尝试、命令和费用身份，跳过已有终态，只补未发的后续步骤或评分。已发但无回执的评委请求转人工。停止后可只生成部分报告，版本漂移须另开批次。
- [ ] **5. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_recovery.py -x`，预期重复恢复无新文件版本、无重复计费和请求，变更配置拒绝原地续测。
- [ ] **6. 只提交本任务**

```bash
files=(evals/recovery.py evals/runner.py evals/__main__.py tests/evaluation/test_recovery.py)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Reconcile interrupted evaluations before resuming any work" -- "${files[@]}"
```

### Task 17: 真实界面与批跑一致性及交接

**Files:**
- 新增 `evals/README.md`、`docs/superpowers/agent-evaluation-progress.md`
- 修改 `Makefile`
- 测试 `tests/evaluation/test_parity.py`、`tests/e2e/evaluation_entry.mjs`

**Interfaces:**
- 输入 T05–08 的真实入口、T13 题包、T14–16 批跑和报告。以 `tests/e2e/general_tools.mjs` 的页面行为为对照。
- 输出 `make check-evals` 为独立离线全流程命令，`python -m evals preflight --suite standard` 为日常第一步。保持 `make check`、`make e2e` 与教学命令原有含义。

- [ ] **1. 写失败测试**　先运行 `(cd web && npm run build)` 并验证 `web/dist/index.html` 存在。让 `test_parity.py` 驱动 HTTP 及新浏览器脚本。两端各建独立实例使用同一固定回复场景，按逻辑 ID 对齐。覆盖查证并保存、正常澄清、拒绝覆盖、等待期间撤权。分别记录真实入口。

```python
def test_ui_and_batch(parity):
    assert parity.entries == {"browser","http"} and parity.differences == []
    assert parity.saved_once and parity.rejected_unchanged
    assert parity.old_card_status == 409 and parity.calls_after_revocation == 0
```

- [ ] **2. 确认红灯**　运行 `python -m pytest -q tests/evaluation/test_parity.py -x`，预期缺少浏览器驱动或无法产生两端记录。
- [ ] **3. 从消息框执行**　在 `evaluation_entry.mjs` 用现有 Playwright 从 `web/package.json` 加载 Chromium，操作正式构建的普通聊天。记录请求字段、等待状态、原页、下载和撤权后旧卡。两份结果只消除动态编号与时间噪声，比较材料版本对应关系、权限、提示前成绩和交付物。
- [ ] **4. 接入独立验收**　`Makefile` 新目标先在 web 构建，再检查 `evals` 格式与 lint，运行 `python -m pytest -q tests/evaluation` 和 T15 报告脚本。无构建产物时常规 pytest 的浏览器专项明确标记缺件，专用命令必须实际运行并断言浏览器已执行。无需把开发侧包装进产品。
- [ ] **5. 写交接**　`evals/README.md` 记录预检、配置、批次阅读、诊断、费用对账、中断恢复和本地清理。`docs/superpowers/agent-evaluation-progress.md` 留下基线、准确命令、提交、已验证与未验证项、剩余风险及回退。回退只停测评进程，保留未决批次，使用先前产品检出，无业务表回滚。
- [ ] **6. 确认绿灯**　运行 `python -m pytest -q tests/evaluation/test_parity.py -x`，预期两端事实一致，未使用真实用户资料或网络供应商。
- [ ] **7. 完整回归**　运行 `make check-evals && make check && make e2e`。三条命令均退出 0，核对专用浏览器场景无跳过，逐项记录其他跳过，并将实测命令、结果及未测项目更新到本任务的进度文档。运行 `python -m evals preflight --suite standard`，核实 40 题、50 次主力尝试、外部发送 0。核对 `git diff --check 5e49abf`、`git diff --exit-code 5e49abf -- src web/src`。
- [ ] **8. 只提交本任务**

```bash
files=(evals/README.md docs/superpowers/agent-evaluation-progress.md Makefile tests/evaluation/test_parity.py tests/e2e/evaluation_entry.mjs)
git add -- "${files[@]}" && git diff --cached --check && git commit -m "Verify browser parity and document the offline evaluation workflow" -- "${files[@]}"
```

## 设计覆盖与验收边界

| 已确认章节 | 回查位置 |
| --- | --- |
| 1–2 范围与命令 | T01、T02、T14–17，独立命令、审计记录和接入验证 |
| 3 题包、对话与稳定性样本 | T01、T05、T07、T11、T13 |
| 4–5 真实请求、独立角色及证据 | T02、T04–08、T17 |
| 6 评分与复核 | T09–11、T15 |
| 7 诊断 | T06、T12、T14 |
| 8 经费与恢复 | T02–05、T14、T16 |
| 9 本地报告与验收 | T13–17 |

**离线候选完成条件**　17 个任务按路径提交并核对。保留可离线打开的固定模型样例报告、事件清单、对比结果和复核导出，报告显著标注演练。检查产品源码无改动、工作树干净、未使用外部服务。不以固定回复的通过率代替真实模型成绩。

**后续单独授权的实测**　仅在指定可接收合成材料的角色与端点、有效费率、总人民币额度、凭据环境和实测授权后执行。未满足时止于离线交接。先用 `python -m evals run --profile "$PROFILE" --suite smoke --live --budget-cny "$SMOKE_CNY"` 的非计分合成例核验连通、格式、用量与角色隔离，记录成本并从总授权额扣除，有已发未知金额先对账，剩余额度不足则停止。再按原题和原判据运行 `python -m evals run --profile "$PROFILE" --suite standard --live --budget-cny "$REMAINING_CNY"`。核对 40 个首试位和 10 个重复位、原因分布、逐角色开销、待核费用、逐类抽查和诊断证据。单独记录未完成项，首次测量不得先看成绩再修改标准。
