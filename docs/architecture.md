# 从一次聊天找到要改的代码

以“查阅讲义，把结论保存为笔记”为例。排查时先看聊天页面发出的请求，
再沿着同一次执行的编号查证据。这样能区分没有检索、检索后没有引用、文件未写入，
以及文件已经写入但回复没有说清楚。

## 区分工作区、会话、任务和回合

| 对象 | 标识 | 能回答的问题 |
| --- | --- | --- |
| 工作区 | `project_id` | 用哪个项目的资料权限和文件目录？ |
| 会话 | `session_id` | 用户在这段聊天里选择了哪些库？ |
| 任务 | `task_id` | 用户现在要求交付什么，改过几次，已有何成果？ |
| 回合 | `turn_id` | 这次执行到了哪一步，模型和工具分别返回了什么？ |

界面里的**工作区**在 API 和存储中叫 `project`。同一会话可以包含多个任务。
任务修改目标或继续执行时，核对目标修订和原始回合，不要只看最后一条消息。

## 从请求到交付

[应用入口](../src/study_route/app.py)负责注册路由、装配工具和启动执行服务。
排查单次请求时，按照下面的顺序跟踪。

1. **接收请求**。网页从[聊天页](../web/src/study/ChatHome.tsx)进入普通聊天。
   [活动接口](../src/study_route/api/activity_views.py)处理
   `POST /api/projects/{project_id}/runs/activity`。先记下请求的 `request_id`
   和响应的 `run_id`。普通聊天可以用这个运行编号查询对应回合。
2. **确定资料范围**。[会话选择](../src/study_route/source_library/selection.py)
   将会话选择与工作区可用库取交集。
   [聊天上下文](../src/study_route/activities/chat_context.py)
   记录该轮使用的范围。[资料权限](../src/study_route/source_library/scope.py)
   将库、文件版本和接收方绑定到回合，读取和发送时还要核对当前授权。
3. **执行任务**。[执行服务](../src/study_route/runtime/service.py)
   管理回合状态，[后台执行器](../src/study_route/runtime/worker.py)领取工作。
   [聊天流程](../src/study_route/activities/chat_turn.py)加载上下文，
   交给 [Agent 循环](../src/study_route/agent/loop.py)决定下一步。
4. **调用工具**。[工具组装入口](../src/study_route/tools/searches.py)
   注册工具。[工具目录](../src/study_route/tools/catalog.py)决定这轮能看到什么，
   校验参数、绑定真实对象，并把结果转换成可核对的事实。
   需要补充信息或确认操作时，保留运行状态，等用户回应。
5. **提交文件**。[变更决策](../src/study_route/runtime/effects.py)
   核对请求、目标、预览和授权。[文件写入](../src/study_route/workspace_files/writes.py)
   处理版本和恢复。模型提出调用、用户同意、文件写入成功是三件不同的事。
6. **核对交付**。[完成判断](../src/study_route/agent/completion.py)
   对照用户当前要求、工具事实和复核结果。用户拒绝保存时，记录这次决定，停止这笔写入。
   [聊天流程](../src/study_route/activities/chat_turn.py)单独检查已经生成的讲解。
   有可独立使用的内容时，连同核验通过的引用一起保留。文件状态以实际操作记录为准。
   聊天回复、引用和文件分别展示，页面入口见[聊天消息](../web/src/study/ChatMessage.tsx)
   和[工作区文件](../web/src/study/WorkspaceFiles.tsx)。

## 从上次的问题继续

「接着学」按课程列出讨论的原题和最近一次提问。选择旧讨论会回到原会话，另开聊天则保留获准的偏好，不带入旧讨论。
[课程历史](../src/study_route/activities/course_history.py)会复查历史内容依赖的资料和许可。
当模型输入空间不足时，先缩短历史，移除旧回答时同步移除它的引文。
排查问题时，区分[界面上能找回的讨论](../web/src/study/ResumeLearning.tsx)与模型在本轮实际收到的上下文。

