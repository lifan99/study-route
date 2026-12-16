"""Verify session lineage, memory consent and selected-source identity in a disposable workspace."""

from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from test_runtime_kernel import BASE, project
from test_turn_gateway_http import isolated_app, upload

from study_route.activities import chat_context
from study_route.db import connect
from study_route.runtime.contracts import Conflict, Submission
from study_route.runtime.gateway import Failure


def register(db, pid, tid, *, editions=None, **kwargs):
    from study_route.activities.runtime_bridge import ActivityProjection

    req = Submission(capability="chat", submission_id=tid, prompt="合成问题" + tid, **kwargs)
    db.execute(
        "INSERT INTO runtime_turns(id,project_id,capability,capability_version,replay_safe,prompt,phase) VALUES(?,?,'chat',1,1,?,'queued')",
        (tid, pid, req.prompt),
    )
    ActivityProjection().reserve(db, pid, tid, req, editions or {})


def test_session_parent_and_memory_epoch(tmp_path):
    with TestClient(isolated_app(tmp_path), base_url=BASE) as c:
        p, q = project(c), project(c)
    with closing(connect(tmp_path)) as db, db:
        register(db, p, "first", session_id="session")
        db.execute(
            """UPDATE activity_runs SET state='completed',output='{"kind":"answer","text":"合成蓝符","sources":[]}' WHERE id='first'"""
        )
        register(db, p, "next", session_id="session")
        assert chat_context.load(db, p, "next")["history"] == [
            {"prompt": "合成问题first", "reply": "合成蓝符"}
        ]
        register(db, p, "off", session_id="session", memory=False)
        assert chat_context.load(db, p, "off")["history"] == []
        register(db, q, "foreign", session_id="session")
        assert chat_context.load(db, q, "foreign")["history"] == []
        with pytest.raises((Conflict, KeyError)):
            register(db, q, "forged", session_id="session", parent_run_id="first")
        from study_route.activities.organizer import invalidate_memory_history

        invalidate_memory_history(db, p)
        with pytest.raises(Failure, match="scope_changed"):
            chat_context.guard(db, p, "next")
        chat_context.guard(db, p, "off")


def test_existing_v1_receipt_and_opt_in_workbench_chat_use_their_own_engine(tmp_path):
    import json

    import httpx
    from test_runtime_kernel import observed, urls

    from scripts.verify_chat_turn import fixed_body, fixed_response
    from study_route.activities.chat_turn import ChatGateway
    from study_route.agent.chat_model import ChatModelGateway
    from study_route.agent.runtime import OpenAICompatibleModel
    from study_route.app import create_app

    with TestClient(
        create_app(
            tmp_path,
            model=OpenAICompatibleModel(base_url="", model=""),
            enabled_activities={"chat"},
            research_sources={},
        ),
        base_url=BASE,
    ) as legacy:
        pid = project(legacy)
        old, new = urls(pid)
        body = {
            "activity": "chat",
            "request_id": "old",
            "prompt": "合成通识问题",
            "session_id": "series",
            "tools": ["materials"],
        }
        tid = legacy.post(old + "/activities", json=body).raise_for_status().json()["id"]
    sent = []

    def fixed(request):
        packet = json.loads(json.loads(request.content)["messages"][-1]["content"])
        sent.append(packet)
        return fixed_response(fixed_body(packet, "answer"))

    model = ChatModelGateway(
        enabled=True,
        base_url="http://127.0.0.1/v1",
        model="fixed-chat",
        transport=httpx.MockTransport(fixed),
    )
    gate = ChatGateway(model=model, allowed_projects=frozenset({pid}))

    def enabled_app(v2):
        return create_app(
            tmp_path,
            model=OpenAICompatibleModel(base_url="", model=""),
            runtime_v2=v2,
            enabled_activities={"chat"},
            research_sources={},
            chat_gateway=gate,
        )

    with TestClient(enabled_app(True), base_url=BASE) as c:
        assert c.post(old + "/runs/activity", json=body).raise_for_status().json()["run_id"] == tid
        assert sent == []
        goal = c.get(old + "/activities/" + tid).json()["objective_id"]
        body = body | {"request_id": "native", "objective_id": goal}
        native = c.post(old + "/runs/activity", json=body).raise_for_status().json()["run_id"]
        assert observed(c, new + "/turns/" + native, "completed")["text"]
        assert sent[0]["goal"]
        assert (
            c.post(
                new + "/turns",
                json={
                    "capability": "chat",
                    "submission_id": "native",
                    "prompt": body["prompt"],
                    "session_id": "series",
                    "objective_id": goal,
                },
            )
            .raise_for_status()
            .json()["turn_id"]
            == native
        )
    with TestClient(enabled_app(False), base_url=BASE) as c:
        assert c.post(old + "/runs/activity", json=body).json()["run_id"] == native
        assert len(sent) == 1


