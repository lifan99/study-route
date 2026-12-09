# 知步 · 本地 AI 助教

我做知步，是想让助教在我看完讲义后，不只重复答案，而是先听我解释，给一条能继续想下去的提示，再换个情境确认我是不是理解了。

- 按学习目标整理材料，导入 PDF、Word、课件、表格和文本，挑选本轮使用的资料。
- 保留作答、提示以及新情境中的表现。学习记录支持导出，引用可回到教材的对应位置。
- 普通聊天可以使用所选材料。配置搜索服务后，仅在该轮明确开启时查网页。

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

## 代码从哪里读

- `src/zhibu/turns/`：作答、提示和续接。
- `src/zhibu/materials/`：材料解析、检索和原文定位。
- `src/zhibu/activities/`：学习活动和复习；`web/` 是界面。

仓库带有回放样本和离线测试，可运行 `make check`。这是本地学习工作台，不把试用部署当成公开多用户服务。
