# StudyRoute

**简体中文** · [English](README.en.md)

StudyRoute 是一款在本机运行的个人学习 Agent。它根据学习目标规划任务，在授权范围内自主调用工具，检索课程资料、核对来源，生成带引用的回答或 Markdown 笔记。

## 主要功能

- **自主规划与执行**。Agent 根据工具返回的结果调整计划。整理错题时，先分析作答记录，再根据反复出错的知识点选择相关章节。
- **跨文件查证**。Agent 可对照工作区笔记与多份讲义，检索片段不足时继续查阅原页。点击回答中的引用可定位到原文。
- **联网检索**。配置搜索服务并授权后，Agent 可查阅公开网页，与课程讲义交叉核对。来源标注区分搜索摘要和网页正文。
- **笔记生成与更新**。支持新建或续写带引用的 Markdown 笔记。遇到同名文件时，可查看差异并选择覆盖、另存或取消。保存后可直接打开或下载。
- **任务跟踪与调整**。任务面板展示计划和实际操作，支持暂停任务、补充要求和修改目标。需要澄清或确认时，Agent 会暂停执行，收到答复后继续。
- **引导练习**。从聊天回答进入练习，根据提示修正答案，回顾历次作答和提示记录。

## 界面预览

在这个示例中，用户请 Agent 对照数据库教材和 FastAPI 文档，把两者对连接管理的建议整理成笔记。任务完成后，可以直接打开或下载 `连接管理.md`，也可以点击引用回到教材第 42 页核对原文。

![已保存连接管理.md。回答下方列出教材原文和 database.pdf 第 42 页的引用入口。](preview/notes.png)

<details>
<summary>再次保存同名笔记时，先核对差异</summary>

![覆盖前的确认面板显示连接管理.md 的版本、内容差异和可另存的副本名。](preview/save.png)

</details>

## Agent 架构与执行流程

Agent 根据工具反馈调整计划，StudyRoute 按任务要求核验交付结果。

```mermaid
flowchart TD
    goal[用户提出学习目标] --> agent[Agent 规划下一步]
    agent -->|拟好答复| check[对照用户要求核验成果]
    agent -->|调用工具| tools[执行层校验参数与权限]
    tools --> sources[资料检索<br/>原文与出处]
    tools --> files[文件读写<br/>正文与回执]
    tools --> choice[暂停等待<br/>澄清或确认]
    sources --> check
    files --> check
    choice -->|用户答复| agent
    check -->|继续执行| agent
    check -->|缺少验证| verify[复核已有成果]
    verify --> check
    check -->|完成或无法继续| reply[说明结果与剩余问题]
    reply --> publish[复查引用权限<br/>展示回答、引用和文件]

    style check fill:#dbeafe,stroke:#6088cd,color:#182e54
    style sources fill:#e0e7ff,stroke:#858fc7,color:#252d54
    style files fill:#e0e7ff,stroke:#858fc7,color:#252d54
    style choice fill:#e0e7ff,stroke:#858fc7,color:#252d54
```

