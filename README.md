# 知步 · 本地 AI 助教

我做知步，是想让助教在我看完讲义后，不只重复答案，而是先听我解释，给一条能继续想下去的提示，再换个情境确认我是不是理解了。

- 按学习目标整理材料，导入 PDF、Word、课件、表格和文本，挑选本轮使用的资料。
- 保留作答、提示以及新情境中的表现。学习记录支持导出，引用可回到教材的对应位置。
- 普通聊天可以使用所选材料。新版普通聊天支持可选的网页检索，默认关闭。

## 从源码运行

需要 Python 3.12、支持 FTS5 的 SQLite、Node.js 22.13 或更高版本。在 Linux / WSL 下，从仓库根目录运行：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -c requirements-dev.lock -e '.[dev]'
(cd web && npm ci && npm run build)
.venv/bin/zhibu-study --port 8787
```

打开 <http://127.0.0.1:8787/>，新建学习项目。可以先导入 `examples/materials/` 里的示例讲义，试着解释「汽车转弯时速度是否变化」。

不配置模型也能管理项目和材料。要启用 AI 辅导，在服务端设置 `ZHIBU_MODEL_BASE_URL`（含 `/v1`）、`ZHIBU_MODEL`，按需设置 `ZHIBU_MODEL_API_KEY` 后重启。使用外部服务前，确认允许发送所选讲义片段和作答。资料和学习记录默认存在本机，不要把密钥写入仓库。

## 试用新的资料问答

默认启动方式不变。要为指定项目打开新问答，先在本机进程环境中配置 `ZHIBU_CHAT_MODEL_API_KEY`，再运行：

```bash
.venv/bin/python -m pip install -c requirements-dev.lock -e ./packages/rag-tool
.venv/bin/zhibu-study --chat-v2-project PROJECT_ID --chat-v2-material PROJECT_ID:MATERIAL_ID
```

每份允许发给模型的材料都要显式指定，可重复使用 `--chat-v2-material`。未选中的项目仍走原来的聊天流程。新问答会核对回答、引句和资料范围；资料不全时只答有依据的部分。这个入口使用官方 DeepSeek 服务，会发送问题和获准的必要片段。

### 新版普通聊天的网页检索

在服务端配置 `ZHIBU_SEARXNG_URL`（HTTPS 或本机 HTTP 回环地址，服务需支持 JSON 搜索），并按上面的步骤给项目开放新问答。配置搜索服务不会自动启用网页检索；在「设置」里明确保存开启后，只影响新发送的普通聊天，不改变旧版聊天或研究活动的授权方式。

助手只有在需要核对公开信息、又没有绑定资料或题目等私有上下文时，才可以从当前问题原样截取一小段公开关键词，最多检索一次。不会向搜索服务发送整条问题、历史、澄清回复、项目目标、记忆或附件。程序会拦截部分明显敏感内容，但不能识别所有私密文字；不要把不愿发给搜索服务的关键词写进待检索的问题。搜索只读 SearXNG 返回的摘要，不访问结果页面；答复只链接实际核对过引句的来源。

关闭设置会撤销尚未开始的网页请求；已经发出的请求无法收回，失去授权的结果不会加入答复，也不会自动重发。已完成的答复和有效引用仍可在历史中查看。

## 代码从哪里读

- `src/zhibu/turns/`：作答、提示和续接。
- `src/zhibu/materials/`：材料解析、检索和原文定位。
- `src/zhibu/activities/`：学习活动和复习；`web/` 是界面。

仓库带有回放样本和离线测试，可运行 `make check`。这是本地学习工作台，不把试用部署当成公开多用户服务。
