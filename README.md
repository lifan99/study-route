# StudyRoute

StudyRoute 是一款在本机运行的个人学习 Agent。它根据学习目标规划任务，在授权范围内自主调用工具，检索课程资料、核对来源，生成带引用的回答或 Markdown 笔记。

## 主要功能

- **自主规划与执行**。Agent 根据工具返回的结果调整计划。整理错题时，先分析作答记录，再根据反复出错的知识点选择相关章节。
- **跨文件查证**。Agent 可对照工作区笔记与多份讲义，检索片段不足时继续查阅原页。点击回答中的引用可定位到原文。
- **联网检索**。配置搜索服务并授权后，Agent 可查阅公开网页，与课程讲义交叉核对。来源标注区分搜索摘要和网页正文。
- **笔记生成与更新**。支持新建或续写带引用的 Markdown 笔记。遇到同名文件时，可查看差异并选择覆盖、另存或取消。保存后可直接打开或下载。
- **任务跟踪与调整**。任务面板展示计划和实际操作，支持暂停任务、补充要求和修改目标。需要澄清或确认时，Agent 会暂停执行，收到答复后继续。
- **引导练习**。从聊天回答进入练习，根据提示修正答案，回顾历次作答和提示记录。

## 界面预览

![StudyRoute 新对话界面](preview/chat.png)

## Agent 架构与执行流程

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

上传和预览资料无需模型密钥。如需使用 Agent 整理笔记，先按[配置与授权指南](docs/configuration.md#只给一个工作区启用聊天)为当前工作区启用聊天模型。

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

## 模块介绍

| 模块 | 用途 |
| --- | --- |
| 对话与任务 | 结合所选资料提问，核对引用，跟踪任务进度，查看生成的文件。 |
| 资料库 | 按课程整理讲义、课件和表格。多个工作区可以共用同一份资料。 |
| 引导学习 | 从对话中的问题开始练习，查看提示、修改答案，回顾历次作答。 |
| 阅读与笔记 | 阅读时可以标注段落、记笔记，重新打开资料时会回到上次的阅读位置。 |
| 学习活动与作品 | 分步解题、编写教材或撰写研究报告，在「我的作品」中查看成果。 |
| 学习组织 | 用看板和日历安排学习任务，管理记忆、导入的对话和参考文献。 |
| 设置 | 配置聊天和教学模型，管理联网搜索、看图服务和教学偏好。 |

## Agent 评测

评测会对照用户要求、工具调用记录和最终回复，检查 Agent 实际完成了哪些工作。

例如，有一项任务要求把三份变更记录合并成 `新流程.md`，同时保留原文件。评测会检查原文件是否完好，并读取新文件核对流程。即使文件保存成功，只要漏掉了接收和交付之间的“双人复核”步骤，任务仍会被判为未完成。

### 离线预检

在项目根目录激活虚拟环境，预检标准题组或单个案例。源码 ZIP 也支持默认的离线预检。真实模型评测需要记录提交和工作区状态，请使用 `git clone` 获取项目。

```bash
source .venv/bin/activate
# 预检整个标准题组
python -m evals preflight --suite standard
# 只预检上面合并三份变更记录的案例
python -m evals preflight --suite standard --case F04
```

标准题组共 40 个任务，其中 5 个各重复两次，合计 50 次测试。预检只检查测试安排和运行条件，不调用模型（`sends=0`），也不生成成绩。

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

## 后续开发计划

- **提升 Agent 的泛化能力**。减少任务理解和完成判断对特定表达方式的依赖，改善复杂指令、多文件任务及缺失信息的处理能力。
- **优化 Agent 执行机制**。明确模型推理与程序校验的职责边界，精简系统提示词，减少重复调用，并通过未参与开发的测试用例验证改进效果。
- **美化界面**。统一聊天、资料库和笔记页的配色与图标，调整长回答的行距和段落间距，让正文、引用和操作按钮更容易区分。
- **加快笔记生成**。对照多份讲义时，分别测量查找资料、等待模型回答和保存文件各用了多久，优先缩短最耗时的环节。
- **降低模型调用成本**。减少多轮对话中重复发送的讲义片段和工具结果。用同一组任务比较优化前后的调用次数和 Token 用量，同时检查任务完成率和引用准确性。
- **改进手机端交互**。在任务面板优先展示待确认的操作和已保存的笔记。查看讲义原文后，支持一键返回对应的回答。
- **按需重构学习活动模块**。如果后续增加更多学习活动，考虑将分步解题、教材编写和研究报告的界面拆成独立组件，继续共用任务进度和状态提示。

## 参与贡献

报告问题时，写明运行环境、复现步骤、预期结果和实际结果。
优先使用仓库中的示例讲义或合成数据复现问题。请勿附上密钥、私人讲义或真实聊天记录。

提交拉取请求时，说明改动目的、验证方法和未覆盖的场景。
如果改动影响启动命令、配置或界面操作，请同步更新对应说明。

## 许可证

StudyRoute 采用 [Apache License 2.0](LICENSE)。版权声明见 [NOTICE](NOTICE)。第三方组件遵循各自的许可证。
