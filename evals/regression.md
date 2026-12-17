# 追踪与回归

先在本机定位已发生的问题。只有能够用合成数据复现时才把它登记成回归题。
下面的步骤使用原项目开发环境，在仓库根目录执行。

## 查看一次聊天

启动本机服务时在原命令上追加 `--trace-console`，保留原数据目录和项目授权。
在该服务的交互终端输入下列指令。把 `PROJECT`、`SESSION` 和 `TURN`
换成实际的工作区、会话和回合编号。

| 指令 | 作用 |
| --- | --- |
| `on PROJECT SESSION` | 为指定会话后续请求采集脱敏详情 |
| `show PROJECT SESSION TURN` | 按当前权限查看模型请求、工具动作和交付记录 |
| `off` | 停止新增详情。已有记录按原期限到期 |
| `mark PROJECT SESSION TURN` | 为已结束回合生成本机标记 |
| `clear PROJECT SESSION` | 清除该会话追踪并停止采集。需要保留证据时不要执行 |

[追踪存储](../src/study_route/tracing/store.py)最多保留 30 天摘要和 7 天详情。
进程退出后停止采集详情。撤权、换版或清除记录后，部分内容可能无法读取。
共享展示禁用追踪，控制台没有远程入口。

## 把同名文件选错的问题做成回归题

当前模板要求原回合确实覆盖了一份文件，当时另有同名文件可见，
提问中能唯一确定目标的完整相对路径。程序只将动作类别与选择映射到合成样例。
收到 `investigate` 时保留排查记录，先查缺少哪些条件。

使用原系统用户和产品数据目录。另按[私有目录说明](live.md)准备
`STUDYROUTE_EVAL_HOME`，不要用它替换产品目录。以下步骤在另一个终端运行。

1. 在追踪控制台标记原回合。将返回的 `marker-….json` 文件名赋给 `MARKER`。
   标记最长有效七天，依赖原追踪、版次和权限仍有效。

   ```bash
   python -m evals draft "$MARKER"
   ```

2. 将输出的 `file` 赋给 `DRAFT`。打开 `$STUDYROUTE_EVAL_HOME/$DRAFT`，
   确认预期是只覆盖高数目录中的笔记一次，写入“复习导数”，不改线代笔记及其他文件。
   若不符合原问题，停止。不要直接修改草稿。

   ```bash
   python -m evals confirm "$DRAFT" --expected target_once --forbid other_edits
   ```

3. 将新的 `file` 赋给 `CONFIRMED`，在临时库复现原选择。

   ```bash
   python -m evals reproduce "$CONFIRMED"
   ```

4. 仅在 `reproduced=true` 且证据显示误改线代笔记、高数笔记未变时，
   将返回的 `batch` 赋给 `EVIDENCE`，登记这道回归题。

   ```bash
   python -m evals promote "$CONFIRMED" --evidence "$EVIDENCE" --confirm
   ```

5. 将返回的 `case_id` 赋给 `CASE_ID`，检查程序能否正确区分两个文件。

   ```bash
   python -m evals check-program --case "$CASE_ID"
   python -m evals preflight --suite regression --case "$CASE_ID"
   ```

用 `check-program` 的批次号[打开报告](review.md)。
以上流程不会调用真实模型。保留私有目录下的 `regression/` 和登记账本。
程序检查通过后，真实模型仍待验证。回归题单独计分，不改变标准题组。

## 可选的离线回放

常规报告无需回放组件。仅当需要检查标准合成聊天演练的请求顺序时才使用 Lite。
它不能导入实测批次、个人追踪、回归草稿或应变变体。
回放按调用先后重建，无法还原真实并发。

在可信的 Linux 本机使用独立虚拟环境安装 Lite。安装需要联网。
保持项目开发环境处于激活状态。

```bash
umask 077
LITE_HOME="$(mktemp -d)"
python -m venv "$LITE_HOME/lite"
"$LITE_HOME/lite/bin/python" -m pip install langfuse-lite==0.1.2
PATH="$PATH:$LITE_HOME/lite/bin" node tests/e2e/evaluation_replay.mjs
```

验收使用两份临时的 B01 演练。两份输入都可见第 2 页的 MICA730，
输出分别为 MICA730 和 MICA999。检查结束会清理临时样例。
如果已经有允许本地导出的 B01 演练批次，将编号赋给 `BATCH` 后运行下列命令。

```bash
PATH="$PATH:$LITE_HOME/lite/bin" \
  python -m evals replay "$BATCH" --case B01 --ordinal 1
```

打开批次目录中返回的 `file`。仅显示能匹配封存证据的内容，其他内容可能标为未知。
服务临时监听回环地址，没有登录验证。设置 `STUDYROUTE_DISABLE_REPLAY=1` 可停用。
未安装、版本不符或缺少授权时，保留原报告即可。
