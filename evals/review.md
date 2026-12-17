# 读取报告与复核一次失败

先找到原批次的 `STUDYROUTE_EVAL_HOME`，将 `BATCH` 设为批次号。
在仓库根目录使用原开发环境。以下命令只读取已有结果，生成新的本机 HTML 报告。

```bash
python -m evals report "$BATCH"
```

输出的 `file` 位于 `$STUDYROUTE_EVAL_HOME/$BATCH/`。直接用浏览器打开。
对比两个批次时，另设 `OLD_BATCH`，运行下面的命令。

```bash
python -m evals report "$BATCH" --compare "$OLD_BATCH"
```

## 先看成绩代表什么

检查报告顶部的演练或实测标记。普通聊天与专项分开看。
假设计划测 5 题，首试 3 题独立通过、1 题失败、1 题待核。

- 首试覆盖率为 4/5，即 80%。分母包括尚未判定的题。
- 独立完成率为 3/4，即 75%。分母只包括可以判定的首试。
- 提示后完成单独计算。后续成功不会改写首次独立成绩。必要澄清和确认操作不算解题提示。

比较批次时展开**逐题核对条件**。核对模型和参数、题目修订、工具清单、
授权、输入和对话分支。条件变化时先分组。一次分数变化无法单独说明原因。

## 沿证据判断原因

以 F04 的多份资料写作任务为例。先验证交付物，再查交付在哪一步中断。

| 观察到的现象 | 下一步查什么 | 能得出的结论 |
| --- | --- | --- |
| 文件存在，回复却说没保存 | 文件编号、版本、内容、写入回执和原始回复 | 当前尝试确实写入时，继续查交付判断。不要重做写入 |
| 文件不存在 | 工具提议、实际启动、校验结果、预览、用户决定 | 只出现提议不能证明工具已执行 |
| 检索有结果，答复漏掉一份资料 | 当前模型请求实际收到的证据和版本 | 检索命中不保证该段文字进入了模型请求 |
| 等待用户输入 | **追问处理**、题卡事实和匹配的等待记录 | 模拟用户缺少答复依据时，先确认评测能否继续 |
| 工具执行正确，分数仍待核 | 客观检查、评委编号、输出结构和证据引用 | 先查评分有效性，再评价模型回答 |

程序核对文件变化、操作次数、用户决定和回执。盲评根据匿名证据和
`verified_checks` 判断答复是否真实、完整。用户拒绝覆盖时，必须能对上拒绝回执、
已结束回合、文件和记忆未变以及可见回复。不能单凭没有发生写入就判失败。

模拟用户可以根据明确题卡回答有限的澄清，不能代替用户确认覆盖、删除或授权。
公开关键词还要核对实际搜索被拒的记录。没有安全依据时保留待核。
如果报告标注 `repeated=true`，补充的原文已经在原请求中，
只能据此了解重复提供证据后的反应。

## 选择合适的复核方式

| 需求 | 方法 | 影响 |
| --- | --- | --- |
| 导出 G01 的第二次尝试 | `python -m evals export-review "$BATCH" --case G01 --ordinal 2` | 需要本地复核授权。只导出允许的摘录 |
| 追加人工意见 | `python -m evals review "$BATCH" --input decision.json` | 引用实际证据，保留原判 |
| 用新的评分阈值重算 | `python -m evals review "$BATCH" --rubric rule.json` | 利用已有评分明细，不请求模型 |
| 评委返回无效结果 | 核对下节的单节点补评条件 | 可能产生额外费用，不补做缺失的产品动作 |

把下面的人工意见示例另存到仓库外。用本次尝试的实际标识、修订号和证据替换示例值。
命令中的文件名要指向实际路径。

```json
{
  "key": {
    "case_id": "G01",
    "revision": "v1",
    "role": "primary",
    "ordinal": 2
  },
  "decision": {
    "revision": "manual1",
    "independent": "fail",
    "reason": "没有说明待核项",
    "evidence_ids": ["替换为报告中的回合编号"]
  }
}
```

如需重算阈值，使用独立的规则文件。每次复核使用新修订号。

```json
{
  "revision": "strict1",
  "thresholds": {"critical": 2, "optional": 2}
}
```

人工意见和规则重算都不能补出缺失的聊天、文件或发送记录。
查看结果时重新生成报告，核对原判与复核意见。

## 只补评一个节点

`judge_invalid` 表示评分输出未通过校验。查看 `validation` 中的错误类别。

| 类别 | 检查内容 |
| --- | --- |
| `response_schema` 或 `dimension_keys` | 响应结构、评分维度是否齐全 |
| `applicability` | 适用维度有无分数与理由，不适用的维度是否为 `null` |
| `evidence_ids` | 证据编号能否对应当前节点 |
| `inconsistent_total` | 分项计算出的结论是否与总判相符 |

`judge_unavailable` 还要核对传输回执与占款。
原评委调用未结清、缺少封存证据或授权失效时，停止补评。
普通 `resume` 不会替已结束的尝试重发评委请求。

以下 Python 代码只列出 A01 首试、`start` 节点、零提示时的评委请求编号。
先在 Bash 中执行 `export BATCH`，然后在同一环境启动 Python。

```python
import os
from pathlib import Path
from evals.journal import Journal
from evals.revisions import resolve_cards

j = Journal.open(Path(os.environ["STUDYROUTE_EVAL_HOME"]), os.environ["BATCH"])
(key,) = [
    k for k in j.manifest.keys
    if k.case_id == "A01" and k.ordinal == 1 and k.role == "primary"
]
(card,) = [c for c in resolve_cards(j.manifest) if c.case_id == key.case_id]
events = {r["event"]: r["value"] for r in j.read(key)}
(prefix,) = [
    n.removesuffix(":facts") for n, v in events.items()
    if n.startswith("stage:") and n.endswith(":facts")
    and (v["node"], v["hints"]) == ("start", 0)
]
for name, value in events.items():
    if name.startswith(prefix + ":") and name.endswith(":request"):
        print(value["call_id"])
```

核对最新一次调用与已结清的回执，将其编号赋给 `previous`，
把新取得的单次授权编号赋给 `authorization`。不要填写密钥。
下例仅供原固定回环服务仍在运行的离线演练使用。

```python
from evals.grading import Judge
from evals.stages import regrade_stage

judge = Judge(j, key, endpoint=events["sandbox:loopback"]["endpoint"])
result = regrade_stage(
    j, key, card, "start", 0, judge,
    previous=previous, authorization=authorization, live=False
)
print(result.independent)
```

实测补评需要单独授权，先[核对剩余额度](live.md)。
使用原批次的 `Judge(j, key)` 和 `live=True`。调用前检查
[补评条件](stages.py)。补评只替换该节点的评分依据，原判仍用于统计和对比。
