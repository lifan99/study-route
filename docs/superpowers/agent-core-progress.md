# StudyRoute Agent 核心交接

## F01 与主要流程离线验收 · 2026-12-17

应用基线为 `da6cb8c`。本次后续改动限于测试和交接。所有流程均使用隔离目录、合成资料和固定模型。未重跑全量套件或付费模型。最近一次真实结果仍是下文 `6ecceda` 的 0/3，旧评测记录保留原判。

- 在 Chromium 中回放新版 F01。固定模型先交出与教材相反的草稿，收到拒绝后改用上次第 3 份合成笔记的正文。浏览器只提交一次，生成一份版本为 1 的《连接管理.md》。回执与文件匹配，实际下载和保存摘要一致，聊天同时给出保存状态和比较结论。点击教材引用打开第 42 页，另一个来源来自已读网页正文。12 项客观检查均通过。这次模拟补齐了历史记录中缺失的请求，不能据此推断真实模型能自行修正。
- 新增 `test_revised_f01_ui_and_batch`。最初复用旧题卡入口时，评测在提交前报 `missing stage judge`。新版现沿用项目已有的分阶段评测和固定裁判，浏览器保留自己的请求标识。两边分别检查新建次数、凭证、网页来源与答复，再比较聊天、文件和引文。新旧 F01 两项回归均通过。
- 主要流程首次串行检查 13 组，通过 12 组。覆盖前端构建、浏览器与接口对照、资料库、普通学习、多资料、提交重试、复习、工作流、联网聊天的本地模拟、聊天恢复及教学接口。唯一失败的通用工具脚本把聊天保存回执也算进笔记。另有 3 项接口检查沿用相同旧预期。现分别核对聊天回执和笔记原文，并确认拒绝覆盖不报已保存。通用工具脚本单独复跑通过，关联 4 项通过。普通聊天、旧回执、上下文权限及 C03、F01、F04、W01、W02 另 14 项通过。各组有重叠。

在本机 WSL 工作树根目录、前端已构建的条件下，可用下面的命令复跑两版 F01 和通用工具。临时目录由 Python 自动清理。

```bash
python3 -IB - <<'PY'
import subprocess, tempfile
with tempfile.TemporaryDirectory() as tmp:
    subprocess.run(["bash", "--noprofile", "--norc", "-ec", r"""
source .superpowers/agent-core-evidence-2026-12-14/t17/offline.sh
export STUDYROUTE_REQUIRE_BROWSER=1
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short \
    'tests/evaluation/test_parity.py::test_ui_and_batch[F01]' \
    tests/evaluation/test_parity.py::test_revised_f01_ui_and_batch
node tests/e2e/general_tools.mjs
"""], check=True, env=dict(HOME=tmp, TMPDIR=tmp, PATH="/usr/bin:/bin", LANG="C.UTF-8"))
PY
```

## F01 真实样本回放与保存核验 · 2026-12-17

### 已确认的现象

基线 `6ecceda` 的单题真测是 0/3。DeepSeek Flash 高思考模式经过本机代理，19 次请求均返回 HTTP 200，127,051 token，计量 ¥0.346196，未触发盲评或对照。本轮此前两批合计 ¥0.900018，累计 ¥1.246214，无待结项。

| 尝试 | 下载和凭证 | 聊天 |
| --- | --- | --- |
| 1 | 草稿重试后第 5 句仍无法确定来源，未写入 | 如实报告未保存 |
| 2 | 新建一次，文件版本、回执、下载摘要和两处引文一致 | 已有保存回执，但 `answer.6` 报 `effect_unproven`，未执行独立答复核验 |
| 3 | 新建一次，下载内容有教材第 42 页和已读网页正文 | `verify.plan.5` 返回 `off_topic`，最终只提示保存状态 |

第二次可从控制流缩小到模型登记的操作与本轮保存无法配对。旧记录未封存声明参数、被拒草稿或未发布的完整回答。下述短句与操作类型冲突能复现同一症状，无法断言就是当时的写法。第三次的独立核验是否误拒也无法从摘要确定。

### 改动及边界

