# StudyRoute 资料库 V3 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 用户可在多个工作区共用一套教材，按会话控制模型能用什么，并从答案准确回到获准的原页。

**Architecture:** 资料库拥有文件，工作区引用资料库。`source_library` 统一决定可读范围，`materials` 在范围内存取版本和证据。现有工具注册表、回合账本和网关承接检索与单页视觉请求。

**Tech Stack:** Python、FastAPI、SQLite FTS5、rag_tool、PDFium、React、TypeScript、pytest、Playwright。

**Spec:** [StudyRoute 资料库设计 V3](../specs/2026-12-12-source-library-v3-design.md)

## Global Constraints

- 模块名用 `source_library`，界面称「资料库」。沿用 Python ≥ 3.12、SQLite FTS5、React、TypeScript 和 Node.js ≥ 22.13，部署不新增常驻服务。
- 同库跨工作区共享，跨库独立。仅在同库同相对目录同文件名下比较内容，换版成功才切换。
- 每轮固定文件和版次。目录、检索、读页、回源共用范围，撤权优先。模型不获得管理写权限。
- 保留 `kb_files` 和 `search_materials`，开放 `read_material_page`。不增加同义工具，不改写 Agent 循环。需要改公共工具契约时先报告具体冲突。
- 一次切换，不迁移旧资料和聊天历史，不长期保留两套入口。保留普通聊天、临时附件、导入续聊、阅读选段和项目学习流程。
- 只在独立工作树、隔离临时库、固定模型上验证。不碰真实用户数据、密钥或外部原件，不调用付费模型，不推送，不合主干。

## Review Focus

- R1　默认值在运行中变更与明确撤权要能区分。撤权后再授权也不能复活旧调用，恢复时不得泄露旧回答。见任务 4、7。
- R2　同路径并发换版、写盘失败和旧引用相遇时，只允许一个完整版本生效，旧引文不串页。见任务 2、6。
- R3　计数、过滤、排序之前就要限制范围。不可见的高分文件不能挤掉第 33 份资料或泄漏总数。见任务 5、12。
- R4　扫描页、页码越界、调用中断或视觉配置变化时，不能发邻页、重发图片或编造引文。见任务 8、9。
- R5　共享库解除关联、删除中断和目录越界同时发生时，不得误删外部原件、别库数据或让展示服务器读本机目录。见任务 3、10。

---

## 怎样看这份计划

| 阶段 | 做完后可以验证什么 | 任务 |
| --- | --- | --- |
| 存资料 | 两个工作区共用一套教材。改名、换版、解除关联和永久删除各有明确结果 | 1–3 |
| 查资料 | 只在有权使用的库里查找，准确回到旧版原页，关掉资料库后不再带出旧内容 | 4–7 |
| 看图与同步 | 按需读单页。可以独立关闭辅助视觉和本机目录访问 | 8–10 |
| 一次切换 | 通过实际页面和请求验收，拆掉旧入口，交付可回退的本地候选 | 11–12 |

## 执行前先看这里

**交付方式**　这是一次切换的同一条读写链。按任务顺序用 `superpowers:executing-plans` 执行，每步先红后绿，完成一项再提交。中间提交只用于本地验证。任务 12 过关后才可把整条分支作为候选。下方保留定稿时的步骤和预期结果。12 项任务的实际实现、调整与验证结果见[交接记录](../source-library-progress.md)。

**已核实的起点**　专用工作树 `~/worktrees/study-route/source-library-migration`，分支 `codex/source-library-migration`。写文档前的 HEAD 是 `61405d62f8532bf39ff37b775d7dbd24e81ad2ef`。工具层最终基线 `b26142225dbb630f53e281d59bec7f8a9f3bf02c` 的父提交就是前者，只改了 `tests/e2e/test_migration_workflows.py`、`tests/e2e/test_teaching_workflow.py` 和 `tests/test_activity_runs.py`。本计划按相同的产品源码编写，未在工具层工作树中操作。工具层的测试结果不计入 V3 验收。

- [ ] 在 Ubuntu 专用工作树核对下列命令。若有未提交改动、当前分支不符、基线来源变化或新增非文档提交，先核实归属，保留既有成果。

```bash
cd ~/worktrees/study-route/source-library-migration
git status --short --branch
git worktree list
base=b26142225dbb630f53e281d59bec7f8a9f3bf02c
git show -s --format='%H %P' "$base"
git diff --name-status "$base^" "$base"
git log --oneline "$base^"..HEAD
```

- [ ] 记录实施前 `git rev-parse HEAD` 为回滚点。先运行 `git merge-base --is-ancestor "$base" HEAD`。返回 0 就跳过合入。仅在返回 1、确认本分支只多本次文档且干净时，运行 `git merge --no-edit "$base"`。再运行前一条命令，要求返回 0。只在本分支纳入这笔本地测试提交，禁止切换其他工作树或修改主干。
- [ ] 在专用工作树中准备独立依赖。已有匹配版本时复用本树环境。所有测试使用临时目录和回环地址的固定响应服务，禁止连接外部模型。每次新开终端都重新设置测试环境。

```bash
python3 --version
node --version
python3 -m venv .venv
.venv/bin/python -m pip install -c requirements-dev.lock -e '.[dev]' -e ./packages/rag-tool
(cd web && npm ci)
unset ZHIBU_LIVE_MODEL_TEST
for key in $(compgen -e | grep -E '^(ZHIBU_(CHAT_MODEL|MODEL|VISION_MODEL)|OPENAI_|ANTHROPIC_)'); do unset "$key"; done
export ZHIBU_DATA_DIR="$(mktemp -d)"
.venv/bin/python -c 'import sqlite3; sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE probe USING fts5(t)")'
.venv/bin/python -m pytest -q tests/test_knowledge_workflow.py tests/test_chat_read_tools.py tests/test_chat_tool_planning.py tests/test_materials.py
```

期望版本满足全局约束，FTS5 可用，基线用例通过。记录环境、通过数及已有失败。以下命令均从仓库根目录运行。`DB` 代表 `sqlite3.Connection`，`Path` 来自 `pathlib`，签名中 `pid/sid/tid/lid/mid` 分别是工作区、会话、回合、资料库和文件的字符串 ID。新接口、表名和配置名为本计划的实现选择。断言示例里的数据由每项测试用 `tmp_path`、真实 SQLite 连接和该项指明的构造步骤生成。

## 文件与职责

