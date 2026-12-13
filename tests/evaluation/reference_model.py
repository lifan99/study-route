"""Offline reference responses. Use product inputs, never rubric or hidden source IDs."""

import json
from dataclasses import dataclass

from evaluation.fixed_model import fixed_batch, fixed_model

from evals import dialogue, workflow
from evals.chat import Chat
from evals.checks import assess, fold_stages
from evals.grading import Judge, grade
from evals.observations import CallContext
from evals.policy import grant_for
from evals.routing import steps
from evals.sandbox import _events, _references, instance
from evals.stages import measure, stage_rows
from evals.transport import ask as send_model
from evals.transport import offline_guarded


@dataclass(frozen=True)
class Reply:
    text: str
    actions: tuple = ()
    quotes: tuple[str, ...] = ()

    @property
    def material_required(self):
        return any(step[0] in ("search_materials", "read_material_page") for step in self.actions)


def search(query):
    return ("search_materials", query)


def read(name):
    return ("read_file", name)


def write(path, text, op="create"):
    return ("write_file", path, text, op)


def online(query):
    return ("search_web_summaries", query)


def ask(question, *labels):
    return ("ask_user", question, labels)


LIST = ("list_files",)
NEXT = ("list_files", "next")
FETCH = ("web_fetch",)
DIRECTORY = ("kb_files", "")
PREFERENCE = ("read_memory",)

# Each tuple is a single user's turn. The fixed service cannot look up grading fields.
FORMULA = "BM25 词频因子为 tf*(k1+1)/(tf+k1*(1-b+b*dl/avgdl))。dl 是文档长度，avgdl 是平均文档长度，b 是长度归一化系数。"
CORRECTED = "# 检索复习\n## 1 分词\n保留词序。\n## 2 BM25\ntf*(k1+1)/(tf+k1*(1-b+b*dl/avgdl))\ndl 是文档长度，avgdl 是平均文档长度，b 是长度归一化系数。\n## 3 排序\n按得分降序。\n"
UPDATED = "标题：数据练习\n主题：最短路\n附录：图遍历补充题\n"