[执行流程与源码](docs/architecture.md#从请求到交付) · [Agent 评测](#agent-评测)

## 环境要求

以下安装步骤适用于 Linux 和 Windows 上的 WSL Ubuntu，命令均在 Bash 中执行。

- Python 3.12 或更高版本，需要 `venv` 和支持 FTS5 全文检索的 SQLite。
- Node.js 22.13 或更高版本、npm 和 Git。运行开发检查还需要 GNU Make。
- 首次安装需要联网。安装后，管理和预览资料无需模型密钥。AI 问答与辅导需要配置模型服务，可能产生费用。

## 安装

克隆仓库并进入项目目录。如果已经下载源码 ZIP，解压后进入包含 `pyproject.toml` 的目录，跳过这一步。

```bash
git clone https://github.com/lifan99/study-route.git
cd study-route
```

安装后端、本地检索组件和开发依赖，然后构建前端。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -c requirements-dev.lock -e '.[dev]' \
  -e ./packages/rag-tool
(cd web && npm ci && npm run build)
```

## 快速开始

升级已有安装前，先按[升级说明](docs/operations.md#升级已有安装)备份并处理原数据目录。

在仓库根目录启动服务。

```bash
study-route --port 8787
```

在浏览器中打开[本机工作区](http://127.0.0.1:8787/)。服务仅监听本机回环地址，不提供多用户数据隔离。公开演示可使用[只读展示部署](packaging/demo/README.md)创建临时示例环境。

### 导入第一份资料

1. 进入**资料库**，在**新建个人资料库**中输入课程名，点击**创建资料库**。
2. 点击**上传文件**，选择课程资料或[示例讲义](examples/materials/速度与方向.pdf)。
3. 文件状态变为**可检索**后，点击文件名预览原文。示例讲义的预期状态为 `2 页 · 可检索`，列表同时显示版本号。

上传和预览资料无需模型密钥。如需使用 Agent 整理笔记，先按[配置与授权指南](docs/configuration.md#只给一个工作区启用聊天)为当前工作区启用聊天模型。操作示例见[把错题整理成复习笔记](#把错题整理成复习笔记)。

按 `Ctrl+C` 停止服务。重新打开终端后，在仓库根目录执行 `source .venv/bin/activate`，再使用原数据目录启动服务。

## 配置

在启动服务的终端中设置环境变量。修改后需重启服务。
资料和学习记录保存在本机。启用外部模型后，系统可能会将问题和所选资料的相关片段发送给模型服务商。

| 变量 | 必填 | 默认值 | 用途 |
| --- | --- | --- | --- |
| `STUDYROUTE_DATA_DIR` | 否 | `~/.local/share/study-route`，设置了 `XDG_DATA_HOME` 时为 `$XDG_DATA_HOME/study-route` | 存放数据库、资料和工作区文件。可指定已有的工作区目录 |
| `STUDYROUTE_CHAT_MODEL_BASE_URL` | 否 | `https://api.deepseek.com/v1` | 普通聊天的模型服务地址 |
| `STUDYROUTE_CHAT_MODEL` | 否 | `deepseek-flash` | 普通聊天使用的模型 |
| `STUDYROUTE_CHAT_MODEL_API_KEY` | 使用 DeepSeek 时必填 | 未设置 | 服务端读取的聊天密钥 |
| `STUDYROUTE_MODEL_BASE_URL` | 启用通用教学模型时填写 | 未设置 | 通用模型服务地址 |
| `STUDYROUTE_MODEL` | 启用通用教学模型时填写 | 未设置 | 通用模型名称 |
| `STUDYROUTE_MODEL_API_KEY` | 取决于服务 | 未设置 | 通用模型密钥 |
| `STUDYROUTE_MODEL_PROXY` | 否 | 未设置 | 通过本机 HTTP 代理连接远程 HTTPS 模型 |
| `STUDYROUTE_DEEPSEEK_SEARCH_API_KEY` | 否 | 未设置 | DeepSeek 公开网页搜索，按次计费。与 SearXNG 二选一，使用前需授权 |
| `STUDYROUTE_SEARXNG_URL` | 否 | 未设置 | 自托管的公开网页搜索服务，使用前需授权 |

若三项聊天模型变量均为空且已设置 `STUDYROUTE_MODEL_BASE_URL`，普通聊天沿用通用模型配置。
任一聊天变量非空时，普通聊天使用专用配置。未设置的项采用表中默认值，不继承通用模型密钥。

密钥仅保存在服务端。启动时使用 `--chat-v2-project` 指定允许发送问题的工作区。
完整启动示例见[配置与授权指南](docs/configuration.md)。运行 `study-route --help` 可查看所有启动参数。

## 使用方法

### 把错题整理成复习笔记

将错题记录和课程讲义上传至同一资料库。建议在错题记录中保留题目、原始作答和批改结果，便于分析错因。

1. 在**普通聊天**中打开**会话资料库**，将**选库方式**设为**指定资料库**，勾选课程资料库并点击**保存会话选库**。
2. 打开顶栏的**工作区文件**，勾选**允许 Agent 使用本区文件**。
3. 在聊天框中发送以下请求。

> 对照错题记录和讲义，归纳容易混淆的概念。每组概念选一道错题，分析错因并标注讲义页码。将结果保存为 `复习笔记.md`。

点击顶栏的**任务**，在**会话任务**中查看**计划**和**实际操作**。执行期间可点击**补充要求**追加指令。

> 为每组概念补充一道自测题，将答案统一放在笔记末尾。

任务完成后，从**已有成果**打开笔记。点击回答中的引用可核对讲义原文。

点击回答下方的**从这条消息去学习**，可围绕相关概念继续练习。

### 对照讲义和官方文档

以数据库课程为例，先[配置搜索服务并允许阅读公开网页](docs/configuration.md#可选的联网与看图)，再选中课程资料库并发送以下请求。

> 查阅 MySQL 8.0 官方手册，确认 InnoDB 的默认事务隔离级别。结合讲义中的示例，说明该级别能避免哪些并发读写问题，并附上讲义页码和官方文档链接。

### 管理课程资料

资料库支持 PDF、Word、幻灯片、表格和文本等格式。多个工作区可共享同一资料库，无需重复上传。每个会话可沿用工作区默认设置、指定资料库或关闭资料库。详见[资料范围和授权](docs/configuration.md#控制一轮对话能用什么)。

### 切换页面分区

**引导学习**、**阅读与笔记**、**学习活动与作品**和**学习组织**均支持分区切换。切换时保留当前页面的草稿和选段。

| 页面 | 分区 |
| --- | --- |
| 引导学习 | 继续学习、路径与复习、练习题库、学习记录 |
| 阅读与笔记 | 阅读材料、笔记本 |
| 设置 | 连接与授权、联网与看图、教学偏好 |

## Agent 评测

评测结合工具调用记录、实际交付物和最终回复，判断 Agent 能否独立完成任务。

以 F04 为例，任务要求将三份变更记录合并为 `新流程.md`，保留原文件。评测核对写入回执和文件内容。即使保存成功，遗漏“双人复核”步骤也不符合交付要求。

### 离线预检

在项目根目录激活虚拟环境，预检标准题组或单个案例。源码 ZIP 也支持默认的离线预检。真实模型评测需要记录提交和工作区状态，请使用 `git clone` 获取项目。

```bash
source .venv/bin/activate
python -m evals preflight --suite standard
python -m evals preflight --suite standard --case F04
```

标准题组包含 40 题，其中 5 题各追加两次，合计 50 次主测。单独筛选 F04 时为 1 题、1 次主测。预检仅检查排程和运行条件，不调用模型（`sends=0`），不生成成绩。

### 解读实测结果

假设 5 题中有 3 题首次独立通过、1 题失败、1 题待核。**首试覆盖率**为 4/5（80%），**首次独立完成率**为 3/4（75%）。提示后完成单独统计。

真实模型评测可能产生费用，运行前需配置模型、授权范围和预算。

[评测指南与题组](evals/README.md) · [真实模型评测](evals/live.md) · [报告与失败复核](evals/review.md) · [回归案例](evals/regression.md)

## 开发

### 本地预览前端

保持后端在本机 `8787` 端口运行。另开终端，在仓库根目录启动前端开发服务器。

```bash
(cd web && npm run dev)
```

打开终端显示的前端地址。开发服务器将 `/api` 请求转发至 `http://127.0.0.1:8787`。

### 运行检查

安装步骤已包含开发依赖。进入仓库根目录并激活虚拟环境后，按改动范围选择检查。

| 命令 | 用途 |
| --- | --- |
| `python -m pytest -q tests/test_library_http.py` | 快速验证资料库接口 |
| `(cd web && npm run lint)` | 检查前端代码 |
| `make check` | 检查 Python 格式与代码、运行测试，核对前端接口类型并构建网页 |
| `make check-evals` | 离线验证评测程序、浏览器入口和报告 |

修改 Agent 或工具前，参阅[一次聊天的执行流程](docs/architecture.md)。
浏览器测试和接口类型更新见[开发与验证](docs/testing.md)。

## 参与贡献

报告问题时，写明运行环境、复现步骤、预期结果和实际结果。
优先使用仓库中的示例讲义或合成数据复现问题。请勿附上密钥、私人讲义或真实聊天记录。

提交拉取请求时，说明改动目的、验证方法和未覆盖的场景。
如果改动影响启动命令、配置或界面操作，请同步更新对应说明。

## 许可证

StudyRoute 采用 [Apache License 2.0](LICENSE)。版权声明见 [NOTICE](NOTICE)。第三方组件遵循各自的许可证。
