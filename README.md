# StudyRoute

StudyRoute 是一个在本机运行的个人学习 Agent。给它一个目标，它会在你授权的范围内拆解任务、自主调用工具，根据查到的内容决定下一步，最后给出带出处的回答或把成果保存为文件。

## 主要功能

- **自主规划与执行**。整理错题时，Agent 可以先读你的作答记录，找出反复出错的概念，再决定该查哪些章节。你能看到它的计划和实际操作。
- **跨文件查证**。Agent 能对照工作区里的笔记和资料库里的多份讲义。检索片段不够时，它可以继续读原页。点击回答中的引用即可打开对应页面。
- **联网核对资料**。配置并授权后，Agent 可以搜索公开资料、阅读网页并与讲义对照。来源会标明它看过的是搜索摘要还是网页正文。
- **生成和更新笔记**。Agent 可以把结论和引用写入 Markdown 文件，也能续写已有笔记。覆盖前你可以查看差异，决定覆盖、另存或取消。保存后可直接打开或下载文件。
- **中途调整任务**。你可以暂停任务、补充要求或修改目标。遇到需要你决定的问题，Agent 会停下来询问，收到答复后继续。
- **从回答转入练习**。点击聊天回复下方的**从这条消息去学习**，用自己的话解释刚查到的概念，根据提示修正答案，之后可以回看作答和提示记录。

## 界面预览

下面用示例数据展示 Agent 如何对照错题记录和数据库讲义，整理一份复习笔记。

![普通聊天中的任务计划。Agent 已读完错题记录并检索讲义，正在整理容易混淆的概念。](preview/tasks.png)

<details>
<summary>查看保存结果和讲义引用</summary>

![任务完成后，可以打开或下载复习笔记，点击引用可查看讲义原页。](preview/notes.png)

</details>

<details>
<summary>查看已有同名笔记时的覆盖确认</summary>

![确认覆盖前，可以比较新旧内容，也可以另存一份或取消保存。](preview/save.png)

</details>

## Agent 架构与执行流程

Agent 自主安排步骤，StudyRoute 按你的要求核验结果。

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