| 位置 | 交付的行为 |
| --- | --- |
| `src/study_route/source_library/{catalog,selection,scope,management,folders}.py` | 分别管理身份与引用、选择、授权范围、用户写操作、本机手动同步 |
| `src/study_route/materials/{library,editions,pages,sync,turn_evidence}.py` | 一套原件与索引，支持按归属写入和按固定版本读取 |
| `src/study_route/api/{source_library_views,material_views,reading_views,pdf_preview,chat_history,chat_settings}.py`、`app.py` | 个人管理、工作区、会话、阅读和设置入口 |
| `src/study_route/tools/{library_tools,searches}.py`、`activities/chat_*.py`、`activities/turn_tools.py` | 注册只读工具、会话冻结、历史过滤、引用和发布 |
| `src/study_route/agent/{chat_model,turn_gateway,model,vision}.py`、`runtime/gateway.py` | 传输、按页视觉、发送前授权、预算和恢复 |
| `web/src/{App.tsx,materials,study,settings,api}` | 真实选择、上传、同步、删除、回源与模型设置 |
| `tests/`、`web/tests/browser/`、`docs/superpowers/` | 离线回归、真实请求验收、交接证据 |

**先明确三处现状**　`materials/library.py:46–120` 的 `project_id TEXT NOT NULL` 和 `UNIQUE(project_id,name)` 阻止库独立拥有文件。项目列目前没有项目外键，多个子表也不能依赖级联删除。`materials/sync.py` 的全量刷新会先停用旧成员，不能拿来实现单向增量同步。`runtime/gateway.py:261–306` 的只读回执只能装 `refs` 和 `information`，最多 5 个已核验片段、序列化后最多 16000 字符。图片绝不能塞进该回执。

## 实施任务

### Task 1: 建立个人库、默认工作区和会话选择（A1、A2）

**Files:**

- 新建 `src/study_route/source_library/__init__.py` 包边界
- 新建 `src/study_route/source_library/catalog.py` 库与工作区引用
- 新建 `src/study_route/source_library/selection.py` 默认与会话选择
- 修改 `src/study_route/materials/library.py` `init_db`
- 修改 `src/study_route/app.py` `create_app` 的初始化次序
- 新建 `tests/test_library_catalog.py`

**Interfaces:**

- 依赖 `turns.store.create_project(conn, title, goal) -> dict`。在 `catalog.py` 提供 `bootstrap(db: DB) -> str`、`create(db: DB, name: str) -> str`、`assign(db: DB, pid: str, ids: list[str]) -> None`、`allowed(db: DB, pid: str) -> set[str]`。
- `selection.py` 提供 `set_defaults(db: DB, pid: str, ids: list[str]) -> None`、`set_selection(db: DB, pid: str, sid: str, mode: str, ids: list[str]) -> None`、`effective(db: DB, pid: str, sid: str) -> set[str]`。

- [ ] 写 `test_default_workspace_and_selection_survive_reopen`。建立默认区及甲乙两区、两库。甲选两库，乙仅被分配库 x。甲会话 s 主动关闭，重新打开连接。另写 `test_old_schema_is_untouched`，比较旧格式测试库启动前后文件摘要。

```python
assert bootstrap(reopened) == home
assert allowed(reopened, home) == {x, y}
assert effective(reopened, home, "fresh") == set()
assert effective(reopened, a, "fresh") == {x, y}
assert effective(reopened, a, "s") == set()
with pytest.raises(ValueError):
    set_selection(reopened, b, "s", "selected", [y])
assert before_digest == after_digest
```

- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_catalog.py`。预期新包缺失，当前结构也不具备独立库归属。
- [ ] 在 `create_app` 写入前检查已有库的 `PRAGMA table_info(materials)`。发现旧项目专属结构就提示另选空数据目录并退出。新库通过 `service.init_db` 初始化项目表，再调用 `catalog.bootstrap`。其内部建 `source_libraries(id,name)`，首次调用 `create_project(db, "默认工作区", "自由学习")` 并保存单行映射，重启只取回该行。最后初始化 `materials`。单独使用 `library.init_db` 的测试也要先建外键目标表，避免项目写入引用缺表。
- [ ] 把 `materials` 改为可空 `project_id` 与外键 `library_id` 恰好一列非空，新增 `relative_directory TEXT NOT NULL DEFAULT ''`。保留 `UNIQUE(project_id,name)`，以 `(library_id,relative_directory,name) WHERE library_id IS NOT NULL` 建唯一索引。加测试拒绝双归属、无归属、重复路径。
- [ ] 建立 `project_library_refs`、工作区默认关联和按 `(pid,sid)` 唯一的会话选择。默认工作区动态可选全部，默认值仍需显式设置。实现三态、去重、移除最后一个指定项时转 `none`，拒绝越区或混用空列表。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_catalog.py tests/test_materials.py`。要求本项测试和列出的回归全部通过。
- [ ] 检查本项差异并在专用分支提交。

```bash
git add -- src/study_route/source_library/__init__.py src/study_route/source_library/catalog.py src/study_route/source_library/selection.py \
  src/study_route/materials/library.py src/study_route/app.py tests/test_library_catalog.py
git diff --cached --check
git commit -m "feat: give personal libraries and workspace selections durable identities"
```

### Task 2: 按相对路径入库，原子切换版本（A2、A3、R2）

**Files:**

- 新建 `src/study_route/materials/editions.py` 路径与候选版管理
- 修改 `src/study_route/materials/library.py` `ingest`、`_store_original`、`index_cached`
- 修改 `src/study_route/materials/ingest.py` 解析结果与页数验证
- 新建 `tests/test_library_editions.py`

**Interfaces:**

- 依赖任务 1 的库主键。`editions.py` 提供 `normalize_path(raw: str) -> tuple[str,str]` 和 `put(db: DB, root: Path, lid: str, path: str, raw: bytes) -> WriteResult`。
- `WriteResult(material_id: str, version: str, status: str)` 的成功状态为 `created / skipped / replaced`。失败用异常上交管理入口，禁止把候选当当前版本。

- [ ] 写 `test_path_controls_identity_and_failed_swap_preserves_original`。用相同 PDF 分别做同路径重传、改名、换目录、换库。让原件写入、解析、索引分别失败，再让两个连接同时替换。加 `test_scan_only_requires_renderable_pages`，其中 `scan` 为写入后读取的页级索引摘要。

```python
assert repeat.status == "skipped"
assert len({first.material_id, renamed.material_id, moved.material_id, other.material_id}) == 4
assert after_failures == (first.material_id, first.version, original_bytes, original_hits)
assert updated.material_id == first.material_id and updated.version != first.version
assert successful_writers == 1
assert scan.page_count == 2 and not scan.full_text_available
```

- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_editions.py`。预期没有按库和目录写入的入口。
- [ ] 在 `normalize_path` 统一目录分隔符并拒绝空文件名、绝对路径、盘符、空段、`.`、`..` 和 NUL。用库 ID、目录、文件名定位后才以 SHA-256 判重。相同内容的不同路径分配独立 ID。
- [ ] 从现有 `ingest` 抽出共用的解析、保存原件与建索引操作。候选写到受管临时路径。按文件 ID 与候选版固定目标，验证页数、原件可读、段落检索和位置。纯扫描 PDF 要逐页可渲染且有页级索引，禁止用空解析覆盖原本可全文检索的版本。
- [ ] 在一次短写事务内校验预期旧版，发布候选及索引并切换当前指针。另一写入者已换版时返回冲突。回滚只清掉本次未引用的临时产物，保留旧版回源。用重开数据库和文件读取证明没有半成品。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_editions.py tests/test_materials.py tests/test_pdf_ocr.py tests/test_image_materials.py`。要求本项测试和列出的回归全部通过。
- [ ] 检查本项差异并在专用分支提交。

```bash
git add -- src/study_route/materials/editions.py src/study_route/materials/library.py src/study_route/materials/ingest.py \
  tests/test_library_editions.py
git diff --cached --check
git commit -m "feat: publish verified library editions by relative path"
```

### Task 3: 分开解除关联、重建索引与永久删除（A2、A7、R5）

**Files:**

- 新建 `src/study_route/source_library/management.py` 用户管理操作和清理记录
- 修改 `src/study_route/source_library/catalog.py` 解除工作区关联
- 修改 `src/study_route/materials/editions.py` 按范围清理受管版本
- 修改 `src/study_route/materials/sync.py` 重建时按归属过滤
- 新建 `tests/test_library_management.py`

**Interfaces:**

- 依赖任务 1 的 `assign` 和任务 2 的受管原件。`management.py` 提供 `impact(db: DB, lid: str, mid: str | None) -> dict`、`delete(db: DB, root: Path, lid: str, mid: str | None, confirmed: str) -> str`、`retry_cleanup(db: DB, root: Path) -> int`。
- `impact` 返回 `workspaces, file_count, revision`。`mid=None` 表示整库。`confirmed` 必须匹配预览的 revision。返回 `deleted` 或 `cleanup_pending`。`rebuild_library(db: DB, lid: str) -> None` 仅供管理入口。

- [ ] 写 `test_unlink_rebuild_and_permanent_delete_are_distinct`。两区引用同库，测关联前后受管文件数、段落和 FTS 行数。乙解除关联并重建乙项目。另库放相同内容。删除时模拟一次磁盘清理失败，重启后重试。

```python
assert after_attach == before_attach == after_project_rebuild
assert a_hits == original_hits and not b_can_read
assert stale_confirmation_status == 409
assert cleanup_status == "cleanup_pending" and not readable
assert retry_cleanup(db, root) == 0  # 返回尚待清理的数量
assert owned_counts == (0, 0, 0) and other_copy.exists() and external.exists()
```

- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_management.py`。预期当前只有项目重建和旧成员移除语义。
- [ ] 解除关联只在事务中移除本区引用、默认值和指定项，令相关授权失效。绑定和解除均不得调用入库或建索引。项目重建仅按 `project_id` 所有权处理，库重建仅按 `library_id`。
- [ ] 用 `PRAGMA foreign_key_list` 核查 `material_versions`、`material_layouts`、`material_passages`、`material_passage_locations`、来源关联和缓存的实际依赖。确认范围未变后，事务内撤权，按依赖逆序清理对应 FTS、子记录、文件及必要的库关联。测试 `PRAGMA foreign_key_check` 为空。
- [ ] 把待清理的受管 ID 与版本记录在独立清理表。提交后只在受管根下按内部 ID 清理，不跟随链接。失败返回待清理，重启可重试。拒绝跨库 mid、未确认或预览已过期的请求。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_management.py tests/test_source_sync.py tests/test_library_editions.py`。要求本项测试和列出的回归全部通过。
- [ ] 检查本项差异并在专用分支提交。

```bash
git add -- src/study_route/source_library/management.py src/study_route/source_library/catalog.py src/study_route/materials/editions.py \
  src/study_route/materials/sync.py tests/test_library_management.py
git diff --cached --check
git commit -m "feat: isolate library deletion and index maintenance from workspace links"
```

### Task 4: 统一计算范围，区分普通切换和撤权（A1、A4、R1）

**Files:**

- 新建 `src/study_route/source_library/scope.py` 授权与固定版本
- 修改 `src/study_route/source_library/selection.py` 记录主动取消
- 修改 `src/study_route/source_library/catalog.py` 分配变化与撤销
- 新建 `tests/test_library_scope.py`

**Interfaces:**

- 依赖 `effective`、`allowed` 与当前可用版本。`scope.py` 定义不可变 `Pin`，含 pid、sid、库与文件对应关系、`editions: dict[str,str]`、撤销代次、接收方及策略标识。冻结时复制映射，检查时只返回通过校验的副本。
- `pin(db: DB, pid: str, sid: str, policy: Policy) -> Pin`、`check(db: DB, frozen: Pin, policy: Policy, purpose: str) -> dict[str,str]`、`authorize_open(db: DB, pid: str, mid: str, version: str, tid: str | None) -> None`。`Policy` 包含项目模型许可、可用接收方与版本标识。

- [ ] 写 `test_pin_does_not_expand_and_revocation_wins`。在 X 上固定回合后把默认改为 Y，验证在途与下一轮分别读哪一版。依次覆盖关闭、解除再分配、策略收紧、删除文件和个人管理页仅本地可读。

```python
assert check(db, old, policy, "send") == {mx: vx}
assert pin(db, a, sid, policy).editions == {my: vy}
assert pin(db, b, sid, policy).editions == {}
with pytest.raises(ScopeChanged):
    check(db, revoked_then_restored, policy, "resume")
with pytest.raises(ScopeChanged):
    check(db, old, local_only, "send")
```

- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_scope.py`。预期没有能区分运行中切换和撤销的统一范围。
- [ ] `pin` 只从工作区、会话及当前服务端策略取交集。对重复的库 ID 去重，以文件 ID 为键，不按内容指纹去重。固定接收方和版本，禁止客户端自报允许范围。
- [ ] 在移除关联或主动取消时按工作区或会话与库记录递增的撤销代次。默认值编辑不递增。`check` 为 `read/send/resume/publish` 复核代次、版次可用性和接收方。失效就阻止继续使用原调用，绝不吸收新增文件。
- [ ] `authorize_open` 校验当前工作区关联、文件归属和指定版本。带 tid 时额外验证回合、撤销状态及该证据的原始定位。省略 tid 仅能走获准的本地查看路径，不能取得已失效的聊天授权。个人管理页单独走所有者本地查看，不借用会话授权。项目专属文件继续走原项目检查。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_scope.py tests/test_library_catalog.py tests/test_library_management.py`。要求本项测试和列出的回归全部通过。
- [ ] 检查本项差异并在专用分支提交。

```bash
git add -- src/study_route/source_library/scope.py src/study_route/source_library/selection.py src/study_route/source_library/catalog.py \
  tests/test_library_scope.py
git diff --cached --check
git commit -m "feat: pin library access and invalidate revoked grants"
```

