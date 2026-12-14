# StudyRoute Agent 核心交接 · 2026-12-14

## 当前状态

本地分支 `codex/agent-planning-fix` 已切换普通聊天执行入口。**尚未冻结，不能据此切换真实服务。** 工作区还有测试改动，两个验收问题待复核。所有演练只用了隔离副本、合成内容、固定模型、模拟 HTTP 和本机回环地址。未操作用户数据库，未调用付费服务，未推送、合并或部署。

| 节点 | Git 对象 |
|---|---|
| [设计](specs/2026-12-14-agent-core-design.md) | `5981b921e50e812487e730b43453eab60af12e43` |
| [实施计划](plans/2026-12-14-agent-core.md)及协议 3 回退起点 | `9a6df064d4e42da513fb7293d61a1340449bf64b` |
| T16 验收后、T17 起点 | `1b341d47003ecc5f8be500399003ff3685530a04` |
| T17 默认切换与兼容读回 | `9a5361cccfee66b98742715b3bcd4aa99ec7488a` |
| T17 排队修复、入口与回归测试 | `36f3b45b8c4030bf62770e8adafd66d6ad92fa8c` |
| 上述阶段代码树 | `ecd3cb999d0ba24349a0886df88033937dcd2231` |

用 `git diff --stat 1b341d4..36f3b45` 查看已提交的 T17 变更，另用 `git status --short` 查看仍在工作区的改动。下列测试在实施中的工作树运行，包含共同维护的测试夹具。最终候选需要从完整、干净的提交单独重验。

## 入口与边界

- 普通聊天沿用 `POST /api/projects/{project_id}/runs/activity` 和原请求号回执。应用默认装配、CLI 与评测共用 `agent/loop.py`。引擎 2，工具协议 4，单步至多一个原生调用。未登记原生兼容性的接收方只进行文字问答，正文里的动作 JSON 不执行。保留独立的引文核验、评委和专项结构化输出。
- 任务队列维护目标修订、暂停、恢复、确认和总额。默认 8 次模型调用、2 次本地搜索、4 次外部调用、12 次工具行动。阶段及回合输出上限分别为 8,000 和 48,000 token。重开不重置用量。操作已生效、用户能看到结果和模型可再次使用输入分别校验。
- 旧协议标记由服务端按同一接收方计算，只用于本地历史读取。接收方变化或撤权后重开不会恢复旧许可。恢复前核对决定顺序、调用编号、实际动作和效果。旧等待卡不再执行。项目无可用接收方时不给出无法生效的继续入口，接收方恢复后仍需确认任务范围。
- 图页模型发送时在同一事务登记材料版本、读取槽位和上游决定。图像、原生思考正文及工具输入正文不进追踪详情。旧追踪详情继续受原输入证明、过期和撤权校验。已有原题只返回继续入口，聊天澄清不提交答案。
- 旧解析器及协议选择开关检索无命中。`use_tool` 保留为原生调用的显示或诊断分类、历史回执，以及拒绝旧文本动作的测试样本。未保留旧模型动作发包分支。
- T16 的 SQL 对照只覆盖相同目录执行器的两种注册方式。另有共享祖先读取、版本变化及撤权测试。跨任务继承了旧引文时，后续获准覆盖或删除可能使前一任务的历史依赖失效。此时停止外发并显示已生效事实，旧任务中的下载链接可能不可用。不可据此重做文件操作。

## 隔离验收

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

## 复跑和回退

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

## 未完成项

本阶段提交时，聊天策略、计划标注、工具写入与等待、文件、已提交结果和工具事实共 9 份测试由另一位实施者维护，尚未随阶段代码提交。以 `git status --short` 和最新提交为准。两处测试修改因自动审批的分工限制尚未完成。

- `tests/test_committed_results.py::test_overwrite_retires_directory_query_but_keeps_authorized_entries` 读取固定下标时越界。见 `t17/matrix-unit-17.log`。需重新核实目录筛选条件退出后仍授权的目录项、撤权项与实际版本，保留独立授权断言。
- `tests/e2e/general_tools.mjs:256` 预期关闭网页查询就隐藏已交付的本地混合答复。原产品及 `test_legacy_and_extended_grants`、`test_saved_mixed_sources_survive_search_route_change_but_not_recipient_revocation` 区分本地历史和再次外发。本次页面仍显示原网页来源，旧卡 409，没有新增请求。待补齐浏览器对本地快照、失效文件下载和接收方撤权后重开的分项验证。

待上述问题解决，在同一干净提交重新运行 T16 任务矩阵、`make check`、`make check-evals`、`make e2e`、`node tests/e2e/chat_process.mjs`、`git diff --check 5981b92` 及整分支审查。受控断电和浏览器测试依赖本机 Linux 进程环境，未验证其他操作系统。
