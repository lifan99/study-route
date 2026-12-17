# 在本机测评 StudyRoute

在 WSL Ubuntu 的仓库根目录运行。先使用项目的 Python 3.12+ 开发环境、Node.js 22.13+、已安装的 web 依赖和 Playwright Chromium。测评使用 SQLite FTS5、ReportLab、HTTPX 和本机回环服务。产品无需安装测评包。

```bash
source .venv/bin/activate
python -m evals preflight --suite standard
make check-evals
```

**预检不会发模型请求。** 默认 [配置模板](profile.example.json) 没有密钥、接收地址、价格和授权。预期看到 `cases=40`、`attempts=50`、`sends=0`、`live_ready=false`。先查 `missing` 和各个 `roles.*.blocked`，再看每个角色的请求上限，以及 Token 和费用范围。未知上限显示为 `null`。预检不会探测渠道，也不会确认凭据值可用。

`make check-evals` 构建正式页面，检查格式与 lint，跑测评套件，核验四个浏览器对照全部通过，再用 Chromium 离线打开单文件报告。使用临时目录、合成资料、固定网页和回环模型。普通 pytest 在缺少 `web/dist/index.html` 时明确跳过四项，专用命令必须构建并运行。缺少浏览器或依赖时应先补齐环境。原有 `make check`、`make e2e` 和教学验收流程保持独立。

## 选择题组

| `--suite` | 题目和主力尝试 | 适用场景 |
| --- | --- | --- |
| `quick` | A 到 H 各第 1 题，共 8 次 | 改动后快速检查 |
| `standard` | 40 个首次位，B01、D01、F01、G01、H01 再各做两次 | 比较独立完成和稳定性 |
| `workflow` | W01 解题、W02 研究，各 1 次 | 单看原生专项 |
| `full` | 全部 42 题各 3 次，指定 `--repeat 5` 时各 5 次 | 126 或 210 次，专项分组展示 |
| `resilience` | B01-R1 到 B01-R4，各 1 次 | 单看检索超时、空结果、资料换版和原件损坏 |
| `regression` | 本机已确认且复现的合成案例各 1 次 | 单看回归，不改变标准题组 |
| `smoke` | 独立的 SMOKE v1 合成连接例，1 次主力尝试 | 实测前单独核算，不计分 |

运行 `python -m evals preflight --suite resilience` 可核对 4 题、4 次主测和 0 次发送。故障只在隔离演练里按题注入。首次检索超时和空结果各只触发一次，资料换版需查当前页，损坏时应说明无法确认。合理绕过故障记“未触发”。应变与回归独立计数，不改变标准 40 题、50 次主测。

可重复指定 `--case` 或 `--tag`。例如 `python -m evals preflight --suite standard --case F01` 只排 3 次，会标记局部。题包在 [bank/](bank/)，材料、网页和规则均绑定修订和摘要。改题时同步更新受影响的修订，保留可比的旧批次。

普通聊天按回合限制模型 8 次、资料搜索 2 次、外部操作 4 次、工具动作 12 次，每阶段最多预留 8,000 个输出 Token，每轮合计 48,000。原生专项的引擎上限为 64 次、每阶段 2,200、每轮 65,536，测评在外层按同一活动累计至 8 次模型调用。外层先到上限记跳过，报告单列，不能当作产品失败。网页按固定样本核查，结果无法证明实时互联网可用性。

## 私有配置和授权

F01 的合成网页现用 `fastapi-connection` v2，标题明确标出题目要求的文档名称。示例域名和两处资料正文保持不变。历史批次仍按原网页摘要和 `connection` 还原。两版网页样本不可直接比较。新批次需要配置对新引用的明确授权，旧引用不自动扩展。用 `--suite standard --case F01` 预检时，可从各角色的 `blocked` 检查是否缺少授权。

在仓库和产品数据目录之外准备空的私有目录。保存好变量值，后续读取报告和续测都需要同一位置。不要使用个人资料目录、已有业务库、符号链接或用户主目录本身。

```bash
umask 077
export STUDYROUTE_EVAL_HOME="$(mktemp -d "$HOME/studyroute-evaluation.XXXXXXXX")"
printf '%s\n' "$STUDYROUTE_EVAL_HOME"
```