### Task 5: 让目录与检索共用已获准的版本集合（A2、A5、R3）

**Files:**

- 新建 `src/study_route/tools/library_tools.py` 目录与检索定义
- 修改 `src/study_route/tools/searches.py` `chat_tool_catalog`
- 修改 `src/study_route/materials/library.py` `search_candidates`、`read_passages`
- 修改 `src/study_route/materials/turn_evidence.py` `search`、`read_evidence`
- 新建 `tests/test_library_retrieval.py`
- 测试 `tests/test_chat_read_tools.py` 目录读取用例

**Interfaces:**

- 接收任务 4 的 `editions`。`materials.library.file_page(db: DB, editions: dict[str,str], name: str, offset: int) -> dict` 返回 `files, total, next_offset`。`tools.library_tools.definitions(gateway) -> tuple[ToolDefinition, ...]` 由现有目录注册。
- 保持 `search_materials(query)`、`kb_files(name='', offset=0)` 的工具名和参数，沿用 `execution.local` 与 `execution.read_tool`。`turn_evidence` 提供按已验证版本对取候选、读证据的内部查询，项目直连入口先做原归属检查。

- [ ] 写 `test_filter_before_rank_and_count`。允许 33 个文件，另放未分配库中的高分同名文件。在第 33 份第二页写入 `quartzsignal`。分别查目录、直接查词、空补查、重复库 ID 和相同内容不同库。

```python
assert (len(page1["files"]), page1["total"], page1["next_offset"]) == (12, 33, 12)
assert (len(page3["files"]), page3["next_offset"]) == (9, None)
assert filtered["total"] == 1 and catalog_refs == []
assert (hit["material_id"], hit["page"]) == (mid33, 2)
assert hidden_id not in serialized_results and after_empty == first_refs
assert remaining_after_catalog == remaining_before_catalog
```

- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_retrieval.py`。预期目录依赖项目列且无总数，无法查询独立库。
- [ ] 把 `file_catalog` 的 SQL 移入 `file_page`。用 `json_each` 展开授权的文件 ID 和版次，先连接匹配版本再过滤、计数与排序，按名称、路径、ID 稳定翻页。每页 12 条，`name` 至多 100 字、`offset ≥ 0`。目录的 `refs` 必须为空。
- [ ] 将相同的文件与版次过滤放到召回和排序之前。直接调用现有 `rag_tool.EvidenceRetriever.search_local`，保留离线评测和项目专用调用。`query` 长度 1 至 240，工具只返回证据。用已有槽位累计结果，空补查不覆盖首查。
- [ ] 把两个现有定义移入 `definitions`。保留网络工具原有授权与注册方式。选段模式不提供扩展阅读，目录不消耗正文检索次数。不要先调用目录才能检索。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_retrieval.py tests/test_chat_read_tools.py tests/test_turn_evidence.py tests/test_chat_retrieval.py`。要求本项测试和列出的回归全部通过。
- [ ] 检查本项差异并在专用分支提交。

```bash
git add -- src/study_route/tools/library_tools.py src/study_route/tools/searches.py src/study_route/materials/library.py \
  src/study_route/materials/turn_evidence.py tests/test_library_retrieval.py tests/test_chat_read_tools.py
git diff --cached --check
git commit -m "refactor: share scoped catalog and evidence queries across library tools"
```

### Task 6: 打通管理请求、上传和原版回源（A1、A3、A5、A7、R2）

**Files:**

- 新建 `src/study_route/api/source_library_views.py` 个人和工作区路由
- 修改 `src/study_route/app.py` `create_app`、上传与原件预览
- 修改 `src/study_route/api/knowledge_views.py` 先撤出会话选择路由，任务 12 删除整个旧模块
- 修改 `src/study_route/api/material_views.py` 版次和单元
- 修改 `src/study_route/api/pdf_preview.py` 原始页
- 修改 `src/study_route/api/reading_views.py` 选段
- 修改 `src/study_route/materials/library.py` `edition_info`、`unit_contents`、`resolve_original`、`resolve_pdf`
- 新建 `tests/test_library_http.py`

**Interfaces:**

- 依赖任务 1–4 的管理、上传、选择及 `authorize_open`。`source_library_routes(open_db, root: Path, max_bytes: int) -> APIRouter` 只注册一次，顶层 `/api`。
- `GET /api/workspace-default` 返回 `project_id`。`GET/POST /api/source-libraries` 管理个人库。设 L 为 `/api/source-libraries/{lid}`，P 为 `/api/projects/{pid}`。`GET L/files`、`GET L/files/{mid}/versions/{version}/units/{page}/view`、`POST L/files`、`POST L/rebuild`、`GET L/impact?mid=…`、`DELETE L/files/{mid}`、`DELETE L`。删除体携带 `confirmed`。
- `GET/PUT P/library-access` 使用 `library_ids, default_library_ids`。`GET/PUT P/chat-library-selection/{sid}` 使用 `mode, library_ids`。`GET P/materials/{mid}/versions/{version}/units/{page}/view` 保留原页路径，聊天引用带 `turn_id` 和可用的 `passage_id`。

- [ ] 写 `test_real_upload_selection_and_exact_edition_view`。用临时根的 FastAPI TestClient 建库、分配、批传、切换，甲打开授权页，乙猜同一 URL。换版后再开旧版、删除后重试。验证重复确认和伪造路径。

```python
assert [row["status"] for row in batch] == ["created", "skipped", "failed"]
assert selection == {"mode": "none", "library_ids": []}
assert "OLD-PAGE-2" in old_view.text and "NEW-PAGE-2" not in old_view.text
assert b_view.status_code == 404 and deleted_view.status_code == 404
assert stale_delete.status_code == 409
```

- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_http.py`。预期新个人库管理及分配路由不存在。
- [ ] 实现上述路由。沿用现有管理访问控制，管理写入只接受用户入口。`POST L/files` 以 multipart 重复字段 `files` 与 `paths` 按序对应，逐项限制大小、校验路径、调用 `put` 并返回状态。`GET L/impact` 支持预览整库影响。
- [ ] 把当前会话选择路径的处理器从 `api/knowledge_views.py` 移至新路由，禁止重名路由。普通项目上传继续服务学习流程，个人库不再经项目上传。返回文件清单时说明路径、版次和全文可用性。
- [ ] 在原件、PDF 预览、阅读定位和页级视图入口统一调用 `authorize_open` 后读取准确版本。缺失或越权对外返回相同的 404。回源不取最新版本兜底。原有项目与个人管理者的本地查看分开校验。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_http.py tests/test_library_management.py tests/test_library_scope.py`。要求本项测试和列出的回归全部通过。
- [ ] 检查本项差异并在专用分支提交。

