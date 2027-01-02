# 配置模型和资料访问

先按[本机运行说明](../README.md)启动工作区。管理资料可以离线完成。
要让模型查阅讲义，需要同时选对工作区、接收方和本轮资料。

## 只给一个工作区启用聊天

下面以项目登记过的 DeepSeek Flash 原生工具线路为例。
在运行服务的同一台电脑操作。模型请求可能产生费用。

1. 打开目标工作区。复制浏览器地址中 `#/projects/` 与下一个斜杠之间的项目编号。
   如果要查默认工作区，在服务运行时执行下面的命令，读取 `project_id`。

   ```bash
   curl -fsS http://127.0.0.1:8787/api/workspace-default
   ```

2. 停止当前本机服务。在已激活虚拟环境、保留原 `STUDYROUTE_DATA_DIR` 的 Bash 终端，
   输入项目编号和密钥。密钥输入时不回显。

   ```bash
   read -r -p '项目编号 ' PROJECT_ID
   export STUDYROUTE_CHAT_MODEL_BASE_URL=https://api.deepseek.com/v1
   export STUDYROUTE_CHAT_MODEL=deepseek-flash
   read -r -s -p '聊天模型密钥 ' STUDYROUTE_CHAT_MODEL_API_KEY
   echo
   export STUDYROUTE_CHAT_MODEL_API_KEY
   study-route --port 8787 --chat-v2-project "$PROJECT_ID"
   ```

3. 刷新页面，在**设置 → 连接与授权**中检查**私有内容接收方**。核对地址和模型。
   如果显示**未授权发送私有内容**，确认无误后点击**确认接收方并允许发送**。
4. 在**普通聊天**中选择所需资料库。用[示例请求](../README.md)核对结果。
   用完后停止服务，运行 `unset STUDYROUTE_CHAT_MODEL_API_KEY` 清除当前终端中的密钥。

可以重复指定 `--chat-v2-project`。如果个人实例的所有项目都允许发出请求，
可改用 `--chat-model-all-projects`。它也覆盖以后创建的工作区。

### 模型已配置，为什么仍然不能调用工具

`/api/status` 的 `chat_model_configured` 只说明服务加载了聊天配置。
它不能证明密钥可用，也不能证明当前项目已授权或当前线路支持原生工具。

- `STUDYROUTE_CHAT_MODEL_BASE_URL`、`STUDYROUTE_CHAT_MODEL`、
  `STUDYROUTE_CHAT_MODEL_API_KEY` 中任意一项非空，聊天就使用专用配置。
  专用线路不会继承通用线路的密钥。若要沿用 `STUDYROUTE_MODEL_BASE_URL`、
  `STUDYROUTE_MODEL` 和 `STUDYROUTE_MODEL_API_KEY`，请清空专用配置并核对通用基址。
- 聊天地址受[服务地址校验](../src/study_route/agent/model.py)限制。
  [原生工具兼容表](../src/study_route/activities/chat_settings.py)
  还会核对完整线路、模型名和配置版本。上面的示例保留了 `/v1`。
  单独改模型名、换成托管地址或宣称接口兼容，都不能保证工具可用。
- 若 WSL 需要本机 HTTP 代理，在启动服务前设置
  `export STUDYROUTE_MODEL_PROXY=http://127.0.0.1:7890`。换成实际端口。
  仅适用于远程 HTTPS 模型，不接受代理凭据。本地模型仍然直连。
  移除代理时执行 `unset STUDYROUTE_MODEL_PROXY` 并重启。评测使用[单独的配置](../evals/live.md)。

## 控制一轮对话能用什么

默认工作区可选择全部个人资料库。独立工作区先在**资料库**管理页勾选**可用**，
再按需设为默认并保存。同一个库可以供多个工作区使用，它们共同看到库里的更新和删除。

如果另一页已改过工作区选库，旧页保存时会提示未保存。点击**读取最新范围**，重新勾选后保存。
连接中断时也请先核对生效的范围。网页保存时会带上读取到的版本，旧脚本若省略
`If-Match` 仍能覆盖当前设置。

| 会话选项 | 下一轮能用的资料 |
| --- | --- |
| **沿用工作区默认** | 当前工作区默认且仍然可用的库 |
| **指定资料库** | 这次选定且仍然可用的库 |
| **不用资料库** | 空集。保存后刷新仍关闭 |

设为默认或主动选库意味着允许已授权的聊天模型按需接收目录、片段和指定页。
修改工作区默认值不会改变已开始回合所用的默认范围。要撤权，取消该项目的引用、
移除会话中的选择或停用接收方，并检查仍在等待决定的任务。已发出的内容无法收回。

不同入口有各自的授权方式。下表中的 `PID` 表示项目编号，`MID` 表示资料编号。

| 输入或操作 | 在哪里开启 | 范围 |
| --- | --- | --- |
| 资料库原件 | 会话选库 | 无需逐份配置 `MID` |
| 直接导入项目的学习材料 | `--chat-v2-material PID:MID` | 可重复指定，项目还须开放聊天模型 |
| 临时附件、导入续聊 | `--chat-private-input-project PID` | 在获准的项目内明确使用，不自动入库 |
| 工作区文件 | **允许 Agent 使用本区文件** | 本区受管文件。关闭后仍可手动管理 |
| 记忆 | **本轮允许使用记忆** | 个人偏好可跨工作区，工作区记忆限本区 |
| 公开网页 | **设置**中的网页授权 | 独立于本地资料，默认关闭 |
| 正式作答 | `--study-v2` 和 `--study-model-material PID:MID` | 为新作答启用共享执行服务时，单独指定教学资料 |