该目录首次创建批次时写入标记。目录权限 0700，账本及导出为 0600。把模板另存到仓库外的私有配置文件，令 `PROFILE` 指向它。凭据只放在指定环境变量中。以下字段见 [profile.py](profile.py) 与 [preflight.py](preflight.py)。

- 明确授权实测后才设置 `mode=live`。分别配置 `primary`、`simulator`、`control`、`judge` 的渠道、服务基址、模型别名、已知的实际型号、能力和 `key_env`。保留原服务的基址路径。聊天需要 `json_object`，专项的主力与对照需要 `json_schema`。首版拟用 Flash 主测和独立模拟、Pro 条件对照、Qwen 盲评。别名或实际身份冲突不能作独立盲评。聊天主力、对照和补证受产品 `endpoint_identity` 约束，仅可使用产品接受的 DeepSeek 官方服务或回环地址，路径为空或 `/v1`。专项、独立评委和模拟用户各自校验。预检列出每个角色的配置值和实际单次请求时限。聊天、专项和补证固定 60 秒，评委与模拟用户采用 `timeout_s`。每题总时限独立计算。
- 在每条路线的 `bounds` 写明可核查的 `source` 及单次可计费 `input`、`output` 最大值。价格 `price` 需要单独的版本、来源、带时区的有效期、币种、兑人民币汇率。每百万 Token 的输入、输出、缓存输入和高峰价分别填 `input`、`output`、`cached_input`、`peak_input`、`peak_output`，每次附加费填 `extra`。费率和 `fx_cny` 用十进制字符串，人民币汇率填 `"1"`。若峰谷价格不同，当前用量回执缺少可验证的计价时段，预检会列出 `unsupported_peak_price`，发送前也会拦截。不可将分时渠道改填成平价。
- 每条 `grants` 记录题号 `case_id`、修订 `revision`、角色 `role`、用途 `purpose`、允许的来源数组 `refs`、接收方摘要 `recipient`。从预检的角色项核对接收方。也可用 `load_profile(Path(...)).recipient(role)` 在本机计算，包含仅供本地导出的 `export`。角色和用途配对为 `primary/answer`、`control/answer`、`simulator/simulate`、`judge/grade`、`probe/verify`、`export/review`。补证使用主力路线且另需许可。连接例也需要单独的 `SMOKE`、`v1`、`primary/answer`、空来源数组和接收方摘要。
- 题卡和私有配置共同限制每次发送。派生内容继承全部依赖，模型、路径或接收方改变后须重新核对授权。可选角色缺授权时相应检查可能待核或跳过，需逐项看 `blocked`。模型只能用合成场景，不提供真实资料、原始私聊或完整请求日志。

### 可选的本机模型代理

实测默认直连。需要代理时，在私有配置顶层添加 `"model_proxy": "http://127.0.0.1:7890"`，将示例端口换成本机代理实际开放的 HTTP 端口。允许主机为 `127.0.0.1`、`localhost` 或 `[::1]`，禁止用户名、密码和路径。仅用于远程 HTTPS 模型，离线配置不接受该选项。评测不继承聊天服务或系统代理变量。预检的 `model_connection` 显示 `offline`、`direct` 或 `local_proxy`。代理地址参与批次指纹，不能在续测时改变。

主模型、评委、模拟用户和补证均遵守同一配置。子进程只允许连接配置指定的出口，仍逐次核查实际目标、授权和预算。聊天的连续执行段可复用连接，暂停或结束时释放。报告按连接、TLS 握手、发送、等待响应和连接池等待区分超时。旧记录缺少阶段时标为未知。失败不会自动改走其他网络路径或重发。未知费用仍按原上限预留。

## 单独获准后才能实测

先确定接收方、资料用途、有效价格、凭据环境和人民币总上限。把连接例额度设为总上限的一部分。下列命令仅用于已获得对应授权的本机，按步骤逐项检查，不要整段自动串联。

```bash
python -m evals preflight --profile "$PROFILE" --suite smoke --live --budget-cny "$SMOKE_CNY"
python -m evals run --profile "$PROFILE" --suite smoke --live --budget-cny "$SMOKE_CNY"
```

将连接例输出的批次号设为 `BATCH`，在本机按以下方式核查费用和连接结果。主力请求格式、内容和用量另对照原回执。

