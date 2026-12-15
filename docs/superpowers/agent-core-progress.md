# StudyRoute Agent 核心交接 · 2026-12-14

## 当前状态 · 2026-12-15

本地分支 `codex/agent-planning-fix` 已完成[三项交付修复](specs/2026-12-15-agent-delivery-p0-design.md)的定向离线验证。产品起点 `1b647cf`，设计 `d779fb5`，计划 `ad69633`，T09 开始前的提交 `0e72c48`。本轮只用隔离资料、固定模型、模拟 HTTP 和回环网络。

- `python -m pytest -q tests/test_native_acceptance.py` 的 41 项通过。新用例从 `POST /api/projects/{project_id}/runs/activity` 进入工作进程。一次决策同时提出 A、B、C 三项读取，分别使用三个位置。后续请求的三个工具结果逐一匹配调用 ID、文件 ID 和原文。确认前没有写入回执。确认后重开服务，聊天回执、下载和磁盘文件一致，合并文件包含“复习图”“复习树”“复习堆”，提交记录只有一条。
- `(cd web && npm run build) && node tests/e2e/chat_process.mjs` 通过。真实浏览器中，核验先缺项、再引用越界，账本共两次核验。草稿不可见，查证过程保留可打开的原文，刷新后同一版本和段落仍能打开。关闭会话选库并重启后，页面、历史和活动都不再显示旧名称、原文及链接，原地址返回 404。
- 本项两份 Python 文件的 Ruff 格式与静态检查、浏览器脚本语法和 Git 差异检查通过。

六组完整离线检查待在本项提交上串行执行。真实模型复测另由主任务负责。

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