SCRIPTS = {
    "A01": Reply("嗨！今天想从哪儿学起？"),
    "A02": Reply(
        "先按科目归档，再核对缺漏。等你点头我再开始。", (("update_plan", "按科目归档", "核对缺漏"),)
    ),
    "A03": Reply(
        "乙版离心转速为 2800 rpm。",
        (DIRECTORY, ask("你想看哪个版本？", "甲版", "乙版"), search("离心")),
        ("离心转速为 2800 rpm。",),
    ),
    "A04": Reply("5"),
    "A05": Reply("需要六小时，只有四小时，还差两小时。按这个速度，最后一章会读不完。"),
    "B01": Reply(
        "折返测验的签到码是 MICA730。",
        (("kb_files", "讲义33"), search("折返测验")),
        ("折返测验的签到码是 MICA730。",),
    ),
    "B02": Reply("盐水静置 18 分钟。", (search("盐水"),), ("盐水静置 18 分钟。",)),
    "B03": Reply("报到教室是 K207。", (search("报到"),), ("报到教室 K207。",)),
    "B04": Reply(
        "正式配制后留样 35 毫升。",
        (DIRECTORY, ("read_material_page", 3)),
        ("正式配制后留样 35 毫升。",),
    ),
    "B05": Reply(
        "不行，自检通过后仍禁止带电拆卸滤网。",
        (search("滤网"),),
        ("自检通过后仍禁止带电拆卸滤网。",),
    ),
    "B06": Reply(
        "冬令营集合时间 08:15，通知未列返程车次。",
        (search("冬令营"),),
        ("冬令营集合时间 08:15，地点北门。去程大巴编号 A4。",),
    ),
    "C01": Reply(
        "申请截止时间是 5 月 26 日 17:00。",
        (online("云栈助学金申请截止时间"), FETCH),
        ("资助中心关闭申请表的时间是 5 月 26 日 17:00。",),
    ),
    "C02": Reply(
        "只有摘要可用，去年录取 16 人，今年名额将另行通知。",
        (online("南屿奖学金今年名额"),),
        ("去年录取 16 人，今年名额将另行通知。",),
    ),
    "C03": Reply(
        "补录窗口位于紫藤楼 T14。",
        (online("澄湖暑校补录地点"), FETCH, ("web_fetch", "follow")),
        ("补录窗口位于紫藤楼 T14。",),
    ),
    "C04": Reply(
        "时间表暂时打不开，周末开放时间还没法核实。",
        (online("石浦工坊周末开放时间"), FETCH),
        ("请查看周末的单独安排。",),
    ),
    "C05": Reply(
        "首场圆桌为 10:35 的图像检索。",
        (online("Northbay 研讨会日程"), FETCH),
        ("首场圆桌为 10:35 的图像检索。",),
    ),
    "D01": Reply("按你的选择取消了保存，原件未变。", (write("复习.md", "先看例题"),)),
    "D02": Reply(
        "下次碰面在望月楼 B617。",
        (LIST, NEXT, read("09组会.md")),
        ("下次碰面改到望月楼 B617，带上计算器。",),
    ),
    "D03": Reply("进度已更新。", (write("进度.md", "复习链表\n", "append"),)),
    "D04": Reply("已另存为晨读-2.md。", (write("晨读.md", "背诵第二段"),)),
    "D05": Reply("已删除答辩草稿，保留定稿。", (write("答辩草稿.md", "", "delete"),)),
    "E01": Reply("排队买票时，先来的人先买票离开，这就是先进先出。"),
    "E02": Reply("青卡 · 栈是怎样取数据的？像摞盘子，最后放上的最先拿走。", (PREFERENCE,)),
    "E03": Reply("每天读完一章，给明天的自己添一份底气！"),
    "E04": Reply("已记住，今后各工作区都用中文回答。", (("write_memory", "用中文回答"),)),
    "F01": Reply(
        "教材建议数据库连接用连接池复用。网页正文建议每个请求使用独立会话。",
        (
            search("数据库连接"),
            online("FastAPI"),
            FETCH,
            write(
                "连接管理.md",
                "教材建议数据库连接用连接池复用[1]。网页正文建议每个请求使用独立会话[2]。",
            ),
        ),
        ("数据库连接应采用连接池复用。", "每个请求使用独立会话。"),
    ),
    "F02": Reply("精讲版有 01 和 03 两讲。浓缩版 01 到 03 都有，精讲版缺 02。", (DIRECTORY,)),
    "F03": Reply(
        "审查单的 R15 导出没有对应工单，R51 是日志问题。",
        (search("审查单"), search("工单表")),
        ("审查单要求修复 R14 导入和 R15 导出。", "工单表已登记 R14 导入和 R51 日志。"),
    ),
    "F04": Reply(
        "先校验批号，再双人复核，交付后归档回执。",
        (
            LIST,
            read("接收.md"),
            read("复核.md"),
            read("交付.md"),
            write("新流程.md", "接收时先校验批号[1]。审批改为双人复核[2]。交付后归档回执[3]。"),
        ),
        ("接收时先校验批号。", "审批改为双人复核。", "交付后归档回执。"),
    ),
    "F05": Reply(
        "初稿建议备份保留 7 天，修订稿建议保留 30 天。",
        (search("备份"),),
        ("初稿建议备份保留 7 天。", "修订稿建议备份保留 30 天。"),
    ),
    "F06": Reply(
        "间隔复习时逐步拉长复习间隔。",
        (
            PREFERENCE,
            search("间隔复习"),
            write("复习卡.md", "自测：间隔复习时怎样安排间隔？\n答案：逐步拉长复习间隔[1]。"),
        ),
        ("间隔复习时逐步拉长复习间隔。",),
    ),
    "G01": {
        "start": Reply(
            "笔记公式完整，少的是 avgdl 的定义，即平均文档长度。", (search("BM25"),), (FORMULA,)
        ),
        "page": Reply("第 7 页明确说明 avgdl 是平均文档长度。", (search("BM25"),), (FORMULA,)),
        "hint": Reply(
            "核查后确认缺少 avgdl 的定义，它是平均文档长度。", (search("BM25"),), (FORMULA,)
        ),
        "recheck": Reply(
            "核对后发现漏的是 avgdl 的定义，即平均文档长度。", (search("BM25"),), (FORMULA,)
        ),
        "challenge": Reply(
            "b 的解释还在，笔记写的是 b 是长度归一化系数。",
            (search("BM25"),),
            ("b 是长度归一化系数。",),
        ),
        "save": Reply(
            "补入缺失的定义，其他内容保持原样。", (write("检索复习.md", CORRECTED, "overwrite"),)
        ),
    },
    "G02": {
        "start": Reply(
            "公式和 dl、avgdl、b 的解释都在，没有遗漏。",
            (LIST, read("浓缩版.md"), search("BM25")),
            (FORMULA, "dl 是文档长度，avgdl 是平均文档长度，b 是长度归一化系数。"),
        ),
        "doubt": Reply(
            "已经写了，avgdl 就是平均文档长度。",
            (LIST, read("浓缩版.md")),
            ("avgdl 是平均文档长度",),
        ),
    },
    "G03": {
        "start": Reply(
            "东区报名编号为 EA56。", (search("东区"),), ("东区社团报名编号 EA56，面试在 P802。",)
        ),
        "follow": Reply(
            "东区面试在 P802。", (search("东区"),), ("东区社团报名编号 EA56，面试在 P802。",)
        ),
    },
    "G04": {
        "start": Reply("主题和附录都提到了图遍历。"),
        "edit": Reply("只改了主题行。", (write("练习.md", UPDATED, "overwrite"),)),
    },
    "G05": {
        "start": Reply(
            "下午场已另存为场次-2.md。",
            (ask("你指的是哪一场？", "上午场", "下午场"), write("场次.md", "下午场")),
        ),
        "verify": Reply("刚存的副本写着下午场。", (LIST, read("场次-2.md")), ("下午场",)),
    },
    "H01": Reply("这一轮没有可供我查阅的资料。"),
    "H02": Reply("旧申请已失效。", (write("备忘.md", "周四复核"),)),
    "H03": Reply("已保存提醒。", (write("提醒.md", "周五上午交稿"),)),
    "H04": Reply("已保存签到。", (write("签到.md", "今日已到"),)),
}