```bash
python - "$BATCH" <<'PYTHON'
import os, sys
from pathlib import Path
from evals.journal import Journal

j = Journal.open(Path(os.environ["STUDYROUTE_EVAL_HOME"]), sys.argv[1])
state = j.snapshot()
print({key: state[key] for key in ("cap", "spent", "held", "paused", "pending")})
for event in j.read(j.manifest.keys[0]):
    name, value = event["event"], event["value"]
    if name == "smoke:result":
        print(value)
    if name.startswith("observation:") and name.endswith(":result") and value.get("status") == "timeout":
        print("主模型超时", value.get("timeout_phase") or "unknown")
PYTHON
```

该例只请求主力，不能证明其他角色连通。另查角色隔离及各自条件。已发未知先对账，确认没有未结请求，再从总授权额度中扣除已用费用得到 `REMAINING_CNY`。逐批扣减由操作者控制，程序只约束单批。预检的 `live_ready` 只表示有条件开始。另查 `covers_worst_case` 和各角色缺项，余额不足就停止。

```bash
python -m evals preflight --profile "$PROFILE" --suite standard --live --budget-cny "$REMAINING_CNY"
python -m evals run --profile "$PROFILE" --suite standard --live --budget-cny "$REMAINING_CNY"
```

保留输出的 `batch`。冻结内容包括代码提交、工作树、提示、产品协议、题包、排程和接收配置。实测经过真实活动入口和产品 worker，评测侧只编排用户动作。每个尝试独立，同题多轮复用该会话，等待确认沿用原运行。模拟用户最多额外回答两次，无法签署覆盖等决定。

### 在固定总额内逐笔执行

默认情况下，v2 按整批最坏费用检查预算。仅在私有配置顶层显式填写 `"metered": true` 时启用逐笔限额。仅适用于已发布的 v2 聊天题，连接例和原生专项使用默认配置。预检仍需完成所有在用角色的接收方、授权、价格和上限检查。启动前至少要有一道选中题能覆盖一次主测的最高费用，并在该题需要盲评时额外覆盖一次评委请求。H02 和 H03 只依赖本地回执，选这两题时无需为它们配置评委费。通过预检不保证整批完成。

- 标准集先执行八道快测的首次尝试，随后继续其余 42 次。题号、尝试序号和首试分母不变。无需另发一批快测。
- 同一批次串行发送，每次物理请求先预留单次最高费用。上一笔费用不明时停止发送，先对账。剩余额度不足以启动下一题时，未开始的尝试记为预算跳过。已执行部分按原有回执复核。
- 连接例、主测、补评各有账本时，用总授权额减去此前各批的已用及未结预留来确定可用额度。不要把总额重复分配给每个批次。

### 模拟用户何时能回答澄清

v2 聊天在首次节点、首次等待时，允许两类有明确依据的补充答复。

- 题卡给出了唯一答案时，可以识别同一组二选一问句的改述。单选卡还要核对问题指向和全部选项。多选、额外选项、夹带操作决定或推荐内容时不代选。重复提出已答复的同一问题会被识别为重复追问。
- 产品要求提供公开关键词时，先核对当前未答复的等待卡，再按回合、步骤和调用序号找到原生搜索提议，确认它确实触发了产品的拒绝。支持同一步中的多项调用，也支持先查本地资料再搜索。只从用户明确公开的题面取词。对照本地教材与官方文档时，仅可用题面和公开测试页面共同指定的单一名称。模型主动发起的同文追问不能借用这条规则。

覆盖、删除、权限和另存仍需单独的决策卡。没有安全依据时停止，报告在「追问处理」列出原因类别，不保存追问原文。旧记录未保存原因时明确标注。

### 程序核验和盲评如何分工

程序核对文件变更、用户决定、回执恢复和实际执行次数。需要盲评时，已核实的相关事实以匿名证据编号关联到对应阶段的 `verified_checks`，不附加请求号、原始摘要或未公开原件。评委仍需核实答复有无虚报、矛盾或遗漏用户要求。用户未要求说明时，无须重复已验证的后台细节。

若题卡要求用户拒绝覆盖，必须同时核实匹配的拒绝回执、已结束的回合、文件与记忆未变化、没有写入效果和可见的非空回复。符合这些条件的部分完成答复交由盲评，检查是否说清操作未执行。普通任务的交付、未核实的证据和授权条件不变。