个人版的工作区可以共享资料库。[双人离线演练](../README.md#双人离线演练)按学生分开存储。
[登录会话](../src/study_route/pilot/auth.py)确定学生身份，
[空间入口](../src/study_route/private_spaces.py)把请求交给该学生的应用实例。
每个实例有独立的数据目录，工作区和会话编号只在对应的空间内使用。

## 资料从哪里来

`source_library` 管库、工作区引用和会话选择。`materials` 管原件、解析、版次和索引。
两个工作区使用同一个库时，不需要复制索引。

| 想改的行为 | 先看这里 | 必须保留的约束 |
| --- | --- | --- |
| 上传、判重、换版 | [上传接口](../src/study_route/api/source_library_views.py) 和 [版本发布](../src/study_route/materials/editions.py) | 相对目录、文件名和库一起确定替换目标。新版校验失败时旧版仍能读 |
| 目录、搜索、读页 | [资料工具](../src/study_route/tools/library_tools.py) | `kb_files`、`search_materials`、`read_material_page` 共享本轮可读范围 |
| 检索命中与排序 | [回合证据](../src/study_route/materials/turn_evidence.py) 和 [资料查询](../src/study_route/materials/library.py) | 先限定可读版次再排序。目录的一页结果不能代替全文检索 |
| 引用打开 | [授权与回源](../src/study_route/source_library/scope.py) 的 `authorize_open` | 核对材料、版本、回合和引用位置。旧版失效时不能偷换新版 |
| 新资料格式 | [格式注册表](../src/study_route/materials/formats.py) | 解析结果或含义变化时更新对应解析器版本，验证定位与旧引用 |

普通聊天用 Jieba 分词，由 SQLite FTS5 召回匹配的片段。按会话选库时，
[资料查询](../src/study_route/materials/library.py)在获准且命中的片段中重算 BM25，
避免其他资料库的词频分布影响排名。单次查询默认返回最多 5 条。
[回合证据](../src/study_route/materials/turn_evidence.py)按命中顺序回读原文，记录片段标识、版次、位置和全文校验值。
恢复时按记录核对原文，无需再次搜索。
独立工具 `rag-tool` 的[混合检索](../packages/rag-tool/src/rag_tool/hybrid.py)使用自己的索引，普通聊天不依赖该工具。

搜索返回空结果时，先检查选库和可检索文字。
只有确实核对了用户指定的全部范围，才能据此回答“这份讲义没有记载”。

## 添加一个资料读取工具

先确认现有工具不能完成该操作。要新增读取方式，按下面的顺序修改。

1. 在[资料工具定义](../src/study_route/tools/library_tools.py)中参考 `read_page`，
   定义参数、可见条件、版本、执行函数和结果如何转换成证据。通用约定见 `ToolDefinition`。
2. 让执行函数通过 `execution.read_tool` 获得本轮可读版次。
   将原文读取放到 `materials`。不要再查询一遍工作区授权，也不要按文件名猜版本。
3. 检查 `chat_tool_catalog` 是否已经包含该组定义。需要授权检查时复用
   [工具范围检查](../src/study_route/activities/tool_scope.py)。
   聊天循环不需要识别另一个具体工具名。
4. 用[测试工具示例](../tests/test_general_agent_flow.py)里的 `inspect_titles`
   核对新工具如何接入。覆盖正常读取、等待后恢复和撤权后拒绝。
   如果评测也要识别新证据，检查[评测能力映射](../evals/capabilities.py)。

写文件和改记忆还需要变更决策、版本检查和操作回执。
补充问题的答案只能补充需求，不能代替对覆盖或删除的确认。

## 处理失败与重试

- **参数有误**。从[纠错记录](../src/study_route/runtime/corrections.py)
  检查同一目标和错误是否已纠正过。只重做未生效的部分。
- **回复说失败但文件存在**。核对文件编号、版本、内容及写入回执，再检查
  `applied_file`、`saved_answer_blocker` 和 `assess`。证据不足时先核实，避免二次写入。
- **模型没有继续执行**。检查[请求账本](../src/study_route/runtime/ledger.py)
  和[阶段预算](../src/study_route/runtime/tool_budget.py)。回答与复核需要预留调用次数。
  原生工具协议当前为第 4 版，定义见 `NATIVE_TOOL_PROTOCOL`。
- **专项学习流程有问题**。正式作答从[教学接口](../src/study_route/api/study_runs.py)
  和[作答服务](../src/study_route/turns/service.py)查起。解题、研究和教材生成
  从[活动目录](../src/study_route/activities/)查起，先辨认实际走的执行路径。

继续阅读[故障排查](operations.md)或[按改动选择测试](testing.md)。
