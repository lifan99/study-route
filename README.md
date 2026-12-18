# StudyRoute

StudyRoute 是面向自学者的本地 AI 助教，能根据你的作答给出提示，也能从你选的讲义里找到原文，把结论和出处整理成笔记。

> **汽车转弯时，速度表的读数没变，速度变了吗？**
>
> “汽车以不变的速率转弯时，速度的方向改变，所以速度发生变化。”
>
> ——[示例讲义《速度与方向》](examples/materials/速度与方向.pdf)第 2 页

## 主要功能

- **整理资料**。导入 PDF、Word、幻灯片、表格和文本。预习和复习两个工作区可以共用一个库，讲义只需上传一次。
- **核对原文**。每个会话可以沿用工作区默认资料库、指定几个库，或关闭资料库。点击回答中的引用即可核对原页。
- **练习和复习**。先用自己的话解释，再根据提示修改答案。回看作答和提示记录，换个情境检验自己是否理解。
- **生成笔记**。让助手检索资料，把结论和引用写入 Markdown 文件。在工作区预览或下载笔记，覆盖已有文件前需要确认。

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

先用仓库里的两页讲义验证资料库。这个过程不会调用模型。
已有数据的用户请先按[升级说明](docs/operations.md#升级已有安装)备份并处理原数据目录。

```bash
study-route --port 8787
```

1. 打开[本机工作区](http://127.0.0.1:8787/)，进入**资料库**。
2. 在**新建个人资料库**中输入“物理”，点击**创建资料库**。
3. 点击**上传文件**，选择仓库里的 `examples/materials/速度与方向.pdf`。

**预期结果**　文件列表会显示讲义的页数、检索状态和版本号。

```text
速度与方向.pdf
2 页 · 可检索 · 版本 ede2b9f7
```

点击文件名可以预览原文。按 `Ctrl+C` 停止服务。
重新打开终端后，先在仓库根目录执行 `source .venv/bin/activate`，再用相同的数据目录启动。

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

### 从讲义生成一份笔记

启用当前工作区的聊天模型后，可以继续使用刚才的“物理”资料库。

1. 打开**普通聊天**，将**选库方式**改为**指定资料库**，勾选“物理”，点击**保存会话选库**。
2. 展开**工作区文件**，勾选**允许 Agent 使用本区文件**。
3. 在聊天框发送下面的请求。

> 查阅《速度与方向》，解释汽车以不变的速率转弯时，速度是否改变。
> 注明原文出处，把结论保存为“转弯笔记.md”，并告诉我保存结果。

如果出现**保存预览**，核对路径和内容后点击**确认保存**。
回答中的引用应指向第 2 页。打开**工作区文件**里的 `转弯笔记.md`，
核对笔记是否解释了为什么速率不变，速度却变了。

### 用同一份讲义复习

新建聊天，将**选库方式**改为**不用资料库**并保存。先试着自己解释转弯时发生了什么，
再选回“物理”库核对原文。想逐步练习时，进入**引导学习**，提交自己的解释并查看提示。

本机服务只监听回环地址，适合个人使用。项目没有提供多用户数据隔离。
如果只想展示界面，可以用[只读展示部署](packaging/demo/README.md)创建临时样例。

## 开发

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