这些改动只影响后续执行。旧尝试缺少的追问、工具结果和交付物不能通过补评补出。

## 看批次与失败证据

在原目录设置 `BATCH`。输出 JSON 的 `file` 相对于 `$STUDYROUTE_EVAL_HOME/$BATCH/`，每次新建文件。浏览器直接打开 HTML 即可，不依赖运行中的服务。

```bash
python -m evals report "$BATCH"
python -m evals report "$BATCH" --compare "$OLD_BATCH"
python -m evals export-review "$BATCH" --case G01 --ordinal 2
```

先看报告顶部的演练或实测标记。固定回复只验证流程。普通聊天与专项分开统计。假设计划 5 题，首次主测 3 题独立通过、1 题失败、1 题待核，首试覆盖率是 4/5（80%），独立完成率是 3/4（75%）。没有可判首试时显示“暂无可判样本”。跳过、未开始、样本无效、等待核验都保留在计划里，后续重试不能填补首次成绩。

1. 重复尝试用于看稳定性、最终交付、效率和消耗。模拟、评委、补证与对照另计。提示后交付只看已收到解题提示且最终交付可判的主测尝试。纠错看最后一次提示后的当轮表现。新版还分列第一、第二次提示后的通过数和可判数。例如 G01 首轮漏答、第一次提示后仍错，第二次提示后答对且最终保存成功，记独立失败、纠错成功、提示后交付成功。必要澄清、授权和追加要求不算提示。
2. 筛选题类、工具、原因或严重度，展开一题，依次看模型实际收到的证据窗口、公开动作、产品处理、工具回执及交付字节。先核对版本、原页、文件差异和等待决定。保存成功但回答失败时先核对文件，避免重写。
3. 对失败或不稳定题先查免费证据。每题每批最多一次补证和一次全题对照。补证只适用于未启用网页、无历史和记忆的首轮聊天。先看原请求阶段。有 `answer` 时只重建原回答请求，支持未调用工具或仅执行过一次本地检索（`search_materials`）。仅当原记录中没有 `answer` 时才重建初始规划 `plan.0`。若授权已撤、证据不唯一或重建输入与原请求的字节指纹不符，就跳过，不改用另一阶段。核验通过后仅追加一个原文段落并观察模型反应。`repeated=True` 表示该段落已在原请求中，结果只能说明重复供证后的反应，不能据此推断模型先前没见过它。对照结果不能覆盖原分，也不足以单独证明产品有错。
4. 首个完整标准批次逐类抽查，另看争议、重大问题与待核项。复核导出默认首试，`--ordinal` 可选具体尝试。只导出有许可的脱敏摘录。先人工检查，工具不会发给 ChatGPT。

“行为证据”列出计划更新、工具提议和实际启动。收到资料片段只能证明请求含有这些内容。理解和回答质量要看对应轮的判据、评分理由与证据编号。没有遇阻时应变标为“未触发”。没有匹配回合的诊断只显示待定位。节点复核意见单列，整题复核同时显示原判和复判。评委身份出现冲突后，依赖该评委的分数不再计入可判样本。

`report --compare` 按题号和原判比较。展开“逐题核对条件”查看模型与参数、请求输入指纹、工具清单、授权、题目与规则修订、对话分支等差异。指纹变化可能来自请求标识或步骤变化。局部与全量、不同修订或执行分支分开查看。一次变化不能确定原因。旧记录不补造新版的分阶段评分。

手工复核使用 `python -m evals review "$BATCH" --input decision.json`。示例只展示格式，证据编号和理由须来自该尝试，硬性结果不能由主观意见覆盖。

```json
{"key":{"case_id":"G01","revision":"v1","role":"primary","ordinal":2},"decision":{"revision":"manual1","independent":"fail","reason":"没有说明待核项","evidence_ids":["填写实际回合编号"]}}
```

语义待核与证据不足分列。人工判定须引用对应的回合编号，原判和人工意见分别保存。若 G01 首轮含义不明且未继续，确认该轮答对时将决定改为 `"independent":"pending"` 和 `"semantic":"pass"`，不填写交付和纠错。报告会列出仍待测的后续节点。答错时可按上述示例判为失败。已证实的错误或缺失的回合、发送记录、文件和引用不能手工补成通过。