def test_unlabelled_session_can_follow_an_explicit_parent_only(tmp_path):
    with TestClient(isolated_app(tmp_path), base_url=BASE) as c:
        pid = project(c)
    with closing(connect(tmp_path)) as db, db:
        register(db, pid, "explicit-old")
        db.execute(
            """UPDATE activity_runs SET state='completed',output='{"kind":"answer","text":"合成前文","sources":[]}' WHERE id='explicit-old'"""
        )
        register(db, pid, "standalone")
        assert chat_context.load(db, pid, "standalone")["history"] == []
        register(db, pid, "follow", parent_run_id="explicit-old")
        assert chat_context.load(db, pid, "follow")["history"][0]["reply"] == "合成前文"


def test_clicked_passage_is_frozen_and_replacement_blocks_resume(tmp_path):
    with TestClient(isolated_app(tmp_path), base_url=BASE) as c:
        pid = project(c)
        c.post(
            f"/api/projects/{pid}/organizer/memories",
            json={"text": "独立合成记忆", "source": "手工", "enabled": True},
        ).raise_for_status()
        material = upload(c, pid, "合成水位为十二格。", "水位.txt")
        mid, version = material["id"], material["version"]
        with closing(connect(tmp_path)) as db, db:
            passage = db.execute(
                "SELECT id,page FROM material_passages WHERE material_id=?", (mid,)
            ).fetchone()
            register(
                db,
                pid,
                "clicked",
                material_ids=[mid],
                editions={mid: version},
                source={
                    "material_id": mid,
                    "version": version,
                    "unit": passage["page"],
                    "passage_id": passage["id"],
                },
            )
            assert chat_context.load(db, pid, "clicked")["memories"] == []
            assert chat_context.load(db, pid, "clicked")["source_required"]
            from study_route.runtime import ledger

            assert ledger.evidence(db, "clicked")[0]["passage_id"] == passage["id"]
        upload(c, pid, "合成水位改为九格。", "水位.txt")
        with closing(connect(tmp_path)) as db, pytest.raises(Failure, match="scope_changed"):
            chat_context.guard(db, pid, "clicked")


def test_followup_exposes_the_published_middle_quote_only_with_current_authority(tmp_path):
    import json

    import httpx
    from test_runtime_kernel import observed, urls

    from scripts.verify_chat_turn import fixed_body, fixed_response
    from study_route.activities.chat_turn import ChatGateway
    from study_route.agent.chat_model import ChatModelGateway
    from study_route.agent.runtime import OpenAICompatibleModel
    from study_route.app import create_app

    middle = "乙槽限用青色墨水。"
    article = "甲槽只用橙色墨水。" + middle + "丙槽标记灰色。"
    first, general, repeat, private = (
        "乙槽应当选什么？",
        "猜一个有趣的字谜。",
        "请保留原引句。",
        "本轮关闭记忆。",
    )
    with TestClient(isolated_app(tmp_path), base_url=BASE) as c:
        pid = project(c)
        mid = upload(c, pid, article, "合成墨槽.txt")["id"]
    packets = []

    def reply(request):
        packet = json.loads(json.loads(request.content)["messages"][1]["content"])
        packets.append(packet)
        if not packet.get("stage") and packet["passages"] and packet["prompt"] in (first, repeat):
            passage = packet["passages"][0]
            # Without the exact prior receipt even another true sentence from this paragraph
            # would satisfy the structural quote check, but would not repeat the adopted quote.
            quote = (
                middle
                if packet["prompt"] == first
                else (packet.get("previous_quotes") or [{"quote": "甲槽只用橙色墨水。"}])[0][
                    "quote"
                ]
            )
            return fixed_response(
                {
                    "text": "第二个槽必须使用指定颜色。",
                    "citations": [{"passage_id": passage["id"], "quote": quote}],
                }
            )
        action = "search:乙槽" if packet["prompt"] == first and not packet["passages"] else "answer"
        return fixed_response(fixed_body(packet, action))

    gate = ChatGateway(
        model=ChatModelGateway(
            enabled=True,
            base_url="http://127.0.0.1/v1",
            model="fixed-chat",
            transport=httpx.MockTransport(reply),
        ),
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset({mid})},
    )
    url = urls(pid)[1] + "/turns"
    with TestClient(
        create_app(
            tmp_path,
            model=OpenAICompatibleModel(base_url="", model=""),
            research_sources={},
            enabled_activities={"chat"},
            runtime_v2=True,
            chat_gateway=gate,
        ),
        base_url=BASE,
    ) as c:

        def submit(prompt, **fields):
            body = {
                "submission_id": str(len(packets)),
                "capability": "chat",
                "session_id": "ink",
                "material_ids": [mid],
                "prompt": prompt,
            } | fields
            tid = c.post(url, json=body).raise_for_status().json()["turn_id"]
            return tid, observed(c, url + "/" + tid, "completed")

        parent, answer = submit(first)
        ref = answer["sources"][0]
        assert ref["quote"] == middle and middle not in answer["text"]
        submit(general)
        _, again = submit(repeat, parent_run_id=parent)
        submit(private, parent_run_id=parent, memory=False)
        assert again["sources"][0]["quote"] == middle
        for packet in packets:
            if packet["prompt"] == repeat:
                assert packet["previous_quotes"] == [
                    {"passage_id": ref["passage_id"], "quote": middle}
                ]
                assert packet["passages"][0]["text"] == article
            else:
                assert "previous_quotes" not in packet