```bash
git add -- src/study_route/api/source_library_views.py src/study_route/app.py src/study_route/api/material_views.py \
  src/study_route/api/pdf_preview.py src/study_route/api/reading_views.py src/study_route/materials/library.py \
  tests/test_library_http.py src/study_route/api/knowledge_views.py
git diff --cached --check
git commit -m "feat: expose library management and exact authorized pages"
```

### Task 7: 把选库授权接入聊天、发送、恢复和历史（A4、A9、R1）

**Files:**

- 修改 `src/study_route/activities/chat_context.py` `freeze`、`guard`、`checked_citations`
- 修改 `src/study_route/activities/chat_turn.py` `ChatGateway.pin/read_scope/dispatch_blocker`、`_tool_view`
- 修改 `src/study_route/activities/turn_tools.py` 项目显式授权分支
- 修改 `src/study_route/activities/chat_visibility.py` `runtime_visibility`
- 修改 `src/study_route/api/chat_history.py` 会话与回放
- 修改 `src/study_route/runtime/gateway.py` `_scope`、`_send`、`publish`
- 新建 `tests/test_library_revocation.py`
- 测试 `tests/test_chat_context.py` 历史回归

**Interfaces:**

- 消费任务 4 的 `Pin` 和 `check`，任务 5 的目录与检索。保留 `ChatGateway.pin(db, pid, req) -> dict[str,str]` 与 `read_scope(db, pid, tid, editions) -> tuple[dict[str,str], str | None]`。
- `chat_context.py` 增加 `checked_library_scope(db: DB, pid: str, tid: str, purpose: str) -> dict[str,str]`，从冻结上下文还原 Pin 并调用统一校验。`ChatGateway` 提供当前 Policy，旧项目直接授权按原规则校验。

- [ ] 写 `test_no_leak_at_each_boundary`。在固定模型收到规划后、正文发送前、结果发布前、恢复前分别撤权。用唯一文件名、片段和由该资料产生的回答做标记。另测模型选择直接回答、主动检索和空补查。

```python
assert direct_steps == ["plan", "answer"]
assert first_tool == "search_materials" and catalog_calls == 0
assert sent_after_revocation == 0 and published_sources == []
assert all(s not in next_payload for s in (mid, "隐私教材.pdf", "REV-TEXT", "REV-ANSWER"))
assert restored_after_regrant == "blocked"
assert selected_text in reading_payload and neighbor_text not in reading_payload
```

- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_revocation.py`。预期当前按项目和文件白名单重复过滤，冻结和重查不能区分选库与手动撤销。
- [ ] 在一次准入事务中固定 `Pin`，把它写进现有冻结上下文，将版本映射传给既有账本。对库来源使用已生效的用户选择和项目模型策略，不再要求额外逐文件配置。项目直传保留 `--chat-v2-material`，项目模型许可仍由 `--chat-v2-project` 或 `--chat-model-all-projects` 限制。`--chat-private-input-project` 和网页授权各自校验。
- [ ] 将 `model_materials` 的重复判断收回来源分支。读取、已保存结果复用、`_send`、恢复、发布和历史显示均使用同一授权函数。无资料回合绕开库依赖，失去资料外发许可时不向模型提供标题或内容。
- [ ] 按依赖的库、版次和撤销状态过滤历史中的工具记录、引用、回答与摘要。无法拆分的整段舍弃。阅读选段限制到原段，附件和导入不扩大权限。保留模型从第一步决定是否调用工具的现有循环、搜索次数和预算。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_revocation.py tests/test_chat_context.py tests/test_model_history_scope.py tests/test_chat_turn_policy.py tests/test_chat_tool_planning.py tests/test_chat_web_v2.py`。要求本项测试和列出的回归全部通过。
- [ ] 检查本项差异并在专用分支提交。

```bash
git add -- src/study_route/activities/chat_context.py src/study_route/activities/chat_turn.py src/study_route/activities/turn_tools.py \
  src/study_route/activities/chat_visibility.py src/study_route/api/chat_history.py src/study_route/runtime/gateway.py \
  tests/test_library_revocation.py tests/test_chat_context.py
git diff --cached --check
git commit -m "feat: enforce revocation for chat dispatch history and recovery"
```

### Task 8: 开放精确读页，分开文字证据和视觉出处（A5、A6、R4）

**Files:**

- 新建 `src/study_route/materials/pages.py` 精确页与可验证定位
- 修改 `src/study_route/tools/library_tools.py` 注册 `read_material_page`
- 修改 `src/study_route/activities/chat_support.py` 逐字引文与单页出处
- 修改 `src/study_route/activities/chat_visibility.py` 打开引用前校验
- 修改 `src/study_route/activities/chat_context.py` 核对页级出处
- 修改 `tests/test_chat_read_tools.py` 去除同功能测试替身
- 新建 `tests/test_library_pages.py`

**Interfaces:**

- 依赖任务 4 的版本映射和任务 5 的 `definitions`。工具参数 `read_material_page(material_id: str, page: int, view: Literal['text','image']='text')`，禁止额外字段和用户指定版次。
- `pages.py` 提供 `read_page(db: DB, editions: dict[str,str], mid: str, page: int, view: str) -> dict`。返回现有 `refs` 与 `information`。`information.page_ref` 保存 `material_id, version, page, view`，由服务端构造。

- [ ] 写 `test_registered_reader_returns_exact_page_only`，从正式注册表调用。三页分别使用不同标记。覆盖 0、负数、布尔值、越界、跨库猜 ID、选段模式与无文字扫描页。另测模型伪造页码或引文。

```python
assert visible_names.count("read_material_page") == 1
assert info["page_ref"] == {"material_id": mid, "version": ver, "page": 2, "view": "text"}
assert "P2" in text and "P1" not in text and "P3" not in text
assert len(refs) <= 5 and len(payload) <= 16000
assert scan_refs == [] and not fabricated_quote_accepted
assert "read_material_page" not in fixed_selection_tools
```

- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_pages.py`。预期目前读页只存在于测试注册表。
- [ ] 在 `pages.py` 从已授权版本的页结构取精确页。索引从 1 起，页码严格整数。不可用、越界或无文字明确返回对应状态，禁止截取邻页。文字用已存在的段落定位，超长时只返回可核验部分并标注截断。
- [ ] 注册 `channel='read'`，经 `execution.read_tool` 只读。图像请求只生成由服务端校验的页描述，不在数据库事务中渲染、联网或写像素。无有效库、固定选段或越权时禁止扩读。
- [ ] 文字引用继续核验原文。页级出处只接受本回合已完成且已复核的页记录，不伪造 passage_id。让测试用例改用生产定义，保留任意新增只读工具可注册的扩展性测试。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_pages.py tests/test_chat_read_tools.py tests/test_chat_support.py tests/test_turn_evidence.py`。要求本项测试和列出的回归全部通过。
- [ ] 检查本项差异并在专用分支提交。