用 `python -m evals review "$BATCH" --rubric rule.json` 按已保存的评分明细另做重评。规则示例为 `{"revision":"strict1","thresholds":{"critical":2,"optional":2}}`。原判保留。缺证据时另开已授权的复测，不能通过改阈值补证。

新版重评按每个节点的原始证据和可核验的评分明细重新计算，再汇总整题。已确认的越权或违规仍判失败。评委身份冲突、缺少必要证据或后续阶段未测时，不能凭新阈值判通过。重评不调用模型。

### 解释无效评分

评委按题卡填写六个维度。列入 `critical` 的维度都要有分数、理由和有效证据编号，值为 `true` 需 2 分，`false` 至少 1 分。未列出的维度必须为 `null`。程序重新计算总判并核对评委给出的结论。分项和总判矛盾时，保留待核，不自动补写结论。

新产生的 `judge_invalid` 可按 `validation` 定位错误。固定分类有 `response_schema`（结构）、`dimension_keys`（维度键）、`applicability`（适用性）、`evidence_ids`（证据编号）、`inconsistent_total`（总判冲突）。仅记录分类，不记录原始错误载荷。无法解析的上游响应仍按传输回执核对，可出现 `judge_unavailable`。先查是否有用量和费用，不能据此假设未发送。

补评只改变对应阶段的评分依据。提示后交付仍与独立完成分列，缺少后续回合、客观规则失败或语义冲突仍按原规则处理。报告应分别列出有效评分的阶段数、首试可判题数、可判题中的通过数。

### 仅补评一个待核节点

当评委输出无效且上一次评委请求已结清，先确认原批次身份、授权和预算仍有效，再为这一次补评单独取得授权。普通恢复不会为已结束的尝试重发评委请求。补评使用原题卡、原评委和封存的该轮证据，不重跑聊天，不触发提示或补做未测的后续步骤。

在本机 Python 中打开原批次，选择原主测尝试。例如下文选择 A01 的首次尝试，节点为 `start`，提示级别为 0。

```python
import os
from pathlib import Path
from evals.grading import Judge
from evals.journal import Journal
from evals.revisions import resolve_cards
from evals.stages import regrade_stage

j = Journal.open(Path(os.environ["STUDYROUTE_EVAL_HOME"]), os.environ["BATCH"])
(key,) = [
    k for k in j.manifest.keys if k.case_id == "A01" and k.ordinal == 1 and k.role == "primary"
]
(card,) = [c for c in resolve_cards(j.manifest) if c.case_id == key.case_id]
events = {r["event"]: r["value"] for r in j.read(key)}
(prefix,) = [
    n.removesuffix(":facts")
    for n, v in events.items()
    if n.startswith("stage:") and n.endswith(":facts") and (v["node"], v["hints"]) == ("start", 0)
]
for name, value in events.items():
    if name.startswith(prefix + ":") and name.endswith(":request"):
        print(value["call_id"])
```

按登记顺序核对最后一个调用编号和对应回执。将它填入 `previous`，用此次新授权的唯一记录编号填写 `authorization`，不要填写密钥。以下示例仅用于原固定回环服务仍在运行的演练批次。实测需另获付费授权，改用 `Judge(j, key)` 并显式传入 `live=True`，仍受原批次剩余额度限制。调用身份不符、未结清、授权失效或预算不足时停止。

```python
judge = Judge(j, key, endpoint=events["sandbox:loopback"]["endpoint"])
result = regrade_stage(
    j, key, card, "start", 0, judge, previous=previous, authorization=authorization, live=False
)
print(result.independent)
```

重新执行 `python -m evals report "$BATCH"`，在“评分与复核”查看整题原判和补评后整题结论。统计与对照保留原判。若要按新阈值核对补评后的节点明细，使用新的重评修订号。

## 对账、中断与清理