def test_material_selection_does_not_reset_chat_or_replay_removed_source(tmp_path):
    import json

    import httpx
    from test_runtime_kernel import observed, urls

    from scripts.verify_chat_turn import fixed_body, fixed_response
    from study_route.activities.chat_turn import ChatGateway
    from study_route.agent.chat_model import ChatModelGateway
    from study_route.agent.runtime import OpenAICompatibleModel
    from study_route.app import create_app

    source = "桦木试件标记为琥珀三七。"
    first = "用 Java 举例，按讲义查桦木试件。"
    second = "接下来改用 Python 举例。"
    third = "按刚才的语言再举个例子。"
    with TestClient(isolated_app(tmp_path), base_url=BASE) as c:
        pid = project(c)
        mid = upload(c, pid, source, "合成试件.txt")["id"]

    packets = []

    def reply(request):
        packet = json.loads(json.loads(request.content)["messages"][1]["content"])
        packets.append(packet)
        action = (
            "search:桦木试件" if packet["prompt"] == first and not packet["passages"] else "answer"
        )
        return fixed_response(fixed_body(packet, action))

    gate = ChatGateway(
        model=ChatModelGateway(
            enabled=True,
            base_url="http://127.0.0.1/v1",
            model="fixed-chat",
            transport=httpx.MockTransport(reply),
        ),
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset({mid})},
    )
    with TestClient(
        create_app(
            tmp_path,
            model=OpenAICompatibleModel(base_url="", model=""),
            enabled_activities={"chat"},
            research_sources={},
            runtime_v2=True,
            chat_gateway=gate,
        ),
        base_url=BASE,
    ) as c:
        legacy, native = urls(pid)

        def submit(prompt, selection, **fields):
            body = {
                "activity": "chat",
                "request_id": f"switch-{len(packets)}",
                "session_id": "examples",
                "material_ids": selection,
                "tools": ["materials"],
                "prompt": prompt,
            } | fields
            tid = c.post(legacy + "/runs/activity", json=body).raise_for_status().json()["run_id"]
            return observed(c, native + "/turns/" + tid, "completed")

        original = submit(first, [mid])
        assert source in original["text"]
        assert original["sources"][0]["quote"] == source
        submit(second, [])
        submit(third, [mid])
        submit("另一个会话。", [], session_id="different")

    second_packets = [p for p in packets if p["prompt"] == second]
    assert len(second_packets) == 1 and "stage" not in second_packets[0]
    for packet in second_packets:
        assert packet["history"] == [{"prompt": first}]
        assert packet["passages"] == [] and "previous_quotes" not in packet
        assert source not in json.dumps(packet, ensure_ascii=False)

    third_packets = [p for p in packets if p["prompt"] == third]
    assert len(third_packets) == 1 and "stage" not in third_packets[0]
    for packet in third_packets:
        assert [row["prompt"] for row in packet["history"]] == [first, second]
        assert packet["history"][-1] == {"prompt": second}

    other_packets = [p for p in packets if p["prompt"] == "另一个会话。"]
    assert [p["history"] for p in other_packets] == [[]]


def test_history_reads_across_an_existing_selection_reset_without_relaxing_explicit_parent(
    tmp_path,
):
    with TestClient(isolated_app(tmp_path), base_url=BASE) as c:
        pid = project(c)
        note = upload(c, pid, "卷尺用于测量。", "卷尺.txt")
    editions = {note["id"]: note["version"]}

    with closing(connect(tmp_path)) as db, db:
        register(
            db, pid, "older", session_id="history", material_ids=list(editions), editions=editions
        )
        db.execute(
            """UPDATE activity_runs SET state='completed',
               output='{"kind":"answer","text":"合成旧回答","sources":[]}' WHERE id='older'"""
        )
        register(db, pid, "changed", session_id="history")
        db.execute(
            """UPDATE activity_runs SET state='completed',
               output='{"kind":"answer","text":"合成较新回答","sources":[]}' WHERE id='changed'"""
        )
        # A pre-fix receipt on a selection change saved no parent link.
        db.execute("UPDATE runtime_chat_context SET parent=NULL WHERE turn_id='changed'")
        register(db, pid, "current", session_id="history")
        assert chat_context.load(db, pid, "current")["history"] == [
            {"prompt": "合成问题older"},
            {"prompt": "合成问题changed", "reply": "合成较新回答"},
        ]
        with pytest.raises(Conflict, match="资料版本不符"):
            register(db, pid, "explicit", session_id="history", parent_run_id="older")