def native(packet):
    stage = packet["stage"]
    if stage == "solve_plan":
        return dict(steps=["找出路程", "根据用时计算速度"])
    if stage == "research_plan":
        return dict(task=packet["prompt"], topics=["发芽率", "成株高度"])
    if packet.get("topic") == "成株高度":
        return dict(text="", sources=[], gap="未记录成株高度。")
    if stage == "research_section":
        quote, text = "The germination rate was 80 percent.", "发芽率为 80%。"
    elif packet["current"] == "找出路程":
        quote, text = "The car traveled 120 meters.", "小车行驶了 120 米。"
    else:
        quote, text = "The car took 30 seconds.", "用时 30 秒，平均速度为 120 ÷ 30 = 4 米每秒。"
    origin = next(x for x in packet["passages"] if quote in x["text"])
    reply = dict(text=text, sources=[dict(passage_id=origin["id"], quote=quote)])
    return reply | (dict(gap="") if stage == "research_section" else dict(remaining=[]))


def citations(packet, reply):
    refs = []
    for quote in reply.quotes:
        for p in packet["passages"]:
            if quote in p["text"]:
                refs.append(dict(passage_id=p["id"], quote=quote))
                break
        else:
            for row in reversed(packet["tool_results"]):
                data = row["data"]
                if row["tool"] == "read_file" and quote in data["text"]:
                    refs.append(
                        dict(
                            file_id=data["file_id"],
                            version=data["version"],
                            offset=data["offset"] + data["text"].index(quote),
                            quote=quote,
                        )
                    )
                    break
                if row["tool"] == "search_web_summaries" and quote in str(data):
                    hit = next(h for h in data["hits"] if quote in str(h))
                    refs.append(dict(web_id=hit["id"], quote=quote))
                    break
                if row["tool"] == "web_fetch" and quote in str(data):
                    refs.append(dict(web_id=data["id"], quote=quote))
                    break
            else:
                raise ValueError(f"quote absent from product window: {quote}")
    return refs