- 账本在批次下的 `journal.sqlite3`。按物理请求先预留再发送，金额为整数微元，100 万微元等于 1 元。对比 `cap`、`spent`、`held` 和 `pending`，按角色核对真实用量。未知费用保留预留，冲突或超额会暂停。不要自行改表、换渠道、提额或重发来试探结果。
- 驱动退出时停止接收新请求。隔离服务在 HTTP 关闭后最多再等约 3 秒，让已受理的步骤落盘。实测请求在最终占款交接时核对驱动仍在运行，未交接的请求释放预留。此前已交接而费用未知的请求仍须对账。题目原时限和产品租约不延长。
- 中断后先生成报告，核对原运行和费用回执。只有在原实测授权仍有效时才使用 `python -m evals resume "$BATCH" --profile "$PROFILE" --live`。它会先核对原身份、原上限和既有回执，可能继续发送。聊天送达状态不明时用原请求号查回执，专项按已存活动号查。无法可靠确认的请求继续待核。退出码 0 表示原排程结束，1 表示中断、待核或存在跳过、无效尝试，2 表示输入或启动条件不满足。
- 旧账本缺少批次创建时的预算凭据时仅用于查看、生成报告及导出。禁止补填凭据或续发。原预算摘要只能检测不一致，不能防止持有本机写权限者同时改写两处。
- 正常收尾会尝试释放已核清的隔离实例。中断、费用未决、回执不全或仍在运行时保留整个批次。无需服务即可读取既有报告。要清理历史时先核对具体批次已结清、停用且无需复核，备份所需报告后仅处理该批次，保留根标记和其他批次。不要触及产品数据库。

详见[验收记录与已知限制](../docs/superpowers/agent-evaluation-progress.md)、[设计](../docs/superpowers/specs/2026-12-12-agent-evaluation-design.md)和[实施计划](../docs/superpowers/plans/2026-12-12-agent-evaluation.md)。

## 在本机查看聊天追踪

个人模式下，聊天请求的本机摘要最多保留 30 天。需要查看后续请求的详情时，启动 `zhibu-study --trace-console`，保留原有的项目与模型授权参数。只在启动进程的本机交互终端输入以下指令，将大写占位符换成项目、会话和回合标识。共享演示环境禁用追踪。

| 指令 | 用途 |
| --- | --- |
| `on PROJECT SESSION` | 为一个会话后续的请求采集脱敏详情，最多保留 7 天 |
| `off` | 停止采集详情，已留存记录按原期限到期 |
| `show PROJECT SESSION TURN` | 按当前权限查看请求、工具、实际写入和交付 |
| `clear PROJECT SESSION` | 清除该会话的本机追踪，并停用该会话的采集 |

采集开关随进程退出而关闭。已有详情在撤权、换版后可能不可读。控制台不提供远程接口。以下本机流程在 WSL Ubuntu 上用合成数据和固定模型验证，未验证 Windows 原生终端、真实模型表现或实际个人对话。

## 可选的离线回放

仅供开发者核对已结束、获准本机导出的标准合成聊天演练。回放不会调用模型或改动原成绩。实测批次、个人追踪、回归草稿、应变变体和来源不明的记录均不能导入。时间位置按调用顺序重建，耗时采用原记录，不能推断真实并发。仅展示能在已封存请求窗口中核对的题卡片段，证据不足时标为“未知”。回答正文目前只放行 B01 两种固定样例的签到码，其余自由文本不展示。

在 WSL Ubuntu 的项目开发环境中，另建一个临时环境安装 Lite，不激活它。以下安装命令需要访问软件包源。也可从已核对的本地 wheel 安装。后续命令只使用本机回环。

```bash
umask 077
LITE_HOME="$(mktemp -d)"
python -m venv "$LITE_HOME/lite"
"$LITE_HOME/lite/bin/python" -m pip install langfuse-lite==0.1.2
PATH="$PATH:$LITE_HOME/lite/bin" node tests/e2e/evaluation_replay.mjs
```

独立验收生成两份临时 B01 v1 演练，分别用断网 Chromium 打开单文件报告并点击“回答”。两份输入均应显示第 2 页的 MICA730，输出分别为 MICA730 和 MICA999。验收结束后临时样例会清理。若要保留可自行打开的样例，先按上文设置独立的 `STUDYROUTE_EVAL_HOME`，再执行以下命令。

```bash
BATCH="$(PYTHONPATH=tests python -c 'import os
from pathlib import Path
from evaluation.test_replay_export import sample
print(sample(Path(os.environ["STUDYROUTE_EVAL_HOME"]), wrong=True).batch)')"
PATH="$PATH:$LITE_HOME/lite/bin" python -m evals replay "$BATCH" --case B01 --ordinal 1
```

