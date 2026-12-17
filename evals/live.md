# 运行真实模型评测

每次 `run --live` 都会创建新批次。要继续一个中断的批次，先对账。
只想知道某题为什么失败时，先[查已有报告](review.md)。

## 准备私有目录

在仓库根目录激活开发环境。仅在首次建立评测环境时创建目录。
以下示例假定仓库和产品数据各自位于主目录的独立子目录。
后续查询和恢复必须用同一个 `STUDYROUTE_EVAL_HOME`。

```bash
source .venv/bin/activate
umask 077
export STUDYROUTE_EVAL_HOME="$(mktemp -d "$HOME/studyroute-eval.XXXXXXXX")"
PROFILE="$(mktemp "$HOME/studyroute-profile.XXXXXXXX")"
cp evals/profile.example.json "$PROFILE"
printf '%s\n' "$STUDYROUTE_EVAL_HOME" "$PROFILE"
```

记下两个路径。测评根目录保持私有且初始为空，首次建批会写入标记。
不要将它指向仓库、产品数据、个人主目录本身或符号链接。
配置文件放在测评目录外，凭据仅由 `key_env` 指定的环境变量提供。

## 填写配置

按[配置定义](profile.py)修改私有副本。只有明确获准实测时才将 `mode` 设为 `live`。
只使用合成材料。以下配置彼此独立。

| 字段 | 需要填写或核对的内容 |
| --- | --- |
| `primary`、`simulator`、`control`、`judge` | 主测、模拟用户、对照、盲评的 `channel`、`endpoint`、`model`、已知实际型号 `model_id`、`capabilities` 和 `key_env` |
| `bounds` | 可核查的 `source` 及单次计费上限 `input`、`output`。不要用样例平均值代替上限 |
| `price` | `version`、`source`、带时区的 `valid_from` 和 `valid_until`、`currency`、`fx_cny`。每百万 token 的 `input`、`output`、`cached_input`、`peak_input`、`peak_output` 和每次附加费 `extra` 用十进制字符串 |
| `grants` | 每条记录包含题号 `case_id`、`revision`、`role`、`purpose`、允许的 `refs` 和接收方摘要 `recipient` |

聊天主测、对照和补证都要通过[原生工具检查](capabilities.py)。
核实 `round_trip`、`direct_answer`、`rejection`、`usage` 和 `cancellation`。
聊天还使用 `json_object`。专项主测与对照需要 `json_schema`。
请按实际验证结果声明能力。仅填写名称不能使产品接受未登记的线路。

从预检结果的 `roles` 里核对各模型的接收方。授权组合为 `primary/answer`、
`control/answer`、`simulator/simulate`、`judge/grade`、
`probe/verify` 和 `export/review`。补证使用主测线路，但需要单独授权。
本机导出不调用模型。将私有配置的 `Path` 传给 [load_profile](profile.py)，
再调用返回对象的 `recipient("export")` 取得本地导出的接收方摘要。
SMOKE 使用 `v1`、`primary/answer` 和空的 `refs`。
模型、地址、题目修订或资料引用变化时，核对对应的授权。
例如 F01 的 `fastapi-connection` 与旧引用 `connection` 不能混用。

需要代理时，在私有配置顶层指定 `model_proxy`，例如 `http://127.0.0.1:7890`。
仅适用于远程 HTTPS 实测线路，要求无凭据的本机 HTTP 代理。
评测不继承产品的 `STUDYROUTE_MODEL_PROXY`。预检里的 `model_connection` 显示连接方式。
续测时不能更换代理。

## 预检预算和接收方

为本次工作确定人民币总额度。划出一部分给连接检查，把该数值赋给 `SMOKE_CNY`。
金额使用元，最多六位小数。下列命令只做预检，即使带有 `--live` 也不会发送请求。

```bash
python -m evals preflight --suite smoke --profile "$PROFILE" \
  --live --budget-cny "$SMOKE_CNY"
```

按以下顺序读取[预检结果](preflight.py)。

1. 查看 `missing` 和各角色的 `blocked`。`credential` 检查环境变量是否存在，
   无法证明凭据有效。`native_route` 表示产品未认可该原生工具线路。
2. 核对 `unsupported_peak_price`。当前评测无法为缺少可靠时段凭据的分时价格结算。
   遇到这个原因就停止，不要把峰谷价格改成同一数值来通过检查。
3. 对照 `live_ready`、`covers_worst_case` 和 `cost_micro_cny`。
   100 万微元等于 1 元。`live_ready=true` 只表示具备启动条件。
   评测程序按批次控制开支，跨批次的总额需要另行核算。

默认情况下，v2 批次按最坏情况检查预算。可选的 `"metered": true` 只适用于已发布的
v2 聊天题。连接检查与专项要使用关闭该选项的配置。逐笔模式会先核对所有在用角色，
再为每次发送预留最高费用。额度不足时可能跳过剩余题目。
标准集已经优先排入八道快测题的首次尝试。

## 实际发送请求

**下面的命令可能收费。** 仅在刚才的预检满足授权和预算后运行。
连接检查只验证主模型，其他角色仍要分别核实。

```bash
python -m evals run --suite smoke --profile "$PROFILE" \
  --live --budget-cny "$SMOKE_CNY"
```

保留返回的 `batch`，按下节查看账本。有未结请求时先停止。
从授权总额中扣除已花费用和仍占用的预留，将剩余额度赋给 `REMAINING_CNY`。
下面以 F04 为例。先核对预检输出，再决定是否执行第二条命令。

```bash
python -m evals preflight --suite standard --case F04 --profile "$PROFILE" \
  --live --budget-cny "$REMAINING_CNY"
```

```bash
python -m evals run --suite standard --case F04 --profile "$PROFILE" \
  --live --budget-cny "$REMAINING_CNY"
```

如果目标是整个标准集，在预检和实测命令中同时移除 `--case F04`，
重新核对排程和预算。不要把已经执行的单题额度再次分配给整批。

## 对账、恢复和清理

将 `BATCH` 设为原批次号。在原评测环境执行下面的只读查询。

```bash
python - "$BATCH" <<'PY'
import os
import sys
from pathlib import Path
from evals.journal import Journal

journal = Journal.open(Path(os.environ["STUDYROUTE_EVAL_HOME"]), sys.argv[1])
state = journal.snapshot()
print({k: state[k] for k in ("cap", "spent", "held", "paused", "pending")})
PY
```

- `spent` 是已记费用，`held` 是未释放的预留。超时不代表免费。
  若有未决回执、计价冲突或账本暂停，保留整个批次和 `journal.sqlite3`。
- 如果排程中断，先执行 `python -m evals report "$BATCH"`。
  只有原授权仍有效、费用已核清、代码和配置仍匹配时才能继续。恢复可能再次付费。

```bash
python -m evals resume "$BATCH" --profile "$PROFILE" --live
```

退出码 0 表示排程完成，1 表示未完整结束，2 表示输入或启动条件不满足。
完成排程不等于全部通过。旧账本缺少原始预算凭据时只读查看，不要修改数据库续测。

确认批次停用、结清且不再需要复核后，再单独处理该批次。保留根标记、其他批次、
回归题登记和所需报告。不要清理产品数据目录。