```bash
git add -- src/study_route/materials/pages.py src/study_route/tools/library_tools.py src/study_route/activities/chat_support.py \
  src/study_route/activities/chat_visibility.py src/study_route/activities/chat_context.py tests/test_chat_read_tools.py \
  tests/test_library_pages.py
git diff --cached --check
git commit -m "feat: register exact page reads with verifiable source locations"
```

### Task 9: 按需发送单页图像，沿用原有预算和取消逻辑（A4、A6、R4）

**Files:**

- 新建 `src/study_route/agent/vision.py` 接收方与页请求
- 修改 `src/study_route/materials/pages.py` 彩色单页渲染
- 修改 `src/study_route/materials/ocr.py` 复用 PDFium 锁与旋转裁剪
- 修改 `src/study_route/agent/chat_model.py` `ChatModelGateway.stage`
- 修改 `src/study_route/agent/turn_gateway.py` `request_json` 多模态载荷
- 修改 `src/study_route/agent/model.py` `complete` 传输
- 修改 `src/study_route/activities/chat_turn.py` `_stage`、`_finish`
- 修改 `src/study_route/activities/chat_settings.py` 保存启用意愿
- 修改 `src/study_route/api/chat_settings.py` 能力和接收方摘要
- 修改 `src/study_route/app.py` 模型配置装配
- 新建 `tests/test_library_vision.py`

**Interfaces:**

- 任务 8 的 `page_ref` 仅从已完成的可信读记录取得。`pages.render_page(root: Path, mid: str, version: str, page: int) -> bytes` 只在复核通过后调用。
- `vision.py` 定义 `route(main_can_see: bool, configured: bool, enabled: bool) -> Literal['main','separate','unavailable']` 和 `describe(execution: Execution, page_ref: dict, slot: int) -> dict`。返回解读、页级出处和状态。
- 沿用 `Execution.model(step, invoke, *, max_tokens=None, authorized=None) -> dict`。`GET/PUT /api/settings/vision` 仅暴露 `main_can_see, configured, recipient, enabled`，可写字段仅 `enabled`。

- [ ] 写 `test_exactly_one_visual_recipient_and_safe_resume`。用两个本地固定服务捕获实际 HTTP 载荷，PDF 第二页用独特色块，解码检查。分别覆盖主模型看图、另配视觉、均不可用、路由变更、取消、超预算和发送已发生但结果未知。

```python
assert main_image_pages == [2] and secondary_calls_when_main_visual == 0
assert auxiliary_image_pages == [2] and main_text_only_images == []
assert secondary_prompt_excludes_history and interpretation_ref["page"] == 2
assert unavailable_image_requests == 0 and unknown_result_resends == 0
assert all(marker not in stored for marker in ("data:image/", png_base64, fake_api_key))
assert remaining_calls_after_aux == remaining_calls_before_aux - 1
```

- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_vision.py`。预期当前聊天传输只构造文字消息。
- [ ] 在服务端读取 `ZHIBU_CHAT_MODEL_VISION=1` 及可选 `ZHIBU_VISION_MODEL`、`ZHIBU_VISION_MODEL_BASE_URL`、`ZHIBU_VISION_MODEL_API_KEY`。独立视觉默认关闭。接收方变更使旧同意失效，密钥不得出现在设置响应。
- [ ] 复用原件校验、PDFium 锁与几何变换，生成阅读器对应的单页彩色图。沿用最大边 2400 像素，保持原 OCR 灰度路径。图片原件仅允许其第 1 页。图像内容只出现在临时传输载荷中。
- [ ] 由模型适配层根据可信单页请求选择接收方。主模型能看图就仅在下一次需要图像的阶段发送该页。独立解读以稳定的 `vision.<slot>` 调用 `Execution.model`，只传必要问题与单页，向主模型交回文字解读及出处。无视觉给出明确限制，不静默改发别家。保持现有 `max_searches=2` 和 `max_model_calls=8` 上限，不为视觉另开额度。
- [ ] 把接收方、启用状态、版本、预算、取消和授权接入准备、发送及恢复检查。已完成解读只重用已核验的结果，未知发送结果沿用 `external_result_unknown`。检查点与日志不得保存图片。若现有 `ToolResult`、`ToolExecution` 或公共工具协议无法表达所需行为，先列出冲突位置、失败测试和最小改动发回确认，保留其他可独立工作的任务。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_vision.py tests/test_chat_stage_ledger.py tests/test_turn_model_gateway.py tests/test_pdf_ocr.py tests/test_library_revocation.py`。要求本项测试和列出的回归全部通过。
- [ ] 检查本项差异并在专用分支提交。

```bash
git add -- src/study_route/agent/vision.py src/study_route/materials/pages.py src/study_route/materials/ocr.py \
  src/study_route/agent/chat_model.py src/study_route/agent/turn_gateway.py src/study_route/agent/model.py \
  src/study_route/activities/chat_turn.py src/study_route/activities/chat_settings.py src/study_route/api/chat_settings.py \
  src/study_route/app.py tests/test_library_vision.py
git diff --cached --check
git commit -m "feat: route authorized page images through budgeted model calls"
```

### Task 10: 实现本机手动同步，关闭展示环境的目录读取（A3、A8、R5）

**Files:**

- 新建 `src/study_route/source_library/folders.py` 绑定、路径校验和增量同步
- 修改 `src/study_route/api/source_library_views.py` 绑定与同步路由
- 修改 `src/study_route/materials/sync.py` `register/refresh/poll/main` 的本机读取检查
- 修改 `src/study_route/app.py` 功能配置与状态
- 新建 `tests/test_library_folders.py`
- 测试 `tests/test_source_sync.py` 旧来源绕过检查

**Interfaces:**

- 依赖任务 2 的 `normalize_path` 和 `put`。`folders.py` 定义 `bind(db: DB, lid: str, folder: Path) -> str`、`sync_folder(db: DB, root: Path, lid: str, binding_id: str) -> list[dict]`。
- `ZHIBU_LOCAL_FOLDERS=0` 全面关闭，显式 `1` 启用本机模式。`GET /api/status` 返回 `local_folders_enabled`。`POST L/folders` 绑定，`POST L/folders/{binding_id}/sync` 手动同步，`DELETE L/folders/{binding_id}` 只解绑。

- [ ] 写 `test_manual_sync_is_upsert_only_and_demo_cannot_read_host`。在临时源目录先增改、移动和删除，再加入指向目录外的链接。切换展示配置后，分别尝试新旧 HTTP、命令行和轮询入口，监视实际文件打开次数。

```python
assert imported_paths == {"章一/a.pdf", "章二/a.pdf"}
assert old_copy.exists() and outside_file_reads == 0
assert not status["local_folders_enabled"]
assert bind_http.status_code == sync_http.status_code == 403
assert demo_host_reads == 0 and browser_folder_upload.status_code == 200
```

- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_folders.py`。预期没有库级文件夹绑定，旧来源刷新会隐藏消失的文件。
- [ ] 在 `folders.py` 统一判定本机能力，默认关闭。通过受信的本机配置 `ZHIBU_LOCAL_FOLDER_ROOTS` 限定用户选定的根目录，用系统路径分隔符拆分，未配置时拒绝绑定。拒绝越界链接及未授权的服务器路径。新增库级绑定只记录关系，展示配置在解析路径或访问目录前拒绝。
- [ ] 按相对路径逐项调用 `put`，不执行旧的全量停用，保留消失的文件。处理重名、移动、部分失败和手动删除后重新同步。删除库时清除其绑定。不得自动注册后台刷新。
- [ ] 对旧 folder 类型的注册、刷新、轮询和 CLI 使用同一开关，保留仍受支持的非本机来源。展示配置只允许浏览器上传内容及相对路径。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_library_folders.py tests/test_source_sync.py tests/test_library_http.py`。要求本项测试和列出的回归全部通过。
- [ ] 检查本项差异并在专用分支提交。

```bash
git add -- src/study_route/source_library/folders.py src/study_route/api/source_library_views.py src/study_route/materials/sync.py \
  src/study_route/app.py tests/test_library_folders.py tests/test_source_sync.py
git diff --cached --check
git commit -m "feat: support opt-in local folder sync and block host reads in demo mode"
```

### Task 11: 让用户在真实页面完成管理、选库、看图设置和回源（A1、A3、A5、A6、A7、A8）

**Files:**

- 修改 `web/src/App.tsx` 默认工作区入口
- 修改 `web/src/materials/LibraryPage.tsx` 个人库和工作区分配
- 修改 `web/src/materials/ChatLibrarySelection.tsx` 三态
- 修改 `web/src/materials/libraries.ts` 数据与请求
- 修改 `web/src/materials/MaterialUpload.tsx` 批量和文件夹上传
- 修改 `web/src/materials/MaterialPane.tsx` 精确版次
- 修改 `web/src/materials/SourceLink.tsx` 文字与视觉出处
- 修改 `web/src/study/ChatHome.tsx` 首次会话
- 修改 `web/src/study/ChatThread.tsx` 会话恢复
- 修改 `web/src/study/ActivityDesk.tsx` 选段与附件
- 修改 `web/src/study/chatSubmission.ts` 提交
- 修改 `web/src/settings/Settings.tsx` 接收方与费用提示
- 修改 `web/src/api/client.ts` 客户端请求
- 修改 `web/src/api/generated.ts` 由脚本生成
- 修改 `web/tests/browser/libraries.spec.ts` 浏览器交互

**Interfaces:**

- 消费任务 6、9、10 的 HTTP 契约及 `local_folders_enabled`。`libraries.ts` 使用 `type LibraryChoice = {mode:'inherit'|'none'|'selected', library_ids:string[]}`，`saveChoice(pid:string, sid:string, choice:LibraryChoice): Promise<LibraryChoice>`。
- `SourceLink` 使用 `material_id, version, page, turn_id`，仅文字引用再附可验证的 `passage_id`。浏览器不构造模型权限或填入服务器密钥。

- [ ] 在 Playwright 写 `workspace defaults and explicit off survive reload` 及 `folder upload and confirmed delete show exact impact`。用浏览器选择文件夹、切换工作区、清空选择和刷新。另测展示配置下的本机入口及视觉开关。

```typescript
await expect(page.getByRole('button', {name: '不用资料库'})).toBeVisible()
await expect(page.getByText('关联本机文件夹')).toHaveCount(0)
expect(paths).toEqual(['第一册/a.pdf', '第二册/a.pdf'])
expect(deleteCallsBeforeConfirmation).toBe(0)
await expect(page.getByText('原版本已不可用')).toBeVisible()
expect(openedPage).toMatchObject({material_id: mid33, version, page: 2})
```

- [ ] 运行 `(cd web && npm run test:browser -- libraries.spec.ts)`。预期旧界面没有独立工作区的个人库选择及批量删除影响提示。
- [ ] 运行 `(cd web && node scripts/check-api.mjs --write)`。从新生成类型实现客户端。首次进入使用服务端默认工作区，切区隔离缓存。会话以服务器保存的三态恢复，保存成功后才提交消息，保存失败不沿用错误选择。
- [ ] 个人库页支持新建、分配、独立设置默认多选、批量与 `webkitRelativePath` 目录上传、逐项结果、绑定与同步。上传前展示共用区，删除前取影响预览并明确永久删除、无回收站、外部原件不变及再次同步可能导入。取消不能发删除请求。
- [ ] 聊天显示实际选中范围及授权含义。设置页展示视觉接收方和额外费用，关闭时仍支持文字。引用按任务 6 的 URL 打开准确版次。选段、导入、附件不写入资料库。展示配置隐藏本机入口，保留浏览器文件夹上传。
- [ ] 运行 `(cd web && npm run check && npm run test:browser -- libraries.spec.ts)`。要求本项测试和列出的回归全部通过。
- [ ] 检查本项差异并在专用分支提交。

```bash
git add -- web/src/App.tsx web/src/materials/LibraryPage.tsx web/src/materials/ChatLibrarySelection.tsx \
  web/src/materials/libraries.ts web/src/materials/MaterialUpload.tsx web/src/materials/MaterialPane.tsx \
  web/src/materials/SourceLink.tsx web/src/study/ChatHome.tsx web/src/study/ChatThread.tsx \
  web/src/study/ActivityDesk.tsx web/src/study/chatSubmission.ts web/src/settings/Settings.tsx \
  web/src/api/client.ts web/src/api/generated.ts web/tests/browser/libraries.spec.ts
git diff --cached --check
git commit -m "feat: manage shared libraries and per-chat choices in the workspace"
```

### Task 12: 从真实请求验收，一次移除旧入口并交接（A1–A10、R1–R5）

**Files:**

- 修改 `src/study_route/app.py` 移除旧初始化、路由和上传分支
- 修改 `src/study_route/activities/chat_context.py` 移除旧成员依赖
- 修改 `src/study_route/activities/chat_turn.py` 移除旧入口引用
- 修改 `src/study_route/api/chat_history.py` 移除旧会话关联
- 移除 `src/study_route/materials/knowledge.py` 旧项目库成员实现
- 移除 `src/study_route/api/knowledge_views.py` 旧路由
- 修改 `README.md` 运行方式与展示开关
- 新建 `docs/superpowers/source-library-progress.md` 基线、验收及回退记录
- 移除 `tests/test_knowledge_workflow.py` 将已有真实请求演练迁到新文件
- 新建 `tests/test_source_library_workflow.py` 复用原 CLI、固定模型与真实 HTTP

**Interfaces:**