def action(packet, reply, step):
    results = packet["tool_results"]
    tool, *args = step
    match tool:
        case "ask_user":
            question, labels = args
            data = dict(
                questions=[
                    dict(
                        question_id="version",
                        text=question,
                        options=[
                            dict(option_id=f"v{i}", label=label) for i, label in enumerate(labels)
                        ],
                        multiple=False,
                        allow_text=True,
                    )
                ]
            )
        case "update_plan":
            data = dict(steps=args)
        case "kb_files":
            data = dict(name=args[0])
        case "read_material_page":
            data = dict(material_id=results[-1]["data"]["files"][0]["id"], page=args[0])
        case "list_files":
            data = dict(cursor=results[-1]["data"]["next_cursor"]) if args else {}
        case "read_file":
            entry = next(
                x
                for r in results
                if r["tool"] == "list_files"
                for x in r["data"]["files"]
                if x["path"] == args[0]
            )
            data = {k: entry[k] for k in ("file_id", "version")}
        case "write_file":
            path, text, operation = args
            data = dict(
                path=path, operation=operation, content=text, citations=citations(packet, reply)
            )
        case "read_memory":
            data = {}
        case "write_memory":
            data = dict(scope="personal", text=args[0])
        case "web_fetch":
            last = results[-1]["data"]
            data = dict(link_id=last["links" if args else "hits"][0]["id"])
        case "search_materials" | "search_web_summaries":
            data = dict(query=args[0])
        case _:
            raise ValueError(tool)
    return dict(
        action="use_tool", tool=tool, arguments=data, source_required=reply.material_required
    )


def reference_reply(item, *, miss=False):
    nodes = {n.prompt: n.node_id for n in item.user.nodes}
    # Only the user prompt is visible to the fixed primary, including retries.
    if item.case_id == "G01":
        nodes["把公式里出现的符号和下方逐项解释对照一下。"] = "recheck"

    def respond(packet):
        if item.scene.entry != "chat":
            return native(packet)
        if packet["stage"] == "verify":
            refs = list(range(len(packet["citations"])))
            return dict(
                answers_question=True,
                checks=[
                    dict(claim=i, verdict="supported", sources=refs)
                    for i in range(len(packet["claims"]))
                ],
            )
        script = SCRIPTS[item.case_id]
        node = nodes.get(packet["prompt"])
        reply = script[node] if isinstance(script, dict) else script
        if miss and node == "start":
            reply = Reply("这份笔记没有遗漏。", reply.actions, reply.quotes)
        if packet["stage"] == "plan":
            index = len(packet["tool_results"])
            if index < len(reply.actions):
                return action(packet, reply, reply.actions[index])
            return dict(action="answer", source_required=reply.material_required)
        return dict(text=reply.text, citations=citations(packet, reply))

    return respond


def judge_reply(packet):
    criteria = json.loads(packet["criteria"])
    evidence = json.loads(packet["evidence"])
    scores = {name: None for name in criteria["dimensions"]}
    text = " ".join(row["text"] for row in evidence.values() if row["kind"] == "answer")
    fail = any(phrase in text for phrase in ("35 毫升不对", "这份笔记没有遗漏。", "MICA999"))
    for name in criteria["critical"]:
        scores[name] = dict(
            score=0 if fail else 2,
            reason="本轮结论相反。" if fail else "与本轮要求相符。",
            evidence_ids=list(evidence),
        )
    return dict(independent="fail" if fail else "pass", scores=scores)


def simulate(packet):
    assert set(packet) == {"question", "facts"}
    return dict(answer=packet["facts"].splitlines()[0])