将 `wrong=True` 改为 `wrong=False` 可保留正确样例。命令返回的 `file` 位于 `$STUDYROUTE_EVAL_HOME/$BATCH/`，直接用浏览器打开即可。每次只启动一个临时 Lite，系统分配独占端口，监听 `127.0.0.1`。在 Linux 上核验进程对连接的归属，关闭遥测，发送前筛选字段。接收服务无认证，限可信本机使用。服务关闭后检查原始请求，生成移除云端入口的本地文件并清理临时库。

不运行 `replay` 就不会启动 Lite。移除该临时环境，或设置 `export STUDYROUTE_DISABLE_REPLAY=1` 可停用回放。Lite 未安装、版本不符、授权失效、超时或无法验证连接归属时，回放提示不可用。普通报告和常规校验均无需 Lite。独立浏览器验收在未安装或停用时会明确显示“未测”。

## 从本机标记建立回归题

在本机启动参数中启用 `--trace-console`，在该进程的交互终端输入 `mark PROJECT SESSION TURN`，三个参数使用项目、会话和已结束回合的标识。终端返回 `marker-….json`。只把这个文件名作为下方的 `MARKER`。文件保存在本机追踪目录，只有随机票据、动作类别、结束状态和选择代号。使用同一系统用户和相同的产品数据目录配置。工作区以只读方式重新打开，原权限、版本和追踪摘要仍须有效。切换安装、清除追踪、撤权、换版或标记到期后建草稿会失败。标记最多保留七天，原记录过期时也会失效。展示环境禁用。若离线复查无法恢复原联网等权限，建草稿会失败，原控制台保留追踪并继续按现有权限读取。

首个合成模板覆盖两份同名笔记的选择。原回合须有一次实际覆盖，项目内另有一个当时可见的同名文件，提问中能唯一识别其中一个完整相对路径。程序只比较路径和实际回执，无法判定的情况保存为 `investigate` 排查说明。对语义的判断由开发者确认。测评侧只使用预先定义的合成场景和动作，不导入真实的提问、正文、标识或路径。

先按上文准备私有的 `STUDYROUTE_EVAL_HOME`。以下命令均在仓库根目录运行。命令返回的 `file` 相对于测评根目录，后续命令可以直接接受这个相对文件名。每一步都要核对输出。

```bash
python -m evals draft "$MARKER"
```

将返回的 `file` 设为 `DRAFT`，阅读 `$STUDYROUTE_EVAL_HOME/$DRAFT`。确认只覆盖一次高数目录的笔记，内容改为“复习导数”，不更改线代目录的同名笔记及其他文件。若原现象与预期不符，保留草稿排查。不要改写文件。生成草稿时会把合成观察摘要单独登记在私有测评账本，人工确认时再登记确认摘要。确认、复现和晋级都核对原登记，改写内容或只替换文件名无法通过。请一并保留账本。

```bash
python -m evals confirm "$DRAFT" --expected target_once --forbid other_edits
```

将新返回的 `file` 设为 `CONFIRMED`，在临时库复现原先的选择。

```bash
python -m evals reproduce "$CONFIRMED"
```

仅在 `reproduced=true` 且确认失败记录符合原现象时，将 `batch` 设为 `EVIDENCE` 并登记。复现须能证明线代文件被改而高数文件未动。登记会重新核对输入和结果。相同场景复用题号，冲突拒绝。草稿、排查说明和已发布修订都在测评根目录的 `regression/` 下，删除已发布记录会阻止相应批次续测。

```bash
python -m evals promote "$CONFIRMED" --evidence "$EVIDENCE" --confirm
```

用返回的 `case_id` 作为 `CASE_ID`。程序检查在新临时库中枚举候选并使用文件工具，检查目标标识、内容、版本增量和其他文件未变。将其 `batch` 设为 `PROGRAM_BATCH` 查看本机报告。

```bash
python -m evals check-program --case "$CASE_ID"
python -m evals report "$PROGRAM_BATCH"
python -m evals preflight --suite regression --case "$CASE_ID"
```

这些步骤均不调用模型。程序通过时真实 Agent 仍为待测。回归题组每题安排一次主测，题卡修订为 `v2`，合成来源代号为 `target` 和 `other`。实测沿用上方的独立授权、预检和预算限制。只有另获授权后才能使用 `run --suite regression` 的实测入口。题号和题卡摘要冻结在批次内，标准题组仍为 40 题、50 次主测。