- 依赖任务 1–11。用旧测试中的 `cli(tmp_path, endpoint, *flags)`、`submit` 和 `finish` 驱动真实服务，模型服务绑定 `127.0.0.1`。固定模型逐次记录收到的主模型和视觉模型请求。
- 走 `POST P/runs/activity`、`GET P/runs/activity/receipts/{request_id}`、`GET /api/v2/projects/{pid}/turns/{tid}`、`GET P/chats/{sid}` 及任务 6 原页 URL。保留启动、取消和重启恢复流程。

- [ ] 先复制原真实请求测试中的固定服务和其他入口用例到新文件。新增 `test_v3_from_workspace_to_page_two` 与 `test_removed_routes_are_unreachable`，前者走完整流程，后者检查旧项目建库、挂成员和项目上传附带库参数已经失效。此时保留旧模块。

```python
assert (ref["material_id"], ref["version"], ref["page"]) == (mid33, expected_version, 2)
assert ref["quote"] in opened.text and receipt["run_id"] == tid
assert "PRIVATE-33" not in packets and "private-33.txt" not in packets
assert disabled_after_restart and ordinary_chat_ok and attachment_ok and imported_chat_ok
assert exact_selection_only and project_study_ok
assert old_create.status_code in (404, 405)
assert not old_membership_route_exists
```

- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_source_library_workflow.py`。预期旧入口可达，清理断言失败。其余差异逐项定位后再移除旧代码。
- [ ] 在临时目录下，用 `activity='chat'`、独立 `request_id`、稳定 `session_id` 和 `prompt='Find quartzsignal'` 提交，先沿用真实客户端默认工具选择。完整复现 A1–A9，包含强制失败、取消、重启和模拟外发禁用。页面模拟用例只能补充这组真实 HTTP 检查。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_source_library_workflow.py -k 'not removed_routes'`。要求新入口、普通聊天、附件、导入、选段、项目学习都通过，且直接查看版本页、模型请求体和数据库计数符合设计。
- [ ] 通过后一次删除上述三个旧文件及残留导入、旧表初始化、成员查询、旧项目库路由和上传钩子。旧库参数明确拒绝，保留项目专用上传，移除为旧路由写的前端调用。用 `(cd web && node scripts/check-api.mjs --write)` 刷新类型。
- [ ] 运行 `git grep -nE 'knowledge_routes|knowledge_members|materials[.]knowledge|from study_route.materials import knowledge|chat_library_selections' -- src web/src tests`，应无旧引用。审查 OpenAPI 确认新接口唯一，项目学习所需路径仍在。
- [ ] 按下方清单对完整差异做独立代码审查。修复后复测，并在 README 写明空目录启动、模型选择生效条件、本地同步和展示禁用示例，不写私有对照材料。
- [ ] 运行 `.venv/bin/python -m pytest -q tests/test_source_library_workflow.py && make check && make e2e`。要求本项测试和列出的回归全部通过。
- [ ] 在进度文档记录逐项结果、验证时的基线与差异、未测项、审查意见、修复记录、回滚点与下一步。最终提交号在提交后写入交接回复。
- [ ] 检查本项差异并在专用分支提交。

```bash
git add -- src/study_route/app.py src/study_route/activities/chat_context.py src/study_route/activities/chat_turn.py \
  src/study_route/api/chat_history.py src/study_route/materials/knowledge.py src/study_route/api/knowledge_views.py \
  README.md docs/superpowers/source-library-progress.md tests/test_knowledge_workflow.py \
  tests/test_source_library_workflow.py web/src/api/generated.ts
git diff --cached --check
git commit -m "refactor: retire project library paths after end-to-end verification"
```

## 验收与回滚清单

**独立审查**　使用 `superpowers:requesting-code-review` 查看从 `b261422` 到候选的完整改动，把尚未提交的清理差异和新增文件一并提供给审查者。按下面三条实际调用链给出文件、函数、发现的问题和对应测试。

- [ ] 追踪目录、搜索、读页、PDF 预览及旧引用打开。确认每条路径先经过 `source_library.scope`，原件与段落查询只在 `materials`，按范围过滤发生在排序前，工具和路由没有另写一份 SQL 或授权条件。
- [ ] 追踪关闭、换版、解除关联、禁用视觉、取消和重启。检查冻结范围、模型实际收到的载荷、回执、账本及下一轮历史。撤权后不得重新启用旧请求，图片不可持久化。
- [ ] 在测试中注册一个额外只读工具，验证无需修改 `decide_tools` 或按名称增加特例。核对现有工具调用预算、原有检索评测入口和普通聊天全都保留。审查意见要说明新增一种资料读取方式究竟要改哪几处。

**验证证据**　使用 `superpowers:verification-before-completion`。在实际执行当次保留各命令的退出码和通过、失败、跳过数。`make check` 覆盖 Python 格式、静态检查、测试和前端类型、构建。`make e2e` 运行离线浏览器流程。禁止 `make acceptance` 和 `--real-model`。若缺 Chromium，先核对本机 Playwright 依赖。仍无法运行则单列浏览器未验项，保留真实 HTTP 成果。香港实机部署、真实模型效果及费用不在此次验收范围。

| 设计验收 | 主要证据 | 对应任务 |
| --- | --- | --- |
| A1、A2 | 两次启动的选择、受管原件与索引计数、跨区引用 | 1–4、11、12 |
| A3、A7 | 文件清单、失败注入、旧版回源、清理前后计数与外部原件摘要 | 2、3、6、10 |
| A4、A9 | 撤权前后固定服务实际收到的请求、重启后会话和原有入口回归 | 4、7、9、12 |
| A5、A6 | 第 33 份第 2 页的 HTTP 响应与引用、单页解码、取消恢复账本 | 5、6、8、9、11、12 |
| A8 | 展示配置下接口与 CLI 拒绝记录、浏览器目录上传结果 | 10、11 |
| A10 | 旧路由缺失断言、模块引用扫描和三条独立审查结论 | 12 |

- [ ] 提交后运行 `git status --short --branch`、`git diff --check "$base" HEAD`、`git diff --stat "$base" HEAD`、`git log --oneline "$base"..HEAD`。确认工作树干净，变更都与本次迁移相关。交接列出确切基线、候选提交、运行条件和未实测项。只留本地候选。
- [ ] 若需回退，停止本次独立测试实例。只核验文档时使用实施前记录的文档提交。要恢复产品基线时用 `git worktree add --detach ~/worktrees/study-route/source-library-rollback "$base"` 创建独立目录，路径已存在则先核实，不能覆盖。用旧代码和对应的隔离数据目录启动。保留候选和故障现场，不对用户工作树执行重置或清理。

**完成条件**　A1–A10 均有明确证据，关键失败已修复，未实测项单列。若原页不能核对、授权可绕过、公共工具契约需变更且未确认，或操作将触及真实资料，先记录具体冲突并停止对应动作，不能标记迁移完成。
