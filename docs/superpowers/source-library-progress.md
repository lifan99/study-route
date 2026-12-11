# StudyRoute 资料库 V3 交接

2026 年 12 月 12 日 · 本地候选 · 分支 `codex/source-library-migration`

## 从哪里开始

- 专用工作树位于 `~/worktrees/study-route/source-library-migration`。设计和实施计划在本地提交 `8108d51`。详见[设计](specs/2026-12-12-source-library-v3-design.md)与[实施计划](plans/2026-12-12-source-library-v3.md)。
- 代码基线为工具层验收提交 `b26142225dbb630f53e281d59bec7f8a9f3bf02c`。已核对它的直接父提交 `61405d62f8532bf39ff37b775d7dbd24e81ad2ef`。两者仅在 `tests/e2e/test_migration_workflows.py`、`tests/e2e/test_teaching_workflow.py` 和 `tests/test_activity_runs.py` 上有差异。通过 `a02e995` 在专用分支纳入这个基线。没有修改工具层工作树、合入主干或推送。
- 本次从空目录启动，拒绝在旧资料结构上原地升级。开发和验收仅操作临时数据。真实用户数据库、外部源文件、聊天历史和密钥均未迁移或清除。

## 已打通的路径

| 范围 | 入口与证据 |
| --- | --- |
| A1、A2 | `source_library/catalog.py` 管理个人库和工作区引用，`selection.py` 保存三态。相同库给不同工作区使用不会新增原件、段落或索引。相同文件上传到另一个库后有独立 ID。见 `test_library_catalog.py`、`test_library_management.py`。 |
| A3、A7 | `materials/editions.py` 比较同库同路径内容指纹，复用原件与解析流程，校验后切换。并发发布、写盘和索引故障、扫描件、旧版打开、删除影响变化与清理重试见 `test_library_editions.py`、`test_library_http.py`、`test_library_management.py`。 |
| A4、A5 | 授权范围按轮固定。固定服务记录收到的真实请求体，验证无权时不发送受限名称和正文，关闭后恢复不再发旧上下文。33 份资料中的第 33 份第二页命中，旧回合恢复仍读原版，新回合读取新版。见 `test_library_scope.py`、`test_library_revocation.py`、`test_library_retrieval.py` 和 `test_source_library_workflow.py`。 |
| A6 | `test_library_pages.py` 和 `test_library_vision.py` 使用文字、扫描页和双色 PDF，核对单页像素、主模型优先、独立接收方、仅文字、无文字、撤销、取消、预算及结果未知。图像解读有独立页级出处。 |
| A8 | 本机同步显式开启并限制根目录，删除外部文件后保留库中副本。展示环境默认禁用。见 `test_library_folders.py` 及项目同步测试。浏览器上传目录使用相对路径。 |
| A9 | CLI 临时实例通过 HTTP 完成普通聊天、临时附件、导入续聊、精确选段、澄清期间撤权、换版和重启。用真实构建页面的 `tests/e2e/source_library.mjs` 验证默认工作区、选库、上传多级目录、打开原文、关闭后刷新和确认删除。 |
| A10 | 已移除旧项目库模块、项目成员路由、旧选库表初始化和上传分支。接口测试校验旧入口不存在，项目上传附带旧参数会被拒绝。保留普通项目学习材料、阅读、附件和导入。 |

## 新增只读资料能力时

1. `source_library/scope.py` 由服务器取会话有效选择和工作区范围，固定文件与版本。撤权记录阻止重新授权复活旧请求。工作区本地查看、管理操作、发送模型各有独立入口。
2. `ChatGateway.guard` 把经过校验的版本集合交给运行层。运行层负责持有权、预算、恢复、发送与发布检查。查询使用这个集合，调用方参数只能缩小范围。
3. 工具在 `tools/library_tools.py` 注册参数和可见条件。目录走 `materials.library.file_page`，正文走已有检索与证据入口，单页走 `materials.pages`。工具不再自行枚举库或读取授权表。公共工具契约保持不变。
4. 图像描述由模型适配层使用已记账的读页记录执行。图片只参与受控模型请求，检查点保存定位和解读。模型不会获得上传、同步、重建或删除工具。

## 复现和回退

按 [README](../../README.md) 创建虚拟环境、安装本地检索包和前端依赖，并提供 Chromium 及其 Linux 运行库。在新目录内运行，使用固定模型。以下命令从专用工作树根目录执行。

```bash
.venv/bin/python -m pytest -q tests/test_library_*.py tests/test_source_library_workflow.py
make check
make e2e
```

回退时先停新版实例。保留新目录，在单独工作树检出工具层基线，再配套使用旧实例原来的数据目录和环境配置。避免新旧代码交叉写同一目录。

```bash
git worktree add --detach ~/worktrees/study-route/source-library-rollback b26142225dbb630f53e281d59bec7f8a9f3bf02c
```

本轮没有调用付费服务，没有在香港服务器或 Docker 上实机部署。展示开关通过本地禁用配置验证。视觉能力使用回环服务和模拟传输，未验证第三方真实服务的支持程度、计费或网络延迟。

## 验收进展

新流程与相关回归 40 项通过。工具层基线单独跑浏览器测试复现 12 个已有失败。已按现行工作区、目标和工具协议更新测试数据及导航，保留行为断言。专用分支的 `make e2e` 通过，包括 17 个前端单元用例、39 个浏览器用例、真实服务的学习和资料库流程以及固定模型的 12 个网页检索场景。旧备份仅在测试临时副本中补齐归属字段并准备默认工作区，生产代码仍拒绝旧目录。