[执行流程与源码](docs/architecture.md#从请求到交付) · [评测指南](evals/README.md)

## 环境要求

以下步骤适用于 Linux 或 Windows 上的 WSL Ubuntu，使用 Bash 终端。

- Python 3.12 或更高版本，需要 `venv` 和支持 FTS5 全文检索的 SQLite。
- Node.js 22.13 或更高版本、npm 和 Git。运行开发检查还需要 GNU Make。
- 首次安装需要联网。安装后，管理和预览资料无需模型密钥。AI 问答与辅导需要配置模型服务，可能产生费用。

## 安装

使用有仓库访问权限的 GitHub 账号克隆项目。已有源码时，直接进入仓库根目录。

```bash
git clone https://github.com/lifan99/study-route.git
cd study-route
```

安装后端、本地检索组件和开发依赖，再构建网页。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -c requirements-dev.lock -e '.[dev]' \
  -e ./packages/rag-tool
(cd web && npm ci && npm run build)
```

## 快速开始

已有数据的用户请先按[升级说明](docs/operations.md#升级已有安装)备份并处理原数据目录。在仓库根目录启动服务。

```bash
study-route --port 8787
```

打开[本机工作区](http://127.0.0.1:8787/)。服务只监听本机回环地址，适合个人使用，未提供多用户数据隔离。只想展示界面时，可以用[只读展示部署](packaging/demo/README.md)创建临时样例。

### 导入第一份资料

1. 进入**资料库**，在**新建个人资料库**中输入课程名，点击**创建资料库**。
2. 点击**上传文件**，选择自己的讲义，或用[仓库自带的示例讲义](examples/materials/速度与方向.pdf)试一下。
3. 等文件状态变为**可检索**，点击文件名预览原文。使用示例讲义时，列表中会显示 `2 页 · 可检索` 和版本号。

上传和预览无需模型密钥。要让 Agent 使用这些资料，请按[配置与授权指南](docs/configuration.md#只给一个工作区启用聊天)为当前工作区启用聊天模型，再试试[整理复习笔记](#把错题整理成复习笔记)。

按 `Ctrl+C` 停止服务。重新打开终端后，先在仓库根目录执行 `source .venv/bin/activate`，再用相同的数据目录启动。

## 配置

在启动服务的终端里设置变量，修改后重启生效。
资料和学习记录保存在本机。启用外部模型后，问题和所选资料的相关片段可能会发送给该服务。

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

如果上表的三项聊天变量都为空，且设置了 `STUDYROUTE_MODEL_BASE_URL`，聊天会沿用通用配置。
只要任一聊天变量非空，就使用专用聊天配置，未填写的项按表中默认值处理，不继承通用密钥。

密钥只放在服务端。启动时用 `--chat-v2-project` 指定允许发送问题的工作区。
完整启动示例见[配置与授权指南](docs/configuration.md)。运行 `study-route --help` 可查看所有启动参数。

## 使用方法

### 把错题整理成复习笔记

把自己的错题记录和课程讲义上传到同一个资料库。错题记录里最好保留题目、你的答案和批改结果，方便 Agent 分析错因。

在**普通聊天**里打开**会话资料库**，将**选库方式**改为**指定资料库**，勾选课程资料库，点击**保存会话选库**。在顶栏的**工作区文件**面板中勾选**允许 Agent 使用本区文件**，然后发出请求。

> 我下周要考试了。帮我对照错题记录和讲义，找出我经常混淆的概念。每组挑一道我做错的题，讲清楚我错在哪儿，附上讲义页码，保存为 `复习笔记.md`。

点击顶栏的**任务**按钮展开**会话任务**。在**计划**和**实际操作**中可以看到 Agent 准备怎么做、已经做了哪些事；想临时加一项要求，点击**补充要求**。

> 每组概念再出一道自测题，答案统一放在笔记末尾。

任务完成后，从**已有成果**打开笔记。想核对某个解释，可以点击回答中的引用回到讲义原页。

侧栏的**引导学习**、**阅读与笔记**、**学习活动与作品**和**学习组织**各自带有分区标签：例如引导学习可在**继续学习 / 路径与复习 / 练习题库 / 学习记录**之间切换，阅读与笔记可在**阅读材料 / 笔记本**之间切换，设置分为**连接与授权 / 联网与看图 / 教学偏好**。切换分区会保留当前页面的草稿和选段。

### 对照讲义和官方文档

想知道课本里的概念在实际软件里怎么用，可以让 Agent 查阅官方文档。以数据库课程为例，先[配置搜索服务并允许阅读公开网页](docs/configuration.md#可选的联网与看图)，再选中课程资料库提问。

> 讲义里提到了四种事务隔离级别。帮我查一下 MySQL 8.0 官方手册，看看 InnoDB 默认用哪一种，再用讲义里的例子解释它能避免什么问题。请附上讲义页码和官方文档链接。

### 管理课程资料

资料库支持 PDF、Word、幻灯片、表格和文本等格式。多个工作区可以共用同一个资料库，讲义只需上传一次。每个会话可以沿用工作区默认选择、指定资料库或关闭资料库。详见[资料范围和授权](docs/configuration.md#控制一轮对话能用什么)。

## 开发

### 本地预览前端

保持后端运行在本机 `8787` 端口，另开终端，在仓库根目录执行下面的命令。

```bash
(cd web && npm run dev)
```

打开终端显示的前端地址。开发服务器会把 `/api` 请求转发到 `http://127.0.0.1:8787`。

### 运行检查

安装步骤已包含开发依赖。进入仓库根目录并激活虚拟环境后，按改动范围选择检查。

| 命令 | 用途 |
| --- | --- |
| `python -m pytest -q tests/test_library_http.py` | 快速验证资料库接口 |
| `(cd web && npm run lint)` | 检查前端代码 |
| `make check` | 检查 Python 格式与代码、运行测试，核对前端接口类型并构建网页 |
| `python -m evals preflight --suite standard` | 预检标准评测题组，不发送模型请求 |

修改 Agent 或工具前，先看[一次聊天的执行流程](docs/architecture.md)。
浏览器测试和接口类型更新见[开发与验证](docs/testing.md)。
核对模型表现、用量和失败原因见[评测指南](evals/README.md)。

## 参与贡献

报告问题时，写明运行环境、复现步骤、预期结果和实际结果。
尽量使用仓库里的示例讲义或合成资料复现，避免附上密钥、私人讲义和真实聊天记录。

提交拉取请求时，说明改动解决了哪个问题、如何验证，以及还有哪些情况未测。
如果改动影响启动命令、配置或界面操作，请同步更新对应说明。

## 许可证

StudyRoute 采用 [MIT 许可证](LICENSE)。第三方组件遵循各自的许可证。