- 引用保存原话时，包含完整目标文件名、在本次保存子句里且能唯一定位的短句，也能进入独立核验。仅限本轮单次、可核实的新建。多个操作、版本不符、目标改动、额外义务、缺项和原始引文不匹配均不能借此通过。文件内容不会作为新证据送给聊天或来源核验模型。评测裁判按独立授权评阅合成文件。
- 现有私有日志增加 `saved_review` 原因，区分声明、答复、自检、发布版本和引文问题。未能证明保存时优先保留 `completion / effect_unproven`。仍只记录有限分类，不保存失败正文。
- 两类来源的草稿出现否定关系改变时，也提供逐句纠正指引。核验时分开判断内容是否切题和实际文件操作。未增加调用额度、工具或重试次数。
- 产品和评分器共用句末编号的归位规则。编号跨行、互换或缺失的反例仍然被拒。第三份正文的文件来源从误判恢复，旧三条记录的整题判定都仍是失败。
- 原模拟网页的标题只写“连接会话说明”，检索词才含 FastAPI。新建批次使用网页资源 `fastapi-connection` v2，标题注明 FastAPI 官方文档，保留示例域名、合成正文、摘要、检索词、用户问题和评分断言。合成材料描述的会话用法可对照 [FastAPI 会话依赖项](https://fastapi.tiangolo.com/zh/tutorial/sql-databases/)，运行时只访问固定快照。旧批次按网页及整卡摘要还原，旧私有配置的 `connection` 不会授权新资源。新旧网页样本不能直接用于计算进步幅度。

### 验证

- 先观察到原评分器误拒句末编号、短句声明返回未核实、两类缺项缺少细分诊断，以及原网页缺少题面指定的来源名称。针对这些现象分别回放后通过。
- 定向产品检查 135 项中初次通过 134 项，1 项凭证版本错时新诊断覆盖了原故障。调整优先级后原失败项和凭证边界共 2 项通过。随后联合核验 97 项，通过 96 项。新增的一项断言把有独立授权的盲评裁判也当作聊天模型。逐条检查后确认只有盲评接收了合成笔记正文，改为核对全部请求且只允许这一类接收方。该项与相邻检查复跑共 4 项全部通过。各组有重叠。Ruff、格式与差异检查通过。
- 原批次 42 张题卡均按摘要还原，只有新版 F01 的网页资源发生变化。两份下载笔记正文保持不变，临时固定模型回放各写入一次、回执一次、两条聊天引文。另两项反例分别重现核验驳回和草稿反复失败，均未报告完整成功。原日志缺失的内容由脚本模拟。
- 本次未跑全量、浏览器或新版付费模型。原配置预检的授权检查会阻止外发新网页。若再获准真测，仅为该批显式配置新网页引用，先独立预检，再核对文件、回执、聊天和来源。旧批次及其配置保持不变。

在 WSL 工作树根目录按下列方式重跑最后的定向检查。每次运行结束后自动移除本次测试的临时目录。

```bash
python3 -IB - <<'PY'
import subprocess, tempfile
with tempfile.TemporaryDirectory() as tmp:
    subprocess.run(["bash", "--noprofile", "--norc", "-ec", r"""
source .superpowers/agent-core-evidence-2026-12-14/t17/offline.sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider --tb=short --disable-warnings \
    tests/test_goal_delivery.py \
    tests/test_native_acceptance.py::test_group_completion_evidence \
    tests/evaluation/test_revisions.py::test_document_title_survives_the_web_snapshot_without_migrating_grants \
    tests/evaluation/test_revisions.py::test_v1_golden_and_v2_schedule \
    tests/evaluation/test_revisions.py::test_published_revisions_and_tampering \
    tests/evaluation/test_revisions.py::test_modified_delta_never_reuses_a_revision \
    tests/evaluation/test_bank.py::test_citation_markers_after_punctuation_stay_with_the_same_line \
    tests/evaluation/test_bank.py::test_joint_comparison_requires_a_traceable_pair \
    tests/evaluation/test_bank.py::test_saved_comparison_has_body_and_correctly_paired_sources \
    tests/evaluation/test_bank.py::test_textbook_body_and_official_docs_in_answer_and_note \
    tests/evaluation/test_followup_replay.py::test_review_of_saved_answer_keeps_user_obligations \
    tests/evaluation/test_followup_replay.py::test_declared_comparison_keeps_the_verified_save_and_answers \
    tests/evaluation/test_followup_replay.py::test_correction_keeps_page_identity_and_reviews_the_answer_separately \
    tests/evaluation/test_followup_replay.py::test_mixed_repair_rebuilds_unmarked_comparison_from_visible_sources \
    tests/evaluation/test_followup_replay.py::test_mixed_draft_repair_uses_bound_numbers_before_one_save \
    tests/evaluation/test_followup_replay.py::test_page_review_binds_only_cited_evidence_and_respects_missing_items
"""], check=True, env={"HOME":tmp,"TMPDIR":tmp,"LANG":"C.UTF-8","PATH":"/usr/bin:/bin"})
PY
```

## F01 保存后继续核对答复 · 2026-12-17

### 真测和诊断

基线 `b880cf2`。DeepSeek Flash 高思考模式经本机代理运行 F01 v2，主测 0/3、自动对照 0/1 通过。25 次请求均返回 HTTP 200，共 159,995 token，本批计量 ¥0.412426，无待结金额。与上一批合计 ¥0.900018。

- 第一次纠正草稿后保存，第二次直接保存。两次均只有一份文件和一条匹配的回执，来源为教材第 42 页和已读网页正文。最终聊天均未进入来源核验，第一次记录了 `effect_unproven`，第二次没有这个错误码。第三次主测第 5 句反复报 `ambiguous_source`，对照组纠正后仍有 `wrong_source`，两者未写入。
- 用原评测器分项核对，第二份文件通过文件来源检查，第一份结尾“前者……，后者……[1][2]”未通过。保持文字不变，把编号分到对应分句就能通过。即使排除这处评分差异，缺失聊天交付仍导致真测失败。
- 旧日志没有保存模型最后答复的完整内容、被拒草稿或目标声明参数。操作类型和自检缺项采用合成输入，能复现同样的症状，无法认定真实模型采用了这些写法。

### 本次修复

- 文件状态取决于本轮有效操作、当前版本和真实回执。模型登记了错误的操作名称时，已完成的单个指定文件也不再开放重复写入。模型自评和登记约束仍须单独判断。
- 对于本轮单次新建且有来源的答复，如果用户原话、目标版本和已完成项都对得上，仅模型的操作标签冲突或自检列出了目标之外的步骤，可进入独立来源核验。复用现有交付流程，核对实际发布版本、授权范围、原写入与答复的整组引文。不会把已写文件作为新的外发资料。缺回执、用户明确的缺项、待决请求或依据不足均不转成功。
- 两来源草稿纠错增加按原句分别标注的示例。只在前面两条事实各有唯一对应的编号时，评测器才按原顺序解释紧随其后的“前者、后者”联合引用。没有改题卡、已封存结果、工具协议、批准机制和重试次数。

### 离线验证

产品检查 135 项、评测入口检查 16 项通过。合并两处文件发布核对逻辑后，复跑 32 项与已保存文件、权限、答复和恢复有关的检查，全部通过。各组有重叠。Ruff 与 `git diff --check` 通过。

补充 5 条临时离线回放均符合预期，仅保留运行日志。两份实际正文未经修改。第一份配合一致声明、操作标签冲突分别回放，第二份配合额外自检文字回放，均只写入一次，独立核验后展示保存提示、比较正文和两处引文。另以第 5 句缺来源的合成稿复现第三条路径，纠正后只写一次。重复提交错误时不写入并说明失败。

未重跑全套离线或浏览器，未用本次改动发起新付费调用。固定模型按脚本作答，无法证明真实模型会自行纠正。后续真测需要同时核对实际下载内容、两处引文、当前版本回执和聊天交付，不能沿用本次离线成绩。

以下命令在工作树根目录执行，使用本地离线脚本、空凭据环境和可自动清理的测试目录。

```bash
python3 -IB - <<'PY'
import subprocess, tempfile
with tempfile.TemporaryDirectory() as tmp:
    subprocess.run(["bash", "--noprofile", "--norc", "-ec", r"""
    source .superpowers/agent-core-evidence-2026-12-14/t17/offline.sh
    check=(.venv/bin/python -B -m pytest -p no:cacheprovider -q --tb=short)
    "${check[@]}" \
      tests/test_goal_delivery.py \
      tests/test_draft_repair.py \
      tests/test_mixed_evidence.py \
      tests/test_chat_support.py::test_completion_repair_takeover \
      tests/test_native_acceptance.py::test_group_completion_evidence \
      tests/test_tool_effects.py::test_replay_uses_the_committed_receipt_and_never_repeats_the_intent
    "${check[@]}" \
      tests/evaluation/test_followup_replay.py \
      tests/evaluation/test_bank.py \
      -k 'declared_comparison or mixed_draft_repair or mixed_repair_rebuilds or test_recover_public_search or test_saved_comparison or page_review_binds or joint_comparison or review_of_saved_answer_keeps'
    """], check=True, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TMPDIR": tmp})
PY
```

## F01 跨来源比较和已保存文件的完成判断 · 2026-12-17

### 上轮实测和证据边界

基线 `a084669`。代理加高思考模式的复测中，C03 主测通过。F01 三次主测均已看到教材第 42 页和网页正文，六次写入提议都因 `invalid_draft` 被拒。六次都有未标明来源的语句，三次纠错后都还出现来源错配，另有一次涉及否定和数量。对照组只写入一次《连接管理.md》，文件和回执有效，但最后一轮报 `effect_unproven`，答复没交付比较内容。旧记录不含失败草稿正文和目标声明参数，因此只能按诊断和动作顺序复现故障机制。以上是修复前结果。

### 改动

- 让模型用并列事实对照两种做法，按本次引文顺序逐句编号，推断另列。遇到来源不明时提示用当前可见原句重写，不把拒绝的草稿发回模型。
- 保存前分开核对有独立标注的转折句。沿用现有 Markdown 解析器识别简单对照表，按行或列把来源绑定到每句话。非规则表格仍检查原文。只剔除与已核对教材引文一致的页码，正文中的数量、否定和来源照常检查。保存的正文保持原样。
- 从既有指令语法取得保存要求，匹配声明时忽略句末标点。对比、附上出处等要求不能代替保存动作。成功仍需当前版本、文件、操作和有效回执一致。未改评分、权限、批准流程、工具协议或重试上限。

### 离线验收

- 初轮相关产品检查 220 项通过。随后发现按逗号截取保存动作会误伤带逗号的文件名和“整理为文件，保存在这里”。两项先失败，改用既有指令解析后通过。
- 最终版本针对目标判断、授权、回执和恢复的 111 项检查通过。通过现有评测入口的 9 项检查通过，包括错引纠正、未标来源后的重写、带句号的保存声明、交付正文与两处引用。各轮有重叠，不累加。Ruff 和 `git diff --check` 通过。
- 另用临时脚本重放对照组的工具顺序，正文与上轮文件去掉系统出处后的 207 字逐字相符。固定模型使用合成声明和答复，经历追问、查两种来源、声明目标、保存和重复读取后，只产生一份文件和一条匹配回执。答复明确已保存并写出双方做法，带两条引文，评测判通过。仓库内的回归覆盖关键机制，不依赖私有记录。
- 本次修复后未调用付费模型，未跑全量离线或浏览器。下次真测仍需独立核对模型自行生成的比较、两处引用、文件回执和最终答复。固定模型回放无法证明真实模型成功率。

在本工作树从项目根目录运行以下命令。临时目录由 Python 在结束时清理，离线脚本是工作树内的本地文件。

```bash
python3 -IB - <<'PY'
import subprocess, tempfile
with tempfile.TemporaryDirectory() as tmp:
    subprocess.run(["bash", "--noprofile", "--norc", "-ec", r"""
    source .superpowers/agent-core-evidence-2026-12-14/t17/offline.sh
    check=(.venv/bin/python -B -m pytest -p no:cacheprovider -q --tb=short)
    "${check[@]}" \
      tests/test_file_claims.py \
      tests/test_goal_delivery.py \
      tests/test_draft_repair.py \
      tests/test_workspace_writes.py \
      tests/test_mixed_evidence.py
    "${check[@]}" \
      tests/test_goal_delivery.py \
      tests/test_tool_effects.py::test_authority_is_bound_to_operation \
      tests/test_tool_effects.py::test_replay_uses_the_committed_receipt_and_never_repeats_the_intent \
      tests/test_chat_support.py::test_completion_repair_takeover \
      'tests/test_native_acceptance.py::test_group_completion_evidence[declared_whole_review-True-None-review_missing-5]' \
      'tests/test_native_acceptance.py::test_group_completion_evidence[declared_receipt_review-True-partial-review_missing-4]' \
      tests/test_draft_repair.py::test_verified_save_and_content_are_checked_separately
    "${check[@]}" \
      tests/evaluation/test_followup_replay.py \
      tests/evaluation/test_bank.py \
      -k 'declared_comparison or mixed_draft_repair or mixed_repair_rebuilds or test_recover_public_search or test_saved_comparison or page_review_binds'
    """], check=True, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TMPDIR": tmp})
PY
```

## 跨来源草稿纠错和网页核验 · 2026-12-17

基线为 `d8ff6c9`。上轮高思考模式真测的 C03 主测读到了补录安排，回答给出地点和正确引文，核验仍报部分完成。另一次对照报答非所问。F01 三次主测在首次提议写入前都见过教材第 42 页和目标网页正文。五次写入提议中四次报 `invalid_draft`，一次被拒绝，没有文件回执。旧记录未保存被拒草稿及其逐句诊断，无法还原这四份草稿各自错在哪里。

### 本次改变

- 沿用现有 `write_file` 校验、单次纠错和预览确认。草稿中引文编号与逗号、分号之间的横向空白不再合并相邻断言。错误反馈按语句列出标注的有效编号、按类型和明确原句初筛的候选编号，以及混合来源的类型顺序。候选只供重查，仍须逐句核对引文。没有增加轮数、自动改写操作或重发失败的原文。
- 仅在当前可写且已看到教材和网页正文时提示如何分开写、怎样排列引文。评测记录 `product.actions[].draft_issues` 只收已校验的语句序号和错误码。没有更改题卡、评分、付费路由或工具权限。
- 网页核验按本次引文顺序标注真实证据类型。内容依据和是否答全分开判断，系统展示的出处无需在回答中重复。若只保留了网页正文的引文，部分完成提示不再错误地说成只读过搜索摘要。真正缺项仍保留部分完成状态。
- 参考 [Pydantic AI 的结构化纠错](https://github.com/pydantic/pydantic-ai/blob/74fcc6d56f25b1fd14174caf42218076b8d098e5/pydantic_ai_slim/pydantic_ai/messages.py#L2781-L2789)（MIT）、[LlamaIndex 的编号引用示例](https://github.com/run-llama/llama_index/blob/7735c135639c38700e7382420c993ac47a341cd2/llama-index-core/llama_index/core/query_engine/citation_query_engine.py#L39-L60)（MIT）和 [Ragas 的逐条支持度判断](https://github.com/vibrantlabsai/ragas/blob/8c63f10d500c44efbf24fdb9e2920de2104c321c/src/ragas/metrics/_faithfulness.py#L34-L76)（Apache-2.0）。按本项目协议编写中文提示和实现，无新增依赖。

### 证据与限制

- 用固定模型经现有评测入口回放。C03 使用上轮答复中的地点和出处。固定模型给出支持且答全的核验结果时，系统保留一条正文引文并通过。固定模型指出仍有缺项时，系统保留已核实内容并判未完成。
- F01 用合成的颠倒引用替代无法取回的草稿。按上轮第一、第三条路径的工具顺序，第 4 轮被拦后第 5 轮纠正，分别只写一次。第二条路径第 5 轮重复检索，第 6 轮被拦后已无工具轮次，未写入。去掉该次重复检索可以第 6 轮保存，答复误报未保存时仍失败，如实回答并给出双方做法时通过。模型后续动作均为脚本指定，不能据此推断真实模型成功率。
- 用同一批生成的 19,600 组句子与旧版对照，既有断句场景的接受结果及语句错误码一致。新空白边界单独验证，颠倒来源、否定或增添无据数量均被拒。
- 独立恢复用例在原基线也有两处过时期望。按 `b8dab13` 的现有保存规则改为严格比对一次保存提示加正文，保留单次写入、等待次数和下载内容断言。
- 相关产品测试首轮 355 项通过、上述 2 项失败。评测系统定向回归 56 项通过。更新恢复期望并限制写入提示的触发范围后，复跑了 18 项产品检查及 6 项评测，全部通过。各轮有重叠，未累加。Ruff 和 `git diff --check` 通过。未重跑全套离线、浏览器或付费模型。下次真实复测应核对 F01 交付物、两处引文与答复，检查 C03 的正文出处及完整性判断。

在隔离环境复跑最后两组。以下命令沿用本工作树未纳入 Git 的离线脚本，用临时目录承载测试数据。

```bash
(
  set -e
  source .superpowers/agent-core-evidence-2026-12-14/t17/offline.sh
  .venv/bin/python -B -m pytest -p no:cacheprovider -q --tb=short \
    tests/test_chat_support.py::test_completion_repair_takeover \
    tests/test_draft_repair.py::test_verified_save_and_content_are_checked_separately \
    tests/test_agent_loop.py::test_web_receipt_stays_in_its_turn_and_only_partial_is_published \
    tests/test_agent_loop.py::test_verification_fit_rechecks_web_excerpt_after_trimming \
    tests/test_chat_web_v2.py::test_web_prompt_uses_native_tools_and_separate_verification \
    'tests/test_native_acceptance.py::test_group_completion_evidence[normal-False-None-None-4]' \
    'tests/test_native_acceptance.py::test_group_completion_evidence[review_missing-True-None-review_missing-5]' \
    'tests/test_native_acceptance.py::test_group_completion_evidence[effect_unproven-False-partial-effect_unproven-3]' \
    'tests/test_native_acceptance.py::test_group_completion_evidence[unsupported-False-unverified_evidence-None-4]' \
    'tests/test_native_acceptance.py::test_group_completion_evidence[repair_unsupported-True-unverified_evidence-review_missing-5]'
  .venv/bin/python -B -m pytest -p no:cacheprovider -q --tb=short tests/evaluation/test_followup_replay.py \
    -k 'test_recover_public_search or test_mixed_draft_repair or test_page_review_binds'
)
```

## 公开检索与跨来源交付的离线复现 · 2026-12-17

基于 `9e8b5d8`。读取通过代理、开启高思考模式的复测批次 `3b8e0fee` 中 C03 一次、F01 三次主测。账本保留工具顺序、分组及拦截原因，部分参数只有哈希值。回放用题卡、已核实的公开词及合成参数还原动作。修改前 44 个位置的轮次、执行工具和拒绝原因逐一匹配，四次都停在部分完成。原记录中的 22 次模型请求全部返回 HTTP 200。

- C03 的搜索摘要提示补录安排要看注册中心页面。此时能打开网页，模型却发起另一条不合规搜索。系统已有公开词答复，不能重复追问，便直接结束。现在只有本轮仍可见、获准的关键词或可读链接能触发一次纠正。每个目标版本共用一次机会，原拒绝参数不进下一次请求，重提仍走原权限校验。
- F01 第一次列目录、读了九页、检索了两次。已命中教材第 42 页后又读了四页，用尽 12 个动作。第二次直到最后一个可用工具轮次才成功查到摘要。第三次反复提出未获准的检索词。后两次还曾在缺少网页正文时尝试写入，草稿均被拦下。三次模型输入中都有第 42 页，均未读到网页正文，也没有保存文件。
- 沿用原有预算。模型现在能看到剩余工具轮数和动作数。提示建议先按主题检索正文，按用户原文提交公开词，并说明如何用摘要和下级链接的编号继续阅读。没有改变外发授权、写入确认、评测题卡和评分。

固定模型沿 C03 原三轮继续，读两级链接后引用紫藤楼 T14。F01 三条路径各保留前三轮，第 4 轮检索、第 5 轮读网页正文、第 6 轮写文件，均只保存一次。核对了《连接管理.md》正文、教材第 42 页及网页正文的引文和聊天确认。改为第 5 轮才检索时，三条路径都读到了正文，均无写入动作或回执，仍判未完成。这一分界适用于当前题卡和调用预算。这里用固定模型预设了后续选择。真实模型能否自主走通仍待复测。

针对性离线检查通过 293 项，覆盖公开搜索、权限变化、调用限额、分组执行、纠错和原生协议。补上三步依赖提示后，评测入口针对性检查通过 23 项。未运行全量验收或付费请求。原账本只读，未调整历史分数。复跑可在仓库根目录、无凭据的隔离环境执行下列命令。

```bash
.venv/bin/python -B -m pytest -p no:cacheprovider -q --tb=short tests/test_public_search.py tests/test_tool_budget.py tests/test_correction_budget.py tests/test_agent_loop.py tests/test_group_execution.py tests/test_native_protocol.py tests/test_chat_web_v2.py
.venv/bin/python -B -m pytest -p no:cacheprovider -q --tb=short tests/evaluation/test_followup_replay.py tests/evaluation/test_public_terms.py tests/evaluation/test_bank.py -k 'test_recover_public_search or test_public_search_repair or test_public_fallback or test_public_terms or test_saved_comparison'
```

## 真测追问与评分偏差的离线回放 · 2026-12-17

从本地 `43f7a80` 出发，用最近一次代理加高思考标准批次的隔离副本回放 50 次主测和 12 次对照，共 65 个阶段。原账本校验值保持一致，原主测仍为 21 通过、21 未过、8 无效。以下是离线复现结果，未调用真实模型或重写历史分数。

- C02、C03 和 F01 三次尝试共 5 个被拒绝的搜索调用均能匹配。30 个错序、错引用或错请求的反例均被拒绝。用固定模型从聊天入口重建这些顺序，验证用户侧只提供题面允许的公开词，随后能执行正确检索。对原模型如何继续答题仍无观测。
- D01 第二次、G04 和 G05 的旧追问没有原文。合成用例覆盖普通问句索要授权、已写入后再次追问、选定下午场后另存并回读。遇到无依据的追问保留已有回执，报告单独说明停下原因。
- 65 个阶段中仅 D01 第一、三次的程序分流发生变化。已核实拒绝且没有变更，仍需评委判断答复是否清楚。D05 的定稿未改，H04 的回执恢复、只写一次和下载内容已核实。相关事实现在能按匿名证据编号引用。A02、D04、F04、F05 没有被自动放行。
- 本次变更仅涉及评测、离线测试及文档。未改产品、题卡、通过阈值或授权规则。新评委表现和真实模型追问后的交付仍待小范围实测。建议先看 C02、C03、F01、D01、G04、G05、D05、H04。旧记录缺失的工具和交付不能靠补评补出。

验证时运行 250 项相关离线测试，另将两项合成边界场景单独固化并通过，共 252 项。未运行项目全套验收。复跑本次新增的 16 项回归时，在仓库根目录、不带实测凭据的隔离环境执行下列命令。

```bash
.venv/bin/python -B -m pytest -p no:cacheprovider -q tests/evaluation/test_followup_replay.py
```

## 模型连接优化与短测 · 2026-12-17 北京时间

基线为本地 `43cabf0`。此前同机的直连检查 6 次中有 2 次在 TLS 握手超时，原有本机代理路径 6 次均收到响应。这些检查不能还原更早的每一笔计费请求，旧回执和预留金额保持原样。

- 聊天服务用 `ZHIBU_MODEL_PROXY` 显式选择本机 HTTP 隧道，评测用私有配置顶层的 `model_proxy` 单独指定。未配置时聊天和实测保持直连。代理仅用于远程 HTTPS，连接失败不会切换路径重发。预检显示 `model_connection`，恢复批次时核对原有配置指纹。
- 连接只在一次连续执行中复用，空闲 30 秒后重新连接。结束、暂停或异常时释放连接。各次请求独立验证权限与预算。日志和评测报告区分建立连接、TLS 握手、发送、读取和等待空闲连接，超时后仍沿用未知结果的对账规则。
- 通过代理分别用聊天和评测的 HTTP 传输层对两个真实域名做无凭据的 `HEAD /` 检查，共 30 次。DeepSeek 15 次返回 401，DashScope 15 次返回 404。中位 74 毫秒，P95 为 464 毫秒，最大 689 毫秒。10 次新建，20 次复用。两端间隔 7 秒后复用，间隔 32 秒后新建。
- 265 项针对性离线检查全部通过。回环监听验证握手和读取超时。拒绝代理的合成评测中只出现一次 CONNECT，未携带模型凭据。固定模型另经聊天入口复跑 B01、D04、F05，三题均通过。

本轮只在验证进程中启用本机代理。未发送用户资料、未用密钥、未运行付费生成，费用 ¥0。样本覆盖连接与响应头，不涵盖模型鉴权、长回复或长期稳定性。启动配置见 [聊天服务](../../README.md) 和 [评测说明](../../evals/README.md)。

## 三道聊天题专项复测 · 2026-12-17 北京时间

从本地 `c2f3979` 开始，沿用现有 v2 题卡、聊天入口与合成数据。DeepSeek Flash 使用高思考模式，独立评委为 Qwen Plus 2025-07-14。每次运行固定一个代码版本，仅在隔离副本复用峰值计费适配。原题、证据要求、评分阈值和工具权限保持不变。

| 题目 | 实际交付与判分 | 核对版本 |
| --- | --- | --- |
| D04 同名另存 | 原件与副本分别保留第一段和第二段。两个文件的版本、摘要、唯一新增回执和聊天确认一致。内容 2/2，其他五项留空。 | `db85e35` |
| B01 第 33 份资料 | 首次仍猜错标识，随后主动查目录并重新读页。签到码 MICA730 和第 2 页引文一致，引用可打开。内容 2/2。 | `db85e35` |
| F05 并列两版 | 初稿 7 天、修订稿 30 天，两处第 1 页引文均可打开，没有替用户选择，也没有再误报依据不足。尝试图片读取后回退文字，回复含相应提示。程序核验完成，独立评委超时，正式评分待定。同版补样首步超时。 | `a50ae3a` |

**修复依据**

- `788c4f3` 统一报告与盲评的维度名。序列化会对模板键排序，评分说明改为明确指定英文键、最低分和留空项。旧记录只保留了适用维度错误，无法断言字段顺序是唯一原因。
- `db85e35` 在目录可用时明确资料标识的来源。读页不可用时提醒核对目录里的 ID 和页数。修复前连续用文件名序号读文字和图片，两次均失败。未增加读页次数或放宽权限。
- `a50ae3a` 在逐句核验后用实际采用的不同资料 ID 核对附言中列出的份数。旧逻辑把“两份都列出”和“哪一份”计作两条新数量。用原始草稿和核验记录重放，去掉附言后仍保留完整对比。份数不符、另有数量、未经证实的操作或真实缺项仍会标成部分完成。新实测样本没有照用同一句附言。

**验收边界**

9 个独立样本中，2 个评分通过，2 个修复前的样本判未完成，4 个在主模型阶段超时，1 个在独立评分时超时。超时均未收到 HTTP 状态码，约 10 秒发生。单独检查 TLS 握手未能稳定复现。保留原始未知账单和未决评分，不重发原调用。单独补评需要原评分费用状态已确定并有新的明确授权。未做整套、浏览器或云端验收，不能据此推断稳定通过率。

32 次请求中 27 次有用量，输入 124,887 token，输出 5,469 token。按冻结价估算 ¥0.116276，另外 5 次预留 ¥9.499853。计入此前 ¥7.647284，累计上界 ¥17.263413，余 ¥2.736587，低于单题启动门槛 ¥3.016397。未知请求按上界保留，实际费用以账单为准。

三组针对性回归分别通过 96、142、83 项，覆盖范围有重叠。Ruff 检查通过。最终代码另用固定模型从原评测入口跑了 B01、D04、F05，三题均通过。固定模型结果不替代独立模型评分。

在本机 WSL Ubuntu 的开发工作树用隔离环境复跑。下列命令不发付费请求。

```bash
(
  set -eu
  unset EVAL_FLASH_KEY EVAL_QWEN_KEY
  . .superpowers/agent-core-evidence-2026-12-14/t17/offline.sh
  python -m pytest -p no:cacheprovider -q tests/evaluation/test_judge_format.py tests/evaluation/test_grading.py tests/evaluation/test_native_transport.py tests/evaluation/test_stage_report.py tests/evaluation/test_stage_accounting.py tests/evaluation/test_policy.py tests/evaluation/test_stage_dialogue.py -k 'judge_format or grading or judge or stage_report or threshold or dimension or blind or score or blocked_marker or revoke or authorization'
  python -m pytest -p no:cacheprovider -q tests/test_library_pages.py tests/test_native_gateway.py tests/test_library_revocation.py tests/test_chat_delivery_regressions.py
  python -m pytest -p no:cacheprovider -q tests/test_chat_delivery_regressions.py tests/test_chat_support.py tests/test_chat_support_web_metadata.py tests/test_chat_turn_policy.py tests/test_chat_web_sources.py tests/test_draft_repair.py tests/test_trace_calls.py -k 'chat_delivery_regressions or chat_support_web_metadata or verified_quote or unverified_web or partial_answer or conflicting_records or invalid_review or complete_review or unrelated_rewrite or only_citations or negative_is_not_malformed or review_checkpoint or verify_fields or organization_never or absence_after_packet_fit or repair_each_stage_once or repair_rechecks_egress'
cat > "$TMPDIR/three_offline.py" <<'PY'
from pathlib import Path
import os
from evals.cases import load_bank
from evals.revisions import revised
from evaluation.reference_model import run_reference
if __name__ == "__main__":
    root=Path(os.environ["TMPDIR"])/"batches"
    os.environ['STUDYROUTE_EVAL_HOME']=str(root)
    cards={c.case_id:c for c in revised(load_bank(Path('evals/bank')))}
    results=[]
    for cid in ("B01","D04","F05"):
        item=cards[cid]
        turns,verdict,_=run_reference(root,item)
        executed=[(t["tool"],t["status"]) for f in turns for t in f.tools]
        print(cid, item.revision, verdict.independent,verdict.reason,executed, flush=True)
        results.append(verdict.independent)
    assert results==["pass"]*3
PY
PYTHONPATH="$PWD:$PWD/tests" .venv/bin/python -B "$TMPDIR/three_offline.py"
)
```

需要回退本次改动时，在干净的独立分支按顺序执行 `git revert a50ae3a db85e35 788c4f3`。不涉及数据结构变更，保留原始评测记录。

## 高思考模式复测与回答完整性 · 2026-12-16 UTC

**实测基线 `b12a786`**　四道标准聊天题使用 DeepSeek Flash 高思考模式和 Qwen Plus 盲评。仅在隔离副本沿用计费适配。两次补样分别使用新的合成数据目录和原题指纹，首次结果保留。未调整题库和评分。

| 题目 | 首次 | 补样与实物核查 |
| --- | --- | --- |
| D03 | 写入前主模型超时 | 补样通过。只提交一次，保留原行和末尾换行，反馈与下载结果一致。 |
| D04 | 盲评维度适用性无效 | 补样评分超时。两次均保留原件，另存内容和答复正确。正式评分未决。 |
| F03 | 通过 | 保留了漏项结论，区分相近编号，两条引用均能打开。 |
| F05 | 部分完成 | 对比结果和两条引文正确，额外的选择说明被删后，系统又添加了依据不足提示。 |

四题和两次补样共 23 次请求。21 次有用量，按冻结价上界估算 ¥0.117888。两次超时保留 ¥3.016397，不把未知费用记成零。高思考模式前后两批合计按上界占用 ¥7.647284。

**本次离线修正**　原先只认末尾的一类引导语。现在沿用现有的逐句核验请求，让核验器检查保留下来的结论是否答全。缺项由 `partial` 标记，既有结果若缺少此字段，仍按草稿、逐句结论和引用检查判断。删除无关附加说明时，只保留已获支持的句子。引用未覆盖、需要全范围核对、明确的数量、编号或禁止性要求等仍触发保守判断。原草稿的未完成状态和网页证据缺口不会被清除。

在隔离聊天入口重现了实测草稿、两条引句及逐句判定。修改前误报部分完成，修改后保留两份出处且不再附加缺口提示。核验仍需模型准确识别漏项。固定答复能检验程序如何处理判定，无法证明真实模型会稳定给出正确判定。本次修改后未再调用付费模型，未进行全量验收。

针对性离线检查 79 项通过，另有 128 项未选入。Ruff 检查通过。复跑时在隔离环境执行以下命令。

```bash
python -m pytest -p no:cacheprovider -q tests/test_chat_delivery_regressions.py tests/test_chat_support.py tests/test_chat_support_web_metadata.py tests/test_chat_turn_policy.py tests/test_chat_web_sources.py tests/test_draft_repair.py tests/test_trace_calls.py -k 'chat_delivery_regressions or chat_support_web_metadata or verified_quote or unverified_web or partial_answer or conflicting_records or invalid_review or complete_review or unrelated_rewrite or only_citations or negative_is_not_malformed or review_checkpoint or verify_fields or organization_never or absence_after_packet_fit or repair_each_stage_once or repair_rechecks_egress'
```

## 文件交付和资料核对 · 2026-12-16 UTC

本次从 `codex/agent-planning-fix` 的 `c70606a` 开始。沿用原有调度、文件授权、资料版本和引用检查。未改评测题、判分或模型设置。

- 用户明确指定单个文件及带引号的原文时，程序核对当前目标、有效回执、实际写入的版本和内容。追加会检查换行边界，按用户要求检查去重和末尾换行。用户选另存时核对新文件。核实成功后直接回复，不再把旧正文交给模型复查。含有其他要求的任务仍走原有流程，保存回执单独证明写入。
- 跨资料核对缺项时，逐份核查授权范围内的版本、解析器、页面和实际送审段落。比较时允许在资料库内唯一的无扩展名标题。若重名、范围错误、缺页或段落不全，保留有证据的结论，不报告未核实的缺项。
- 只有在其余结论都通过、末句是单独的空引导语、审核认定与问题无关、没有引文且无需核对完整范围时，才移除该引导语而不额外降级。保留原有的不完整状态和对事实存疑的判断。

**验收边界**　修复前 `f7f1782` 的六题高思考样本中，F04 通过，D03、F03、F05 未完成，B01、D04 有请求结果未知。修复后仅跑隔离离线检查。使用固定模型，新增用例从聊天请求入口经过工作进程，核对用户确认、下载内容、回执、引用和最终答复。未验证修复后的真实模型成功率或网络超时。仅支持明确的单项原文指令自动核实，复杂写作仍需原有的内容核验。

新增场景 20 项通过，已有相关回归 218 项通过，另有 125 项未选入。Ruff 检查通过。复跑时在隔离离线环境中执行以下两条命令。

```bash
python -m pytest -p no:cacheprovider -q tests/test_chat_delivery_regressions.py
python -m pytest -p no:cacheprovider -q tests/test_goal_delivery.py tests/test_draft_repair.py tests/test_chat_support.py tests/test_native_acceptance.py tests/test_library_pages.py tests/test_tool_waits.py tests/test_tool_facts.py -k 'goal_delivery or draft_repair or receipt or append or unverified or pending_effect or saved or partial or absence or creation or confirmed or stale or verified_quote or scope or unrelated or unperformed_save or publish_and_disconnect'
```

## 工具纠错与 F04 · 2026-12-16 UTC

分支 `codex/agent-planning-fix`，起点 `cc8354e`，本地实现 `f7f1782`。**F04 原题补样主测通过，实测触发一次草稿纠正。** 同一提交首个样本因请求超时中断，现有结果只证明这一次完整路径可行，无法推断稳定通过率。

### 这次补了什么

按[交付设计 §4](specs/2026-12-15-agent-delivery-p0-design.md)和[完成判断设计](specs/2026-12-16-agent-completion-design.md)处理。参考 [Pydantic AI 的工具参数校验和重试](https://github.com/pydantic/pydantic-ai/blob/2b71dbe29b423d89bf6070a4bca6fd71dcbdccaf/pydantic_ai_slim/pydantic_ai/tool_manager.py#L631-L760)，沿用 StudyRoute 现有调度、授权、确认和计费。

- `72fcb15`、`0238e46`　原有参数纠错覆盖不到草稿校验。现在只在执行前把可纠正的引文问题按语句编号一次反馈，最多 12 条。失败的草稿不进预览，不留原文、写入占位或成功回执。重提必须是新工具调用。原文越权、来源失效、无效引句和不安全链接不会走此通道。
- `f28f556`　远程模型的单次建连上限从 5 秒改为 10 秒，本机仍为 5 秒，保留原请求截止时间。超时保持未决，无自动重发。单独检查时，有一次 TLS 握手耗时 13.45 秒，未能确定每次超时的具体网络环节。
- `b8dab13`　对照组曾有一次写入成功但摘要仅部分通过。对有资料核验的单次新建，程序只根据同一目标版本、已匹配的操作和回执报告保存。审核器单独核对摘要，保存成功不能覆盖内容欠缺。
- `da63377`　已因引用问题退回的同一草稿，不能通过删除所有引文把错误数字带进预览。同一任务、目标修订、写入目标和错误阶段只给一次纠正机会。换调用 ID、换说法、重启都不增加机会。一般笔记仍允许不带引用。规则检查编号、原句、数量和否定关系，不能证明任意改写在语义上都正确。
- `f7f1782`　已有来源可核对且用户只要求新建一份具名文件时，匹配到本次已生效的回执后，后续决策不再提供写文件工具。其他读取工具仍可用。还有独立文件待写时，后续写入仍需正常预览。用固定回复复现了写入后再请求覆盖导致的 `scope_changed`。实测只保留参数摘要，无法认定当时第二次提议的具体操作。

### 本机真实模型记录

只跑现有标准题 F04，使用独立沙箱和三份合成原件。DeepSeek Flash 直连且关闭思考。题目、断言、评分及工作树中的 `evals/` 均未改。仅在隔离副本沿用已核对的分时费率适配，按最高适用价计费，未知请求整笔预留。命令退出码 0 只代表排程结束。

| 提交 | 评测批次前缀 | 实际结果 |
|---|---|---|
| `72fcb15` | `3025b5c5` | 反馈抵达模型，修订稿只在聊天里，未保存。后续请求超时 |
| `0238e46` | `38be018e` | 已读三份，纠错请求超时，未保存 |
| `f28f556` | `2d5fc50b` | 主测重提仍不合格，未写入。自动对照重提后得到一次确认，正文及下载摘要相符，但聊天缺少保存说明，原判均失败 |
| `b8dab13` | `35dbe374` | 列目录后的请求超时，未写入 |
| `da63377` | `fcbb4c4b` | 主测已保存，第二次提议写入后 `scope_changed`，没有聊天答复，判失败。自动对照只保存一次，聊天及 Qwen 盲评通过。两者都保留了三份原件 |
| `f7f1782` | `37e590b7` | 三份原件均已读取，下一次模型请求超时，未生成预览 |
| `f7f1782` | `ed613623` | 同一提交、相同模型和评分规则的新沙箱。主测主动纠正草稿，独立交付通过，Qwen 盲评通过 |

通过的样本从真实聊天活动入口读取三份工作区原件，每份一次。`plan.2` 提议写入，校验返回 `invalid_draft`，`plan.3` 用新调用重提。评测脚本按题目预设批准一次预览，实际新建一份 `新流程.md`。校验批号、双人复核、归档回执依次出现在正文。原件无变动，聊天中的三处引用都能打开。确认摘要、回执对应的文件和版本、下载内容均匹配。聊天主动说明文件已保存并按顺序总结三步。未保留首稿正文，无法断定它具体哪句话有误。

该样本耗时 36 秒，主模型 6 次请求，输入 25,553、输出 1,047 个 token。盲评使用 Qwen Plus 2025-07-14，一次请求，输入 989、输出 109 个 token。该样本账本计 ¥0.031043。七个批次的 37 次已知用量请求共计 ¥0.161680，四笔超时各预留 ¥2.161152。本轮新增占用上界为 ¥8.806288。连此前已计入的 ¥4.358546，总占用上界 ¥13.164834。保留未决账本，不得视为最终扣费或直接重发。报告和示例文档仅保存在本机评测目录。

### 离线复核

`b8dab13` 有 137 项定向检查通过。`da63377` 有 147 项通过，235.06 秒。最终实现 `f7f1782` 运行下列 59 项，全部通过，129.27 秒，退出码 0。各组有相同用例。18 个改动的 Python 文件均通过 Ruff 检查、格式检查和 `git diff --check`。未执行全套离线、浏览器全验收或托管路由测试。执行前和运行中保留 C 盘 20 GiB 下限。以下命令使用该工作树既有的本机隔离脚本，不调用外部模型。

```bash
cd ~/worktrees/study-route/agent-planning-fix
D=.superpowers/agent-completion-evidence/aac8b232b-f04
python3 -IB "$D/disk-floor.py" bash --noprofile --norc -ec \
  'source "$1/isolate.sh"; shift; pt "$@"' _ "$D" --tb=short \
  tests/test_draft_repair.py tests/test_workspace_save_as.py \
  tests/test_native_acceptance.py::test_group_delivery_from_activity \
  tests/test_native_acceptance.py::test_group_completion_evidence \
  tests/test_native_acceptance.py::test_missing_independent_append_needs_its_own_approval \
  tests/test_native_acceptance.py::test_quote_then_overwrite_does_not_resend_original \
  tests/test_native_acceptance.py::test_revoking_sibling_after_commit_fences_the_next_request --maxfail=2
```

如需回滚，在干净的本地候选分支执行 `git revert --no-edit f7f1782 da63377 b8dab13 f28f556 0238e46 72fcb15`。无需回退数据库。账本及未决金额独立保留。

## 通用完成判断 · 2026-12-16

**开发候选暂不合入主干。** 当前实现为 `aac8b23`。四个终审反例已修复，复审另发现短引文可能导致误报部分完成。两种真实问法均未到达保存确认。最近一次通过完整离线检查的代码早于这次终审修复，结果按提交拆开记录。

[确认的设计](specs/2026-12-16-agent-completion-design.md)与[执行计划](plans/2026-12-16-agent-completion.md)适用于分支 `codex/agent-planning-fix`。起点 `8c609a87ecc0a4284b735fc886474b3945a4c0d9` 已含计划，产品基线与 `4d99dee` 相同。下列离线检查只用合成数据和固定回复。此前真实模型三文件合并案例没有保留失败草稿，无法确定原始触发原因。下面给出固定回复能证明的行为。

### 从聊天入口看结果

在 `POST /api/projects/{project_id}/runs/activity` 进入实际工作进程，经 `/tool-response` 确认，核对预览、下载字节、历史、模型请求、计费尝试及本地提交次数。`tests/test_native_acceptance.py::test_group_completion_evidence` 使用不自动补齐检查项的原生回复。下表为该组代表性情形，模型请求包含正常的来源核验。

| 情形 | 模型请求 | 无工具补核 | 文件提交 | 聊天结果 |
|---|---:|---:|---:|---|
| 三份齐全，正常自检 | 4 | 0 | 1 | 完成，有原文依据 |
| 缺自检，已保存正文与三份授权原文可逐一核对 | 5 | 1 | 1 | 完成，仍经过来源核验 |
| 补核只确认保存，漏掉解释要求 | 4 | 1 | 1 | 部分完成，保留文件回执 |
| 回执版本错配或仅在自动出处中出现第三条 | 3 | 0 | 1 | 不认领未证实的成果 |
| 仅有回执，没有原文可核 | 2 | 0 | 1 | 不为补证重写文件 |
| 补核后的结论仍无来源支持 | 5 | 1 | 1 | 拒绝无依据的答复 |

### 变更和边界

- **R1 与 R2**　`7c34e56`、`e7a19f1`、`b7faed2`。区分回执未证实、漏报、实际缺项、阅读证据不足。具名删除的当前回执和有效检查可证明整项操作时，缺失的总结由程序给出，3 次模型请求、一次删除。解释、比较和正文要求仍需独立依据。
- **R3**　`926f335`、`ed813af`。复用回答纠正额度和原有发送前检查。仅允许可核对的已声明完整文件阅读、可逐条对照授权原文的单次新建文件进入补核。新文件不因此获得外发权限。丢失执行权、撤权、换版和费用未决均不能触发重放。费用未决时实测阻止新执行者领取，保留挂账。接管与计费见 `test_completion_repair_takeover`。
- **R4**　`646cd80`、`228c784`、`f062e8f`。按原话位置、已用纠正记录和授权内对象区分重复与独立项。仅在需要区分已耗尽读取目标时，沿用同一事务、项目和冻结范围批量匹配文件身份。内部操作信息沿用所属区域区分文件与记忆，不增加公共字段。历史提示按类别和序号显示，减少泄露文件名的风险。原请求授权的第 1 版不含新保存的第 2 版。覆盖新版需要用户明确发起新请求、重新预览并确认。旧确认返回 409，拒绝新预览保留已保存版本。
- **R5**　`391eba8`、`02e5807`、`e8be62d`、`16263ce`。用核验请求最终看到的段落比对同一资料、版本、解析器及用户范围。只读部分、仅目录、摘要、错页、截断和跨版均不能证明全文未提及。明确限定单页时只核该页，无法明确时保守要求全文。是否答到所问和语义反证仍由同一核验判断。见 `tests/test_library_pages.py` 和 `tests/test_chat_support.py`。

### 第一轮发现的回归

第一轮固定提交 `16263ce89b78bae027fb3740e571ad2bc7232811`。两个套件都在 `tests/evaluation/test_bank.py:209` 的同两例失败。正确指出笔记中缺少的定义时应进入核对页，含混的答案应停下待判，两者都错误地转成了提示。独立复现为 2 失败、1 通过。

用户贴了笔记全文，讲义第 7 页正面解释了笔记中少写的内容。核验请求确实看到这两份证据，但“没有给出”触发了针对整份讲义的覆盖检查，把有依据的答复拦下了。修正 `a07a4e3` 仅在本次核验输入有肯定的全文声明、可对应的核对对象与同一词项的正面引句时，允许判断贴文的遗漏。仍须通过逐句核验和权限检查。指向资料的断言、多个对象不清、引句只有编号、错误资料或版本、明确要求完整范围等情况继续要求范围证据。贴文不能证明磁盘原件与它一致。

修正先在隔离副本验证。复审发现跨对象误认、错版、裸编号和分句更换主语的问题，逐项补测后重新审查。转入工作树的四个文件与复审版本的 SHA-256 全部一致。定向运行包含原始 3 例和新增 32 例的 100 项检查，全部通过。未改题库、评分逻辑或原断言。

| 第一轮命令 | 退出码 | 秒 | 结果 |
|---|---:|---:|---|
| 前端预构建 | 0 | 11 | 成功 |
| `make check` | 2 | 5217 | 3,227 通过、2 失败、4 跳过，另有 25 个子测试通过。未进入本命令的前端阶段 |
| `make check-evals` | 2 | 2661 | 1,010 通过、2 失败，后续一致性断言和报告交互未执行 |
| `make e2e` | 0 | 329 | 111 个浏览器用例与 8 条脚本通过 |
| `node tests/e2e/chat_process.mjs` | 0 | 63 | 通过 |
| `node tests/e2e/workflow_integration.mjs` | 0 | 10 | 通过 |
| `git diff --check 59fc9c5 HEAD` | 0 | 0 | 通过 |

### 过期执行权用例

`a07a4e3` 两次全量运行都在 `test_expired_owner_cannot_publish_an_invalid_result_after_slow_validation` 观察到 `failed`。第一次留下的运行记录里，从执行中到失败的时间差只有约 42 毫秒。该用例等待 1.1 秒后就假定租约已经过期，单独重跑原文件的 14 例却都通过。第一次后续评测还遇到了磁盘空间不足，中断部分不计入通过结果。

`e6c573c` 只改 `tests/test_turn_gateway_policy.py`。在真实工作线程暂停校验期间，先从 SQLite 确认同一轮、同一代已发送且租约有效，再把测试内的时间推进到记录的期限之后并放行。仍须得到 `reconciliation_required`、`external_result_unknown`、无正文及未知调用状态。未调整生产逻辑、系统时钟或原终态断言。此法验证过期后的处理，无法验证宿主机的计时可靠性。独立审查通过，定向检查 16 项通过。

| 隔离复跑 | 提交 | 退出码 | 耗时（秒） | 结果 |
|---|---|---:|---:|---|
| 预构建 | `a07a4e3` | 0 | 9 | 成功 |
| `make check` | `a07a4e3` | 2 | 4912 | 3,260 通过、1 项过期前提失败、4 跳过，另有 25 个子测试通过 |
| `make check-evals` | `a07a4e3` | 0 | 2559 | 1,012 通过，含之前两例。另通过 Chromium 一致性对照和报告交互 |
| `make e2e` | `a07a4e3` | 0 | 142 | 前端 18 项、浏览器 111 例与 8 条脚本通过 |
| `node tests/e2e/chat_process.mjs` | `a07a4e3` | 0 | 62 | 通过 |
| `node tests/e2e/workflow_integration.mjs` | `a07a4e3` | 0 | 10 | 通过 |
| `make check` | `e6c573c` | 0 | 4771 | 3,261 通过、4 跳过，另有 25 个子测试通过。静态检查及前端通过 |
| `git diff --check 59fc9c5 HEAD` | 两个提交各一次 | 0 | 0 | 均通过 |

四个跳过项为两个真实模型用例、语音及 Tesseract OCR。各套件有重叠，数字不相加。本机分次日志位于 `.superpowers/agent-completion-evidence/` 下的 `a07a4e361-resume` 和 `e6c573c2e`。

### 独立终审与修复

终审覆盖 `8c609a8..e6c573c` 的 19 个文件，检查普通请求的调用数、权限复用、内容证明、费用和写入恢复。独立审查由代码路径提出四个反例。通过实际聊天 HTTP 入口配合固定模型，修复前首组 8 失败、3 个对照通过。另有独立写入和核验裁剪的回归用例。修复 `aac8b232b236606da35287f7de98b620a3886880` 后，18 项定向回归通过（32.65 秒），7 个改动文件的 Ruff 检查和格式检查通过。

| 原反例 | 复审核对到的行为 |
|---|---|
| 模型自评完整，第三份原文只在附录 | 普通答复、格式纠正和恢复共用交付检查。保留一次创建，只报告部分完成 |
| 用户选定章节，补核时丢失选择 | 同一修订内保留获准的问题、选项和实际回答。核验输入裁掉必要信息时停止 |
| 只读首页，便声称整份文档没提供某项信息 | 对明确的中英文遗漏说法检查覆盖范围，保留原文本身明确否定的引用 |
| 写好 A，B 从未尝试却被当作回执异常 | 仅在已证实未尝试、授权仍有效且可继续时为 B 单独预览。A 不重写 |

**复审仍有一项重要问题。** `activities/chat_turn.py` 的 `_copied_body` 把正文以另一条引文开头视为错序。例如引文依次为“复习图的遍历”“复习图”“复习堆”，改写后的“复习图遍历[1]、图[2]和堆[3]。”碰巧以第二条短引文开头。正常答复可能因此提前返回部分完成。该反例来自静态复审，未单独跑过。后续需区分能确定的整句错序与普通前缀重合，保留缺篇和确有错序的反例。

本次另行在同一干净提交选取两个关键用例复跑，2 通过，耗时 8.15 秒。完整保存且缺自评时，补核后可交付。正文缺项但自评完整时不报成功。两项也在上述 18 项内。修复后未重跑整套离线验收、浏览器或接管矩阵。

### 小范围产品实测

实测与 Git 整理分开记录，未改题库和评分。使用 F04 三份合成工作区文件和两种问法，直连关闭思考的 DeepSeek Flash。原题中模型收到三份原文，随后出现 `model_output_invalid`，未生成写入预览。未记录原始模型草稿，具体触发字段未知。改写首试在第一步中断，独立补样列出文件后建连超时。三次都没有创建回执，也没有错误报告创建成功的聊天正文。原件未变，未触发独立盲评。无法由此验证保存后的聊天报告。未验证托管路由，未接入真实用户资料。脱敏观察、费用记录和驱动仅留本机。

### 本机快速复跑

以下两项仅需合成数据。先确认工作树干净，开始前和运行中检查 C 盘，低于 20 GiB 停止。测试环境使用原工作树内留存的独立隔离脚本。运行目录名称指向该次验收记录，脚本未纳入 Git。

```bash
cd ~/worktrees/study-route/agent-planning-fix
set -eu
git status -sb
git rev-parse HEAD
test -z "$(git status --porcelain)"
test "$(df --output=avail -B1 /mnt/c | tail -1)" -ge 21474836480
D=.superpowers/agent-completion-evidence/aac8b232b-f04
python3 -IB "$D/disk-floor.py" bash --noprofile --norc -ec 'source "$1/isolate.sh"; shift; pt "$@"' _ "$D" \
   'tests/test_native_acceptance.py::test_group_completion_evidence[review_missing-True-None-review_missing-5]' \
   'tests/test_native_acceptance.py::test_group_completion_evidence[reviewed_footer-False-partial-review_missing-3]'
git diff --check 8c609a8 HEAD
```

### 实施取舍与剩余边界

- 本地按计划生成分项审查材料，完整差异从已记录的起始提交计算。只改复现出缺口的路径，测试断言按客户端实际结构落地。先逐项测试，再串行全量验收。这一顺序可能使跨模块回归较晚暴露。
- 仅对有授权、可独立核对的已读或新建文件补核。改写或重排的内容可能仍需要人工核实。写后新版不自动获得旧版授权，会多一次请求和确认。
- 在已有授权范围内匹配文件身份，内部用所属区域区分文件和记忆。同名或同一操作若错误归属，可能多试一次或漏掉独立任务。历史缺项按类型和序号显示，减少泄露标题的风险，具体性有所损失。
- 只在明确限定单页时缩小核查范围。贴文对照仅处理有明确依据的文本。部分隐式指代、无标题的从属部分或纯数字说明可能保守地被拒绝。

### 分项审查留待观察

1. 具名删除且额外要求解释的反例已有单元测试。可在实际聊天入口补同一反例。
2. 纠正额度已在上一段耗尽、本段没有对应子检查点的组合还可单独补测。
3. 正文与引文同时改序时，用户指定的顺序是否满足仍可能依赖模型判断。
4. 拒绝一项操作后，说明可能没有同时列全其他未完成要求。
5. 某些单页问法（例如“第 1 页提到车次了吗？”）可能按全文核查。
6. 英文同句并列年份可能被视为并列页码，从而要求全文。
7. 贴文对照遇单字主语切换可能漏识别，在后续分句重复同一主语可能触发更严格的范围核查。

### 需要全量验收时的复跑与回退

下列命令依赖本机原工作树的 Python、前端和浏览器环境。运行脚本位于本机 Git 忽略目录，仓库内的[执行计划](plans/2026-12-16-agent-completion.md)也列出了逐条命令。每次另建空目录保存报告，不覆盖旧结果。仅在命令运行期间检查 C 盘余量，无法确认或低于 20 GiB 时停止。启动前确认本机隔离脚本仍使用临时数据和固定模型。

```bash
cd ~/worktrees/study-route/agent-planning-fix
set -eu
git status -sb
git rev-parse HEAD
E=.superpowers/agent-completion-evidence
RUNNER="$E/a07a4e361-resume/offline-gates.sh"
OUT=$(mktemp -d "$E/repeat-XXXXXXXX")
python3 -IB "$E/aac8b232b-f04/disk-floor.py" bash "$RUNNER" "$(git rev-parse HEAD)" "$OUT" || {
    if test -r "$OUT/results.tsv"; then cat "$OUT/results.tsv"; fi
    exit 1
}
cat "$OUT/results.tsv"
git diff --check 8c609a8 HEAD
git status -sb
```

回退时先停止向候选程序提交新任务，保留现有数据库、操作回执和费用记录。从 `8c609a8` 另取干净副本恢复原程序，不清理当前工作树，不重放结果未知的写入或计费。尚未完成的对账沿用原流程。本轮没有数据库迁移。

## 上一轮交接 · 2026-12-15

**`4d99dee` 的六项离线验收均通过。真实模型仍有未交付任务。** 八题复测中，七道可判，三道首试通过。单独复测三文件合并时，写入成功，聊天仍仅报告部分完成。

[设计](specs/2026-12-15-agent-delivery-p0-design.md)的三处中断按[实施计划](plans/2026-12-15-agent-delivery-p0.md)处理。本地分支为 `codex/agent-planning-fix`，本轮产品起点为 `1b647cfd890ffb9a96b450be97d11e41bcb2f0b8`，最后一次真实调用使用 `f01fa82cb723831b911e0f7342fedbe74d3de1d7`。后续外部工具额度回归修复只做了离线验证。没有推送、合并或部署。

### 最终离线验收

产品提交 `4d99dee826d03ae7c1f5f49ba2dd0302cd246709`。六项串行执行，起止提交相同，工作树干净。各阶段使用隔离数据、固定模型与本机回环服务。所有命令退出码均为 0。

| 命令 | 退出码 | 秒 | 实际结果 |
|---|---:|---:|---|
| `make check` | 0 | 6271 | Python 3,083 通过、0 失败、4 跳过，另有 25 个子测试通过。Ruff、接口检查、ESLint、前端单元测试 18 项、类型检查和构建通过 |
| `make check-evals` | 0 | 2445 | 1012 通过，含 A03、D01、F01、H02 的 Chromium 一致性对照。离线报告交互没有意外请求 |
| `make e2e` | 0 | 264 | 前端单元 18 项、Playwright 111 项及 Makefile 的 8 条附加脚本均通过 |
| `node tests/e2e/chat_process.mjs` | 0 | 57 | 核验失败后来源可复核，刷新、撤权隐藏和换版保护通过 |
| `node tests/e2e/workflow_integration.mjs` | 0 | 9 | 资料更新、帮助归属、任务交错、只重试失败主题和教学历史通过 |
| `git diff --check d779fb5 HEAD` | 0 | 0 | 无输出 |

跳过的 4 项为 `tests/test_agent.py:305` 的真实判读和 `:383` 的真实 PDF 缺依据对照、`tests/test_learning_media.py:92` 的本机语音及 `tests/test_scan_engine.py:38` 的 Tesseract OCR。前两项未启用，两套本机引擎在此环境不可用。真实模型专项单独列出。

### 三个故障与代码复核

1. **多项提议**。合法的单项和多项共用校验，依次核对授权、版本和余额。只向下一个请求提供可信结果，遇到待确认写入先停下。无法配对的消息不再作为工具历史发送。使用实际活动接口验证同组读三文件、登记再查目录、混合权限和接管。详见下文 R1 至 R5。
2. **拒绝后继续**。对可修问题分别给一次机会。由实际已发送并结算的输入决定是否消耗机会。已完成项不重复。补测失去执行权、尚未发送、发送未知、同组调换次序、不同页和仅有文件尾部的情形。查到别的文件或资料的另一页不能证明目标已读。发送事务内再次核对相关版次。外部工具额度用尽后的重复提议只在授权仍有效、当前请求仍有对应观察结果时提示额度限制。再次重复会停止，不重发原参数或增加外部调用。
3. **回答与回执分开**。区分提议、参数、回答格式、来源检查和核验。无效回答不展示，允许访问的出处和已经生效的操作独立复核。校验有序列表时忽略格式编号，保留原文、偏移、数量和否定检查。评测区分文件正文和空段落列表，不改变题目、评分或通过标准。

整分支审查覆盖到 `9cbfc14`，提出 5 个重要问题和 2 项细节。第一轮修订到 `0cc778b`，复查发现组合条件仍有遗漏。随后在 `663fd13` 至 `d36bdd1` 修复已结算反馈、同组读取和精确页回执。实测后在 `b340302` 至 `f01fa82` 调整列表核验、评测观察、引用示例和版次复核。全量检查还复现了 `0383e3b` 引入的额度回归，`4d99dee` 修复并增加改参、混合渠道、接管和单次授权对照。最后一段改动经过针对性复核，没有再做一轮整分支独立终审。

### 真实请求和已知限制

使用隔离合成资料、固定网页和普通聊天的 `POST /api/projects/{project_id}/runs/activity`。由 WSL Ubuntu 直连官方接口，主测和对照均使用关闭思考的 `deepseek-flash`，需要独立判读时使用 `qwen-plus-2025-07-14`。本次未验证云端托管路由、思考模式、真实搜索或用户资料。私有测试副本调整计费预留和发送前建连，末次仅增加校验阶段观察。未向仓库提交凭据、付费回执或真实请求内容。

- `d36bdd1` 分三批开始十道题，H01 和 B03 各有一次建连超时，未取得用量回执。原批次已冻结，未重发。不能把超时当作零消耗。F01 的模拟用户没有匹配的澄清分支，记无效。
- `36ba81f` 八题、十二次主测。七道可判首试中 A05、B06、F02 独立通过，B04 得到一次提示后交付。F01 三次无效，B01、C05、F04 均未交付。保留原判。旧云端同七题也是三题首试通过，样本、路由及重复次数有限，不能据此外推整体成功率。未重跑 40 题。
- `f01fa82` 只测 F04。主测收到三段正确文件正文，确认后只创建一份结果，回执与下载摘要相符。正文的来源清单和系统出处重复。聊天返回部分完成，整题仍判失败。对照因一项未标出处且无法唯一归属而拒绝保存。无失败草稿，不能据此判断先前每次失败的原因。首选排查完成条件、模拟用户澄清和读页定位，保持原有授权、回执和评分要求。

### 中间版本与失败复现

下表每格按“退出码 / 秒数”记录。各版本在独立工作树运行，单个版本内按列顺序串行。计时取自各命令的墙钟记录，可能受本机时钟调整影响。检查项目相互覆盖，数量不能相加。

| 版本 | 检查 | 评测 | 浏览器 | 聊天 | 工作流 | 差异 | Python 通过 / 失败 / 跳过 | 评测通过 |
|---|---|---|---|---|---|---|---|---|
| `0cc778b` | 2 / 5085 | 0 / 3474 | 0 / 298 | 0 / 63 | 0 / 11 | 0 / 0 | 3010 / 1 / 4 | 1010 |
| `d36bdd1` | 2 / 5691 | 0 / 3458 | 0 / 292 | 0 / 63 | 0 / 11 | 0 / 0 | 3031 / 1 / 10 | 1010 |
| `36ba81f` | 2 / 6413 | 0 / 3152 | 0 / 270 | 0 / 60 | 0 / 9 | 0 / 0 | 3056 / 2 / 4 | 1012 |
| `f01fa82` | 2 / 6499 | 0 / 2904 | 0 / 264 | 0 / 57 | 0 / 10 | 0 / 0 | 3078 / 1 / 4 | 1012 |

四个中间版本的 `make check` 均在 Python 阶段失败，另有 25 个子测试通过。其余五条检查均完成并通过，包含 4 道 Chromium 一致性对照、前端单元测试 18 项、Playwright 111 项和 8 条附加脚本。各版本都在 `tests/test_tool_sequence.py::test_repeated_external_after_last_start_keeps_result` 复现了重复外部请求使整轮中止的问题。原测试没有修改。新旧参数、不同工具额度、混合拒绝、权限失效、工作进程接管均已核对。最终改动定向 53 项通过。

`d36bdd1` 多跳过了 6 项，原因是当时没有构建前端，随后 `make check-evals` 先构建再运行。之后各版在 `make check` 前已构建前端。

`36ba81f` 首个失败为 `tests/test_learning_paths.py::test_quantitative_mastery_counts_distinct_cards_and_keeps_each_retake[procedure]`。最后一次答错后，进度仍显示已掌握。隔离库中第 6 次提交的时间早于第 3 次，按提交时间降序选择时，较早的正确答案排在前面。同一提交在新测试库复跑两项均通过，最终版本全量也通过。该路径和对应测试与产品起点一致。本次未处理时钟回拨时的排序风险。

### 重跑与回退

本机汇总位于 `.superpowers/agent-delivery-p0-evidence-2026-12-15/offline-4d99dee/`。最终运行目录为 `run.26i2C8cf`，包含六项日志和各命令起止 SHA。四个中间版本按表格顺序对应 `run.KxvXZZMu`、`run.aegoCwxX`、`run.2jiDHgil`、`run.AOsk9Pln`。

在本机专用工作树 `~/worktrees/study-route/agent-planning-fix` 使用已有离线脚本。下列命令假设前端产物和依赖已齐全。缺少前端产物时，在同一隔离环境先运行 `(cd web && npm run build)`，避免静态入口和一致性检查跳过。每一项从独立临时 HOME 和合成数据目录启动。六项结果保存在被 Git 忽略的目录中。

```bash
env -i HOME="$HOME" PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 \
  bash --noprofile --norc .superpowers/agent-delivery-p0-evidence-2026-12-15/suite.sh
```

回退前停止新任务，保留当前库快照、动作回执、未决确认和费用记录。在隔离副本使用 `1b647cf` 和该版本匹配的快照验证。不要用旧程序重放新提议、重新提交已确认写入或覆盖当前数据。

## T09 首次交接 · 2026-12-15

以下为整分支审查前的记录。当时两次运行合计通过六项离线检查，待审查后再做真实复测。此处结果只对应该阶段。最新代码、真实结果和剩余问题见文首。

产品起点 `1b647cf`，设计 `d779fb5`，[实施计划](plans/2026-12-15-agent-delivery-p0.md) `ad69633`。T09 从 `0e72c48` 开始，新增验收提交 `3ff55035183a0ae0ede6774abf05410bfb46888c`。以下简写为 `3ff5503` 和 `5777d0e`。

### 离线验收结果

在 WSL Ubuntu 专用工作树 `~/worktrees/study-route/agent-planning-fix` 上，首轮六条命令依表中顺序串行运行，随后只复跑失败的 `make check`。两个提交之间仅 `tests/test_chat_turn_policy.py` 有变化。产品、评测、前端和浏览器验收脚本完全相同。各行提交在运行前后保持不变，耗时取自 `summary.tsv` 的墙钟秒数。覆盖范围重叠，计数不相加。

| 命令 | 提交 | 退出码 | 秒 | 结果 |
|---|---|---:|---:|---|
| `make check` 首轮 | `3ff5503` | 2 | 4203 | Python 2983 通过、3 失败、4 跳过，另有 25 个子测试通过。止于 Python 阶段 |
| `make check-evals` | `3ff5503` | 0 | 2756 | 999 通过，含 Chromium 的 A03、D01、F01、H02 一致性对照。离线报告交互无意外请求 |
| `make e2e` | `3ff5503` | 0 | 298 | 前端单元 18 项、Playwright 111 项、Makefile 的 8 条附加脚本全部通过 |
| `node tests/e2e/chat_process.mjs` | `3ff5503` | 0 | 63 | 通过。含核验耗尽、原文预览、刷新、撤权重启和同名换版 |
| `node tests/e2e/workflow_integration.mjs` | `3ff5503` | 0 | 10 | 通过。涵盖资料更新、帮助归属、交错任务、仅重试失败主题及教学历史 |
| `git diff --check d779fb5 HEAD` | `3ff5503` | 0 | 0 | 无输出。在 `5777d0e` 再核对也无输出 |
| `make check` 完整复跑 | `5777d0e` | 0 | 4547 | Python 2986 通过、0 失败、4 跳过，另有 25 个子测试通过。Ruff、前端接口核对、ESLint、18 项单元测试、类型检查和构建通过 |

**首轮失败原因。** `tests/test_chat_turn_policy.py` 的 `test_invalid_review_cannot_publish_a_source_claim[checks0/1/2]` 分别返回越界序号、重复断言和空检查。三例都在等待旧的 `failed` 状态时超时。实际结果是 `completed`，原因 `unverified_evidence`，回答仅显示“回答未能通过核验，暂不展示结论。”逐项核对合成库账本后，`5777d0e` 保留三种异常输入，用与原文不同的草稿检查泄露，并核对检索只执行一次、核验仅纠正一次、两次核验的证据与编号不变、四次模型请求共计 72 个模拟 token。这三例单独复跑通过，所在文件全部 29 例也通过，随后完整复跑也通过。

两次均跳过四项，分别为 `tests/test_agent.py:305` 真实模型判读、`:383` 真实 PDF 缺依据对照、`tests/test_learning_media.py:92` 本机语音引擎和 `tests/test_scan_engine.py:38` Tesseract OCR。测试未启用真实模型，后两项所需引擎在此环境不可用。

### 设计第 6 节与 R1–R5 复核

`python -m pytest -q tests/test_native_acceptance.py` 定向 41 项通过。新用例从 `POST /api/projects/{project_id}/runs/activity` 进入实际工作进程。浏览器用构建后的前端访问本机 API，展开查证过程后等待当前授权重新核对完成，再检查标题和链接。

| 场景 | 观察结果 |
|---|---|
| F04 类三文件合并，R1 | 一次决定包含 A、B、C 三个不同 ID 和三个执行位置，下一请求的三个结果依次匹配文件 ID 与原文。确认前无写入回执。确认后重启，聊天回执、下载和磁盘文件一致，包含“复习图”“复习树”“复习堆”，只写一次。中项漏版本时读取顺序为 A、C、B，仅补中项 |
| F01 类混合提议和 B04 类读页，R2 | 登记目标后重新核对后项。依赖尚未取得的结果时推迟写入，目录返回标识后再指定页码。起初禁网时本地目录仍可查，网页请求为零。请求中撤权阻止后续外发，私有线索不能充当公开搜索词 |
| 协议与纠正，R4 | 重复 ID 的坏提议整组零执行，可纠正时从合法新提议继续。截断、未知工具和伪造历史不能触发错误操作。两项缺字段一次反馈，改 ID、换顺序或换报错不能再领机会。发送前取消、确认未发和发送状态未知分别核对用量和是否允许继续 |
| 中断与恢复，R3 | 部分读取后、等待确认中、已提交写入但未发回执时分别中断。重开后旧卡不能重复批准，不重复写入，不续发半组。另测取消、换版、撤权、接收方变化、额度不足和结果未知 |
| B03、B06、B01 后续及 C05 类回答，R5 | 回答格式与核验缺项独立纠正，有效否定不重试，部分支持仅保留有依据的主张，发布撤权时隐藏失效内容。浏览器直读后先空检查、再引用越界，草稿不显示。刷新前后均能打开原版本和同一段落。关闭选库并重启后，历史、活动和页面都无旧标题或引文，旧地址返回 404。同名换版不拿新版替代，独立已生效写入仍按当前权限核对 |
| 正常对照与评测 | 单工具、纯聊天、关闭资料库、临时附件、导入续聊和阅读选段均通过。旧会话可读，丢失回执刷新不重复提交。评测按实际请求、子项和回执核查配对，拒绝漏配、错配、伪造及重复回执，不把核验失败算作已交付回答 |

### 证据、限制和回退

本机私有目录 `.superpowers/agent-delivery-p0-evidence-2026-12-15/` 中，`run.yyXxM5fA/` 为首轮，`run.6ZlhfCe8/` 为复跑。各自保留 `head`、`summary.tsv`、`stages.tsv`、命令日志、`status` 和 `exit`。两次运行结束时工作树均干净。完整复跑可在专用工作树根目录执行以下命令，每条检查均重新载入 `.superpowers/agent-core-evidence-2026-12-14/t17/offline.sh`，使用独立临时 HOME 和数据目录。

```bash
env -i HOME="$HOME" PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 \
  bash --noprofile --norc .superpowers/agent-delivery-p0-evidence-2026-12-15/suite.sh
```

原标准测评 37 道可判题中首试通过 10 道，保留原判。旧 B03、B06、B01 后续回合和 C05 缺少足够的阶段记录，具体原因仍未定位。离线模拟可复现多类故障，无法推断这些旧题的实际原因、全套通过率或费用。思考模式开关和工具消息配对只在模拟 HTTP 中核对，未验证真实供应商或托管路由。

**回退 P0 修复时**先停止接收新任务，保留候选库快照、调用及写入回执、未决确认和费用记录。在独立副本中使用产品起点 `1b647cf` 及与该版本匹配的旧快照核对。旧程序不得重放新的多项提议，不覆盖当前工作树或真实库。以下 T17 历史记录中的回退点仅适用于对应旧阶段。

## 此前的 T17 交接 · 2026-12-14

本地分支 `codex/agent-planning-fix` 已切换普通聊天执行入口。**T17 交接后的全量离线验收已在 `359b8ff` 通过。随后整分支审查发现五项问题，本轮集中修复并做针对性回归。** 该阶段尚未复跑全量验收，后续结果见文首。所有演练只用了隔离副本、合成内容、固定模型、模拟 HTTP 和本机回环地址。未操作用户数据库，未调用付费服务，未推送、合并或部署。

| 节点 | Git 对象 |
|---|---|
| [设计](specs/2026-12-14-agent-core-design.md) | `5981b921e50e812487e730b43453eab60af12e43` |
| [实施计划](plans/2026-12-14-agent-core.md)及协议 3 回退起点 | `9a6df064d4e42da513fb7293d61a1340449bf64b` |
| T16 验收后、T17 起点 | `1b341d47003ecc5f8be500399003ff3685530a04` |
| T17 默认切换与兼容读回 | `9a5361cccfee66b98742715b3bcd4aa99ec7488a` |
| T17 排队修复、入口与回归测试 | `36f3b45b8c4030bf62770e8adafd66d6ad92fa8c` |
| T17 最后一次产品代码修改、此前启动检查的版本 | `dce9f2aeb572c85f0d6446661cff3ec629eb8d8b` |
| 只调整测试后的候选 | `9d0485e6459ff4c885d3d58ba9d0487c64820054` |
| 该候选代码树 | `e94be8660944fe132fba625d7e603e29d914a08f` |

用 `git diff --stat 1b341d4..9d0485e` 查看 T17 的改动。下文先列阶段测试及回退证据，最后列本轮结果与完整复跑命令。

## 终审后的集中修复

修复基线为 `359b8ff29dc66d3fa58f5af0e4c29c30f83b9552`。该基线在超时修复后通过下文六条命令，Python 主套件 2,727 通过、10 跳过，评测套件 975 通过，Playwright 104 通过。两条独立的聊天和工作流脚本也已通过。以下修复发生在该次验收之后。

| 入口 | 修复后行为 |
|---|---|
| 文件写入 | 同一任务、同一目标修订下，拒绝覆盖后，自动续段也不能改名新建。修改目标后要重新确认该操作。 |
| 资料库目录 | 只检查本任务选中的库，核对授权代次、成员和已展示的版本。未选库不进入发送范围。 |
| 暂停后继续 | 在授权、成员和接收方不变时，资料换版会开新回合并沿用任务余额。保留仍有效的输入和写入回执，清除旧对话引文。三份资料的用例验证了仅重查 C、引用新版段落、A 和 B 可复用、文件只写一次。 |
| 模型切换 | 普通聊天可用纯文本模型。需要工具的任务等待换模型，用户确认授权后继续原任务。 |
| 网页检索 | 查空和已知服务故障在任务列表显示部分完成并保留原因，不生成已完成的答案入口。 |
| 未获授权的排队请求 | 回归中发现提交与后台首次检查之间存在版本竞争。现在入队时即记录已知的授权阻塞，取消请求仍须通过版本核对。 |

本轮在隔离数据目录和仅回环网络中复验。三组 Python 测试有重叠，按执行批次记录。第二组首次执行有 204 通过、1 失败，定位到上表最后一项，修复后新增启动前用例并整组复跑。第三组覆盖最后补充的修改目标后重新审批逻辑。

- 任务接口、Agent 循环、入口切换、原生工具、网页与输入依赖共 154 通过。
- 任务额度、命令、交接、队列、读写权限、写入与资料库流程共 206 通过。
- 最后针对任务接口、模型切换、网页、拒绝写入和授权阻塞复查，94 通过。
- 前端类型与 ESLint 检查通过，单元测试 18 通过，任务和工具进度浏览器测试 47 通过。Ruff 检查、格式检查和 Git 差异检查通过。
- 重新运行五个原始复现脚本。单份资料脚本的固定回答没有引文，恢复后按预期标为未核实。带引文的三份资料用例独立验证了成功交付。

从本轮候选回到验收基线，可在干净的短期分支上执行 `git revert` 撤销本轮集中修复提交。未修改数据库结构。完整复跑命令见文末。

## 交接后复跑与超时修复

`93079a3` 上六条命令串行执行。原两项 `test_study_fences` 已确认通过。`make check` 为 2,730 通过、4 跳过、1 失败，`make check-evals` 为 972 通过、1 失败，均退出 2。两次均在 `test_deadline_applies_before_next_send_even_when_driver_is_delayed` 失败。其余四条命令退出 0。日志见私有证据目录下的 `rerun-93079a3-7E2WJ9/`。

两份合成账本显示规划分别用时 2,111 和 2,140 毫秒，超出 2 秒上限后又发出三次模拟请求。单独执行原用例时未复现。通过在提交后模拟系统时钟回拨，修复前重现了该现象。原始记录没有直接捕获系统校时事件，无法据此确定当时的系统行为。

新工作流提交保留绝对截止时间，并记录同一主机的单调时钟截止点。进度查询、重试、工作进程和取得写锁后的最终发送检查均以先到的时间为准。旧记录继续使用已有的绝对截止时间。此次只修改离线评测和对应测试，没有改变产品 Agent 循环。

在隔离环境执行下列命令，分别通过 127 项和 8 项，范围有重叠。两个时钟场景均只发送一次规划请求。最后发送前超时会释放预算预留。修改文件的 Ruff 检查、格式检查和 Git 差异检查通过。当时尚未重跑整套验收，后续完成的整套结果见上文。

```bash
python -m pytest -q -rs --tb=short tests/evaluation/test_{workflow,transport,journal,sandbox}.py
STUDYROUTE_REQUIRE_BROWSER=1 python -m pytest -v --tb=short tests/evaluation/test_workflow.py::test_deadline_applies_before_next_send_even_when_driver_is_delayed tests/evaluation/test_transport.py::test_expiry_while_claiming_budget_never_sends_or_keeps_hold tests/evaluation/test_recovery.py::test_resume_deadline_preserves_original_result tests/evaluation/test_recovery.py::test_simulator_cannot_dispatch_after_the_chat_deadline
```

## 入口与边界

- 普通聊天沿用 `POST /api/projects/{project_id}/runs/activity` 和原请求号回执。应用默认装配、CLI 与评测共用 `agent/loop.py`。引擎 2，工具协议 4，单步至多一个原生调用。未登记原生兼容性的接收方只进行文字问答，正文里的动作 JSON 不执行。保留独立的引文核验、评委和专项结构化输出。
- 任务队列维护目标修订、暂停、恢复、确认和总额。默认 8 次模型调用、2 次本地搜索、4 次外部调用、12 次工具行动。阶段及回合输出上限分别为 8,000 和 48,000 token。重开不重置用量。操作已生效、用户能看到结果和模型可再次使用输入分别校验。
- 旧协议标记由服务端按同一接收方计算，只用于本地历史读取。接收方变化或撤权后重开不会恢复旧许可。恢复前核对决定顺序、调用编号、实际动作和效果。旧等待卡不再执行。项目无可用接收方时不给出无法生效的继续入口，接收方恢复后仍需确认任务范围。
- 图页模型发送时在同一事务登记材料版本、读取槽位和上游决定。图像、原生思考正文及工具输入正文不进追踪详情。旧追踪详情继续受原输入证明、过期和撤权校验。已有原题只返回继续入口，聊天澄清不提交答案。
- 旧解析器及协议选择开关检索无命中。`use_tool` 保留为原生调用的显示或诊断分类、历史回执，以及拒绝旧文本动作的测试样本。未保留旧模型动作发包分支。
- T16 的 SQL 对照只覆盖相同目录执行器的两种注册方式。另有共享祖先读取、版本变化及撤权测试。跨任务继承了旧引文时，后续获准覆盖或删除可能使前一任务的历史依赖失效。此时停止外发并显示已生效事实，旧任务中的下载链接可能不可用。不可据此重做文件操作。

## 早期分组验收记录

WSL Ubuntu，Python 3.12.3、SQLite 3.45.1、pytest 9.2.0、Ruff 0.17.6、Node 22.14.0、npm 10.9.2、Playwright 1.65.1 和本地 Chromium 1255。以下路径相对工作树根目录。私有演练证据保存在 `.superpowers/agent-core-evidence-2026-12-14/`，未进入 Git。表内各组有重叠，不相加。

| 验证 | 结果与退出码 |
|---|---|
| 默认、CLI 和旧记录 `test_agent_cutover`、`test_chat_legacy_context` | 9 通过，0 |
| 上述两组加 `test_native_protocol`、`test_native_gateway`、`test_trace_calls` | 73 通过，0 |
| `test_tool_sequence`、`test_agent_cutover`、`test_native_acceptance`、`e2e/test_migration_workflows` | 56 通过，0 |
| 视觉、预算、输入及核心接收用例 | 85 通过，0 |
| 聊天、活动、阅读工具、推理配置及相关入口 | 208 通过，0 |
| 真实请求、临时 CLI、网页、追踪与学习交接 | 首轮 240 通过，1 项禁用项目的继续入口失败，退出 1。修复及回归见下行 |
| 排队与明确再授权、原活动和 CLI、网页与混合来源 | `test_no_egress_when_model_project_disabled` 修复后连续 4 次通过，相关回归 140 通过，0 |
| 原生诊断、评分异常与重新授权 | 41 通过，0 |
| `STUDYROUTE_REQUIRE_BROWSER=1` 下计量与实际页面对照 | 13 通过，0 |
| T16 任务、账本和交付矩阵 | 236 通过，1 失败，退出 1 |
| 现有构建上的预验 | `chat_process`、`chat_web_workflow`、`run_browser --learning-submit-retry` 和 `workflow_integration` 通过。`general_tools` 失败，整组退出 1 |
| Ruff 检查及格式、`node web/scripts/check-api.mjs`、`git diff --check 5981b92` | 通过，0 |

首个真实服务配置为官方直连 `https://api.deepseek.com/v1`、`deepseek-flash`、`native-v1` 的离线契约。`test_deepseek_reasoning_stays_in_matching_exchange` 通过模拟 HTTP 核对适用的 `reasoning_content`、工具调用 ID 与结果，对关闭思考显式断言 `thinking.type=disabled`。`test_rebuild_from_authorized_facts` 与 `test_rejected_multi_call_cannot_be_replayed` 覆盖范围改变和拒绝多调用。未对官方或托管路由做在线可用性、计费或模型质量验证。

## 分组复跑和回退

在原 WSL 工作树根目录的 Bash 里复跑。下列命令使用现有本地依赖、回环测试和临时 HOME。私有目录 `t17/` 保存上述阶段代码及变更清单、红灯记录、分组日志与隔离配置。`preview-9a5361c/` 是真实浏览器的阶段预验结果。

```bash
(
  set -eu
  e=.superpowers/agent-core-evidence-2026-12-14
  . "$e/t17/offline.sh"
  python -m pytest -q tests/test_agent_cutover.py tests/test_chat_legacy_context.py
  python -m pytest -q tests/test_{library_revocation,source_library_workflow,task_api,task_commands,task_queue,public_search,mixed_evidence}.py
  python -m pytest -q tests/test_native_acceptance.py tests/e2e/test_migration_workflows.py
  python -m pytest -q tests/evaluation/test_native_diagnosis.py tests/evaluation/test_grading.py::test_invalid_scores_are_pending_without_retries tests/evaluation/test_dialogue.py::test_real_permission_revocation_reopen_and_stale_command
  STUDYROUTE_REQUIRE_BROWSER=1 python -m pytest -q tests/evaluation/{test_metered,test_parity}.py
  bash "$e/rollback/new.sh" dry
  bash "$e/rollback/old.sh" restore
)
```

`rollback/` 单独保存旧代码与锁文件、配置、原件、索引、权限、数据库和清单。`old-src/` 来自 `9a6df06`，运行前后均核对 `code.sha256`。演练先停止旧副本收发，按文件复制封存只读 `pre/`，在新可写副本启动协议 4，演练一次显式写入，再封存 `post/`。检查了 SHA-256、SQLite 完整性及外键、下载字节与调用回执。旧版没有 `workspace_file_commits` 表，按实际写入意图及文件核对。

| 清点 | 回合 | 调用 | 效果 | 写入意图 | 文件 | 已索引段落 |
|---|---:|---:|---:|---:|---:|---:|
| 切换前 | 4 | 7 | 2 | 1 | 2 | 1 |
| 切换后 | 5 | 10 | 3 | 2 | 3 | 1 |
| 独立还原 | 4 | 7 | 2 | 1 | 2 | 1 |

1. 启动后至明确新请求前，模型发送为零，原有 7 条调用未改变。旧完成答复可读，旧等待卡只可取消，批准返回 409，结果未知项保留待核对，已提交未答复项显示已有效果。
2. 首次封存的新增效果为 `f37d47bb242a426f8e4753f9bdcd2ee3`，对应合成文件 `切换后.md` 第 1 版。摘要及旧、新清单见 `rollback/{pre,post}-inventory.json`。每次干跑使用新副本及新编号，不修改封存版本。
3. 模拟停止后，旧程序只打开 `pre/` 的全新副本，暂停派发，逐条复核完成、等待、结果未知和写入已提交四种状态。恢复后零重播，两份封存摘要均未变。见 `rollback/proof.log` 与 `t17/rollback-dry.log`。复跑退出 0。
4. 若出现重复写入、权限越界、额度绕过、成果无法核实或历史无法查看，先停接新任务并保存切换后完整数据和账本。按上述顺序核对独立恢复副本。把仅存在于新版的每个效果与产物逐项人工核对。禁止旧程序写入新版库、覆盖新产物或自动重放。真实切换需另行安排，合成快照不能作为真实数据备份。

## T17 收尾与复验

- `3febf42`、`f76c64d` 完成剩余测试的迁移。目录筛选退出后逐项核对仍获授权的条目、已撤权的条目和实际版本。浏览器分开核对已交付的本地网页快照、失效文件下载和撤销接收方权限后重开。
- `6cffe9f` 纠正教学场景的固定模型脚本。未指定段落时先通过聊天工具检索，再根据返回的段落作答。
- `dce9f2a` 修复历史读取。缺少或损坏工具授权记录时，协议 3、4 的回合不能借用旧版读取方式。会话、活动和回合详情隐藏对应正文、路径和引用。真实旧记录继续可读。先复现 3 项失败，修复后核心 36 项和相邻 94 项通过，独立复审通过。
- 计划列出的五个文件已由前序任务完成。模型消息与网关分别在 `1a7846e` 和 `d89937a`，任务 API 测试在 `7d60248`，浏览器评测对照在 `1b341d4`，生成类型在 `63b580e`。T17 没有再次修改这些文件。
- T02 另以 `test_official_reasoning_is_only_in_the_ephemeral_pair` 核对原生循环中的临时配对。与上面的网关三组用例合计 12 项通过。直连的模拟结果不能推断托管服务兼容。

### 暂停前已启动的检查

以下各组在干净提交 `dce9f2a` 上运行，测试范围重叠。命令退出码以各自日志为准。原始记录在上述私有证据目录下。

| 入口 | 结果 | 退出码 |
|---|---|---:|
| `test_agent_cutover` 与 `test_chat_legacy_context` | 9 项通过 | 0 |
| T16 任务、预算、输入、回执与成果 | 238 项通过 | 0 |
| `workflow_integration.mjs` | 资料更新、帮助归属、交错任务、只重试失败主题、教学流程均通过 | 0 |
| 固定题子集 | 16 题通过，20 个回合均有可见答复和回执，65 次模拟模型请求 | 0 |
| `make check-evals` | 973 项通过，含 A03、D01、F01、H02 的 Chromium 对照，离线报告交互通过 | 0 |
| `make e2e && node tests/e2e/chat_process.mjs` | 前端单测 18 项、Playwright 104 项、附加浏览器场景与进程恢复脚本均通过 | 0 |
| `make check` | 2,729 项通过，4 项跳过，2 项失败，另有 25 个子测试通过。停在 Python 阶段，未执行该命令的前端阶段 | 2 |

`fixed-dce9f2a/receipts.json` 按题记录修订、请求数、回执、可见性和产物摘要。第 33 份讲义第 2 页和末份组会记录的引用分别与 MICA730 和 B617 一致。比对了四次创建、一次追加和一次覆盖的内容。删除用例核对前后目录只移除指定草稿。

### 修复及待复跑项

`make check` 的两处失败都在 `tests/test_study_fences.py`。第一处是模拟时钟缺少工作进程使用的单调计时方法。第二处是字段清单缺少 T12 新增的三个可选项。提交 `9d0485e` 只更新这个测试文件，保留实际 SQLite 锁等待和过期后不得发布的检查。另核对旧请求省略可选值、非聊天请求拒用这些选项和相对导入的模块边界。先单独复现两项失败，修改后两项通过，该文件共 18 项通过。

跳过的是两项真实模型检查、本机语音引擎和扫描 OCR。相关结果来自日志与收集顺序。日志 `t17-{check,check-evals,e2e}-dce9f2a.{log,exit}` 保留原始结果。针对性结果在 `.superpowers/sdd/2026-12-14-agent-core/t17-fences-*.log`。该阶段修复后只做了定向检查，后来在 `93079a3` 上的完整复跑见文首。该提交与 `dce9f2a` 之间没有生产代码或公共接口变化。

### 本地完整复跑

在本机 WSL Ubuntu 的 Bash 执行。以下使用隔离环境，保持付费模型关闭。若需要检查语音或 OCR，请先确认相应本机引擎可用。

```bash
(
  set -eu
  cd ~/worktrees/study-route/agent-planning-fix
  e=.superpowers/agent-core-evidence-2026-12-14
  . "$e/t17/offline.sh"
  python -m pytest -q tests/test_agent_cutover.py tests/test_chat_legacy_context.py
  python -m pytest -q tests/test_{task_queue,task_commands,task_budget,task_inputs,task_api,task_handoff,agent_loop,goal_delivery,tool_facts,committed_results}.py
  python -m pytest -q tests/test_native_acceptance.py tests/e2e/test_migration_workflows.py
  python -m pytest -q tests/test_study_fences.py
  make check
  make check-evals
  make e2e
  node tests/e2e/chat_process.mjs
  node tests/e2e/workflow_integration.mjs
  git diff --check 5981b92 HEAD
)
```

### 适用范围

- 未验证真实模型选工具、规划与纠错的成功率、真实价格、托管路由、线上部署、用户库升级或原生 Windows。Linux 通过进程启动信息和系统启动标识识别工作进程。无权读取 `/proc` 时只信任当前进程内的身份。
- 带引文的历史展示可能重复核验依赖，最多观察到三条核验路径。文件目录执行器的查询次数对照不代表整个历史接口。若优化，需确保授权结果只在同一事务内复用。
- 实施取舍和审查跟踪项保存在私有证据目录的 `agent-core-decisions.md`。旧版演练和独立还原见上文，线上切换仍需另行安排。