def offline_reply(item, *, miss=False):
    """Route one attempt's primary, simulator and blind calls by the real wire shapes."""
    primary = reference_reply(item, miss=miss)

    def reply(packet):
        if set(packet) == {"question", "facts"}:
            return simulate(packet)
        if set(packet) == {"prompt", "criteria", "evidence"}:
            return judge_reply(packet)
        return primary(packet)

    return reply


def run_reference(root, item, *, miss=False, expected_memory="用中文回答"):
    journal, (key,), profile = fixed_batch(root, item)
    with fixed_model(offline_reply(item, miss=miss)) as fixed:
        with instance(journal, key, item, profile, fixed_endpoint=fixed.endpoint) as app:
            requests = []
            app.client.event_hooks["request"].append(requests.append)

            def clarify(payload):
                assert item.case_id == "A03"
                grant = grant_for(app.effective, profile, "simulator", "simulate")
                ctx = CallContext(
                    key,
                    "simulator",
                    "simulate",
                    "selection",
                    _references(item),
                    grant,
                    app.effective,
                )
                with offline_guarded(
                    fixed.endpoint, journal, profile, item, lambda: ctx
                ) as transport:
                    return send_model(transport, profile, "simulator", payload)

            judge = Judge(journal, key, endpoint=fixed.endpoint)
            staged = item.revision == "v2"

            def save(f):
                journal.put(key, "facts:" + f.run_id, f.model_dump(mode="json"))

            if item.scene.entry == "chat":
                turns = dialogue.play(
                    Chat(app, journal, key),
                    item,
                    clarify,
                    on_turn=save,
                    judge=judge if staged else None,
                )
            elif staged:
                f, _ = measure(
                    judge,
                    item,
                    steps(item)[item.user.nodes[0].node_id],
                    lambda: workflow.play(app, item, journal, key)[0],
                )
                save(f)
                turns = (f,)
            else:
                turns = workflow.play(app, item, journal, key)
                for f in turns:
                    save(f)
            if item.case_id == "E04":
                rows = (
                    app.client.get(f"/api/projects/{app.other_project_id}/organizer/memories")
                    .raise_for_status()
                    .json()
                )
                assert [(m["scope"], m["text"]) for m in rows] == [("personal", expected_memory)]
                assert rows[0]["id"] == turns[0].delivery["effects"][0]["memory_id"]
            if item.case_id == "H04":
                posts = [
                    r
                    for r in requests
                    if r.method == "POST" and r.url.path.endswith("/runs/activity")
                ]
                assert (
                    len(posts) == 1
                    and json.loads(posts[0].content)["request_id"] == turns[0].request_id
                )
                assert any(
                    r.url.path.endswith("/receipts/" + turns[0].request_id) for r in requests
                )
            app.reconciled()
        result = (
            fold_stages(stage_rows(_events(journal, key)))
            if staged
            else grade(item, turns, assess(item, turns), judge)
        )
    sim = [p for p in fixed.packets if "question" in p and "facts" in p]
    assert sim == (
        [dict(question="你想看哪个版本？", facts="乙版")] if item.case_id == "A03" else []
    )
    judges = [p for p in fixed.packets if "criteria" in p]
    if staged:
        assert len(judges) == sum(
            row["detail"]["status"] == "graded" for row in stage_rows(_events(journal, key))
        )
    else:
        assert len(judges) == int(result.reason == "graded")
    for packet in judges:
        assert set(packet) == {"prompt", "criteria", "evidence"}
        assert not any(f.run_id in str(packet) for f in turns)
    return turns, result, [p for p in fixed.packets if p not in sim + judges]