启用的记忆可供获准的聊天模型在本轮允许时使用。学习路径中的**先听讲**和**看讲解**
会将学习目标、教学风格和选定资料中命中的片段交给教学模型，不会自动附带记忆正文和来源。

关闭资料库不会关闭其他来源。若要做完全不带个人背景的试验，使用新的空数据目录和合成内容。

## 上传、替换与删除

每份资料最大 24 MiB。支持 PDF、Office 文档、电子书、表格、文本和图片。
具体扩展名见[格式注册表](../src/study_route/materials/formats.py)。
批量上传时逐项检查结果，一份失败不代表其余文件也失败。

| 操作 | 结果 |
| --- | --- |
| 在同一个库重复上传同路径、同内容的完整原件 | 跳过，保留当前版本 |
| 同路径上传新内容 | 验证原件和索引后切换。新版不可用时保留旧版 |
| 更名、换目录或传到另一库 | 各自保存，可以独立换版 |
| 给第二个工作区引用同一库 | 复用已有原件、段落和索引 |
| 解除工作区关联 | 只收回这个工作区的使用范围 |
| 确认删除库或库内文件 | 清除库内相应受管版本和索引，影响引用它的工作区 |

如果只想让一个独立工作区不再引用某个库，解除关联即可。默认工作区始终能选择全部库，
可以在会话中改用**不用资料库**。删除前核对影响范围。
外部源文件不会随库内副本一起删除。再次同步时，仍然存在的源文件可能被重新导入。

### 可选的本机目录同步

浏览器上传文件夹会传输文件和相对路径。仅当服务与资料在同一台电脑上、
且确实需要从磁盘再次同步时，才在启动前设置下列变量。

```bash
export STUDYROUTE_LOCAL_FOLDERS=1
export STUDYROUTE_LOCAL_FOLDER_ROOTS="$HOME/StudyMaterials"
```

指定已有目录。多个根目录在 Linux 上用 `:` 分隔。来源目录与数据目录不能相互包含。
在资料库关联目录后点击**手动同步**。外部文件消失时，库中副本会保留。
远程展示保持 `STUDYROUTE_LOCAL_FOLDERS=0`，不挂载个人目录。

## 单独配置教学模型

聊天与正式作答分别配置。为教学设置 `STUDYROUTE_MODEL_BASE_URL`、`STUDYROUTE_MODEL` 和
按需提供的 `STUDYROUTE_MODEL_API_KEY`，重启后检查 `/api/status` 中的
`model_configured`。如果配置了 `STUDYROUTE_MODEL_ROUTES`，先核对
[教学路由定义](../src/study_route/agent/routing.py)中的供应商和用途。

启用 `--study-v2` 后，用可重复的 `--study-model-material PID:MID`
限定教学模型可用的资料。移除 `--study-v2` 会改变新作答的接收方式。
已接单的作答仍按原编号查询和恢复。不要通过重新提交来处理缺失的回执。

## 可选的联网与看图

- **网页**。选用 [DeepSeek Search](https://api-docs.deepseek.com/zh-cn/guides/search/) 时，
  通过服务端的密钥管理方式注入 `STUDYROUTE_DEEPSEEK_SEARCH_API_KEY`。独立搜索按次计费，
  不会自动使用聊天密钥。使用自托管的 SearXNG 时，设置支持 JSON 的 `STUDYROUTE_SEARXNG_URL`。
  两项同时设置会阻止启动，服务出错或没搜到时不会转发给另一家。
  重启服务后，在**设置 → 联网与看图**中选择**仅搜索摘要**或**允许搜索并阅读公开网页**并保存。
  聊天只发送获准的公开搜索词，最多展示 5 条搜索摘要。阅读原文由应用单独访问目标网站。
  不配置搜索服务也能授权阅读你提供的公开链接。
  查看来源时区分**仅摘要**与**已读正文**。避免在查询词或网址中包含个人资料。
- **受邀空间**。默认关闭网页搜索，不读取个人版的搜索配置。离线演练不能接入搜索。
  在线受邀服务的部署方可通过 `pilot.service.application(search_for=...)` 为每个账号单独绑定
  `SummarySearch`，返回 `None` 表示该账号无搜索服务。绑定需要提供带专用代理传输层的
  `DeepSeekSearch` 和每次外部请求的费用上界 `microunits`，单位与试用账本一致。
  每次搜索按上界预留，收到确定结果后按该上界记入现有试用总额。结果未决时保留预留额。
  代理由部署方提供，负责限制请求目的地、独立搜索次数和费用。仓库未内置线上代理或搜索额度。
  账号本人还需在设置中启用「仅搜索摘要」。受邀服务不提供网页正文读取。
- **图片**。主聊天模型支持图像时可用 `STUDYROUTE_CHAT_MODEL_VISION=1`。
  独立视觉服务使用 `STUDYROUTE_VISION_MODEL_BASE_URL`、`STUDYROUTE_VISION_MODEL`
  和按需提供的 `STUDYROUTE_VISION_MODEL_API_KEY`。在**设置 → 联网与看图**的**单页看图**中确认接收方。
  逐页解读可能额外计费。接收方变更后重新确认。
