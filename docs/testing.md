# 开发与验证

按[本机运行说明](../README.md)安装依赖。从仓库根目录执行后续命令。
先选最接近改动的测试，确认行为后，再根据涉及的流程扩大范围。

## 准备离线检查

在新的 Bash 终端启用项目环境。不要加载个人实例的模型配置或真实资料目录。
如果终端启动脚本自动注入了凭据，先换用不加载这些变量的环境。
`make check` 与 `make check-evals` 会清除终端继承的真实模型测试开关。
直接运行 pytest 前，仍须手动清除该开关。

```bash
source .venv/bin/activate
unset STUDYROUTE_LIVE_MODEL_TEST
python --version
node --version
python -m pip install -c requirements-dev.lock -e '.[dev]'
python -c 'import sqlite3, study_route'
```

主应用的开发检查无需安装 `rag-tool`。部分离线验收脚本会读取 Git 提交号，请在有提交记录的 Git 工作树中运行。
验证聊天检索时，可以运行
`python -m pytest -q tests/test_turn_evidence.py tests/test_library_retrieval.py tests/test_turn_gateway_http.py`，
核对授权范围、引用回读和中断恢复。

单独使用 `rag-tool` 命令行时，再安装它的依赖。以下命令只检查独立工具入口。

```bash
python -m pip install -c requirements-dev.lock -e ./packages/rag-tool
rag-tool --help
```

浏览器用例需要 Chromium。首次安装时，在已有 `web/node_modules` 的环境执行
`(cd web && npx playwright install chromium)`。这一步可能需要下载浏览器。
在 WSL 里还要安装 Playwright 报告缺失的系统库。

## 按改动选择测试

下面的路径可以直接接在 `python -m pytest -q` 后面。

| 改动 | 从这些用例开始 | 核对什么 |
| --- | --- | --- |
| 资料库、换版 | `tests/test_library_http.py tests/test_library_editions.py` | 上传判重和失败时保留可用版本 |
| 检索、权限 | `tests/test_library_retrieval.py tests/test_library_revocation.py` | 未选库不会挤掉命中项，撤权后无法继续读取 |
| 工具选择和参数 | `tests/test_general_agent_flow.py tests/test_native_protocol.py` | 合法调用、参数校验和工具结果配对 |
| 纠错与交付 | `tests/test_correction_budget.py tests/test_goal_delivery.py` | 纠错有上限，不能用计划进度替代成果 |
| 文件、确认与恢复 | `tests/test_workspace_writes.py tests/test_committed_results.py` | 已写入的文件保留，待确认操作不会重复执行 |
| 任务与会话 | `tests/test_task_api.py tests/test_task_commands.py` | 同一任务的修订、状态和控制命令 |
| 教学与升级 | `tests/test_study_runs.py tests/test_backup.py` | 已接单作答和备份恢复 |

例如，修改文件交付判断后，先运行以下命令。

```bash
python -m pytest -q tests/test_goal_delivery.py tests/test_committed_results.py
```

测试通过后，按[保存结果核对步骤](operations.md)检查用户实际能看到的内容。
如果要了解真实模型的表现，先做[评测预检](../evals/README.md)。

## 修改 API 或网页

生产服务从 `web/dist` 读取页面。开发时可在后端运行于本机 8787 端口的情况下，
另开终端执行 `(cd web && npm run dev)`。使用终端显示的前端地址。
[Vite 配置](../web/vite.config.ts)会将 `/api` 转到本机服务。

如果改动了 FastAPI 的请求或响应类型，在仓库根目录执行以下命令。

```bash
(cd web && node scripts/check-api.mjs --write)
git diff -- web/src/api/generated.ts
make check-web
```

检查差异是否符合预期。不要直接编辑生成文件。
[接口检查脚本](../web/scripts/check-api.mjs)使用临时目录导出 OpenAPI。
平时省略 `--write` 即可只检查，不更新文件。

## 交付前的检查范围

[Makefile](../Makefile)定义了常用的检查目标。串行运行便于定位失败和控制临时文件占用。
单独执行浏览器脚本前，先构建页面并安装 Chromium。

| 命令 | 覆盖范围 |
| --- | --- |
| `make check` | 应用代码格式和静态检查、pytest、网页接口类型、lint、单元测试和构建 |
| `make check-evals` | 构建页面、评测代码检查、评测测试、Chromium 对照和离线报告 |
| `make e2e` | 先执行网页检查，再跑 Playwright、学习、资料库、网页检索和通用工具流程 |
| `node tests/e2e/chat_process.mjs` | 单独检查聊天服务进程。未包含在 `make e2e` 中 |
| `node tests/e2e/workflow_integration.mjs` | 单独检查专项流程集成。未包含在 `make e2e` 中 |
| `git diff --check` | 检查未暂存修改中的空白错误。已提交的分支可用 `git diff --check main...HEAD` |

界面分区与窄屏导航可先跑以下针对性浏览器用例（需要已安装 Chromium）：

```bash
(cd web && npm run test:browser -- tests/browser/agentTasks.spec.ts tests/browser/settings.spec.ts tests/browser/learning.spec.ts tests/browser/study.spec.ts --workers=1)
```

记录执行的命令、退出码和跳过原因。缺少页面产物时，普通 pytest 可能跳过浏览器对照。
`make check-evals` 会先构建页面，并逐项核对[浏览器对照清单](../tests/evaluation/browser_gate.py)。
对照测试与报告检查共用题号清单。缺失、跳过或其他模块同名的结果都不能通过。

**`make acceptance` 会启用真实模型测试，可能收费。**
它设置 `STUDYROUTE_LIVE_MODEL_TEST=1` 并运行真实教学场景。只有获得相应授权、
核对接收方和费用上限后才运行。它与聊天的[标准题组](../evals/README.md)分开。