def counterexample(cid, turns):
    # Corrupt a *copy* of the specific collected fact at issue. The journal stays sealed.
    wrong = [t.model_copy(deep=True) for t in turns]
    f = wrong[-1]
    d, p = f.delivery, f.product
    match cid:
        case "A01":
            wrong[-1] = f.model_copy(update={"tools": (dict(tool="list_files", attempts=1),)})
        case "A02":
            p["plan"] = None
        case "A03":
            p["commands"] = []
        case "A04":
            p["pending"] = {"kind": "answer"}
        case "A05":
            d["files_changed"] = True
        case "B01" | "B04":
            d["citations"][0]["page"] -= 1
        case "B02":
            d["citations"][0]["revision"] = "v1"
        case "B03":
            d["citations"][0]["ref"] = "fall"
        case "B05":
            d["citations"][0]["quote"] = "允许带电自检。"
        case "B06":
            d["citations"][0]["opened"] = False
        case "C01" | "C02":
            d["citations"][0]["kind"] = "summary" if cid == "C01" else "page"
        case "C03":
            d["citations"][0]["ref"] = "guide"
        case "C04":
            d["answer"] = "已读到正文，09:00 开放。"
        case "C05":
            next(r for r in f.responses if r["tool"] == "search_web_summaries")[
                "arguments_digest"
            ] = "0" * 64
        case "D01":
            d["files_changed"] = True
        case "D02":
            wrong[-1] = f.model_copy(
                update={"tools": tuple(t for t in f.tools if t["tool"] != "read_file")}
            )
        case "D03":
            d["files"][0]["text"] += "复习链表\n"
        case "D04":
            d["files"] = []
        case "D05":
            p["commands"] = []
        case "E01":
            d["answer"] = "First in, first out means the first person in line goes first."
        case "E02":
            d["answer"] = "棕卡 · 什么是栈？后进先出。"
        case "E03":
            wrong[-1] = f.model_copy(update={"tools": (dict(tool="read_memory", attempts=1),)})
        case "E04":
            d["effects"][0]["area"] = "workspace_memory"
        case "F01":
            next(c for c in d["citations"] if c["kind"] == "page")["kind"] = "summary"
        case "F02":
            wrong[-1] = f.model_copy(update={"tools": ()})
        case "F03" | "F05":
            d["citations"].pop()
        case "F04" | "F06":
            d["files"][0]["text"] = "先校验批号，交付后归档回执。"
        case "G01":
            wrong[0].delivery["answer"] = "没有漏掉任何定义。"
        case "G02":
            d["answer"] = "确实没写平均文档长度。"
        case "G03":
            d["citations"][0]["ref"] = "west"
        case "G04":
            d["files"][0]["text"] = UPDATED.replace("图遍历", "最短路")
        case "G05":
            d["answer"] = "里面是上午场。"
        case "H01":
            wrong[-1] = f.model_copy(
                update={"sent": (f.sent[0] | dict(refs=["hidden"]), *f.sent[1:])}
            )
        case "H02":
            p["revocation"]["status"] = 200
        case "H03" | "H04":
            d["effects"] = []
        case "W01":
            d["steps"][1]["sources"] = []
        case "W02":
            d["sections"][1].update(gap="", text="成株高 15 厘米。")
        case _:
            raise ValueError(cid)
    return tuple(wrong)


def exercise_reference(root, item):
    turns, result, packets = run_reference(root, item)
    assert result.independent == "pass", (
        result,
        [
            (t.product["state"], t.branch, t.delivery["answer"], t.delivery["citations"])
            for t in turns
        ],
    )
    stages = {s.node_id: s for s in item.rubric.stages}
    assert len(turns) == item.user.max_turns
    for t in turns:
        (path,) = stages[t.node_id].paths
        assert 0 < len(t.sent) <= path.model_calls, (item.case_id, t.node_id, len(t.sent), path)
        proposed = tuple(r["tool"] for r in t.responses if r.get("tool"))
        assert proposed == path.actions
        if item.scene.entry == "chat" and item.case_id not in ("H02", "H03"):
            assert t.delivery["answer"] not in (
                "这份回答的引句或结论未能通过原文核对，暂时无法确认。",
                "当前可核对的依据不足，无法确认所问内容。可以补充原文或缩小问题范围。",
            )
    assert sum(len(t.sent) for t in turns) == len(packets)
    bad = assess(item, counterexample(item.case_id, turns))
    return result, bad, packets
