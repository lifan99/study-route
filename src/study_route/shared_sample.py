"""Authored public examples; initialized only in a disposable shared-demo directory."""

from study_route.activities import organizer, reading
from study_route.materials import library
from study_route.source_library import catalog, selection
from study_route.turns import questions, store

QUOTE = "在每条边代价相同的图中，广度优先搜索按距离的层次访问顶点。"
PROMPT = "【示例】找最少换乘次数时，为什么要用队列？"
SESSION = "sample-breadth-first-search"


def populate(db, root, project):
    """Use ordinary material ingestion and saved reader views; never invoke a model."""
    text = (
        "搜索讲义 · 公交换乘\n\n"
        + QUOTE
        + " 发现站点时就标记；先进先出的队列让本层的站点先于下一层展开。\n\n"
        "例：甲可直达乙和丙，乙可到丁，丁可到终点，丙也可到终点。"
        "最少两段：甲→丙→终点。若改问总耗时，路段耗时不同就不能只数边。"
    )
    material = library.ingest(db, root, project, "搜索讲义.txt", text.encode())
    mid, version = material["id"], material["version"]
    unit, block = next(
        (unit, b)
        for unit in range(1, material["pages"] + 1)
        for b in library.unit_contents(db, project, mid, version, unit)
        if QUOTE in b["text"]
    )
    pointer = reading.Pointer(material_id=mid, version=version, unit=unit, passage_id=block["id"])
    reading.save_note(
        db,
        project,
        reading.Page(
            title="最短路复习卡 · 示例笔记",
            blocks=[
                reading.Block(
                    text="先确定优化目标：最少路段数和最短行车时间不是同一个问题。", source=pointer
                ),
                reading.Block(
                    text="自测：甲→乙直达要 20 分钟；甲→丙→乙各要 3 分钟。哪条路线更快？"
                ),
            ],
        ),
    )
    lid = catalog.create(db, "图搜索 · 示例资料")
    library.ingest(
        db,
        root,
        None,
        "练习数据.csv",
        "起点,终点,分钟\n甲,乙,20\n甲,丙,3\n丙,乙,3\n".encode(),
        library_id=lid,
    )
    selection.set_defaults(db, project, [lid])
    selection.set_selection(db, project, SESSION, "inherit", [])
    questions.add_objective(db, store.get_project(db, project), "说明最少路段和最短耗时的区别")
    organizer.insert(
        db,
        project,
        "entries",
        organizer.Entry(
            kind="task",
            title="练习：换一个目标重新选路",
            note="打开示例资料库的练习数据，对比路段数和耗时。",
        ),
    )
    citation = {
        "material_id": mid,
        "version": version,
        "passage_id": block["id"],
        "name": material["name"],
        "page": unit,
        "quote": QUOTE,
        "kind": block["kind"],
        "box": block["box"],
        "locator": block["locator"],
        "citation_index": 0,
    }
    # This is prewritten teaching material, not a simulated run or a paid model response.
    spec = {"session_id": SESSION, "prompt": PROMPT, "tools": ["materials"], "material_ids": [mid]}
    output = {
        "kind": "answer",
        "sources": [citation],
        "text": (
            "预置示例，非实时生成。队列先处理离起点一段路的站，再处理两段路的站。"
            "因此第一次发现终点时，已经找到了路段最少的走法。点击下方讲义可核对原文。"
        ),
    }
    db.execute(
        """INSERT INTO activity_runs(id,project_id,request_id,activity,spec,editions,state,output)
        VALUES(?,?,?,'chat',?,?,'completed',?)""",
        (
            "sample-answer",
            project,
            "sample-request",
            store.encode(spec),
            store.encode({mid: version}),
            store.encode(output),
        ),
    )
