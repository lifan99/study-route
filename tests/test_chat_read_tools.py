"""Acceptance-only tools. Production never imports these definitions."""

from contextlib import closing
from dataclasses import replace

import pytest
from chat_activity_client import answer_wait, clarification, continue_after_restart
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field
from test_chat_tool_planning import ModelScript, calls, counting_gateway, loopback
from test_materials import pdf_bytes
from test_runtime_kernel import BASE, observed, project

from study_route.app import create_app
from study_route.db import connect
from study_route.materials import library, turn_evidence
from study_route.runtime import ledger
from study_route.tools import ToolDefinition, ToolResult
from study_route.tools.catalog import ToolFact
from study_route.tools.library_tools import search_fact


class Directory(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Page(Directory):
    material_id: str = Field(min_length=1, max_length=128)
    page: int = Field(ge=1)


def directory(bound, execution):
    def read(db, pid, editions, passage_id):
        materials = []
        for mid, version in editions.items():
            edition = library.edition_info(db, pid, mid, version)
            materials.append({"id": mid, "name": edition["name"][:160]})
        return {"information": {"materials": materials}, "refs": []}

    result = execution.read_tool(bound.slot, read)
    return ToolResult("read", information=result["information"])


def page(bound, execution):
    def read(db, pid, editions, passage_id):
        mid = bound.arguments["material_id"]
        version = editions.get(mid)
        if version is None:
            return {"refs": []}
        try:
            blocks = library.unit_contents(db, pid, mid, version, bound.arguments["page"])
        except FileNotFoundError:
            return {"refs": []}
        hits = [
            {"material_id": mid, "version": version, "id": item["id"]}
            for item in blocks
            if passage_id is None or passage_id == item["id"]
        ]
        rows = library.read_passages(db, pid, [mid], hits)
        return {"refs": [turn_evidence.reference(row) for row in rows[:5]]}

    result = execution.read_tool(bound.slot, read)
    return ToolResult(
        "read",
        information={"passage_count": len(result["refs"])},
        refs=tuple(r["passage_id"] for r in result["refs"]),
    )


def definition(name, schema, execute, description):
    return ToolDefinition(
        name=name,
        version="1.0.0",
        description=description,
        parameters=schema,
        channel="read",
        visible=lambda view: True,
        normalize=lambda args, context: args.model_dump(),
        restore=lambda args, context: args,
        execute=execute,
        project=search_fact
        if execute is page
        else lambda bound, result: ToolFact(
            "information", result.status, (), result.information, True
        ),
        produces_evidence=execute is page,
    )


READS = (
    definition("list_selected", Directory, directory, "列出本轮选定的资料。"),
    definition("read_page", Page, page, "按一基页码读取已选资料的可引用原文。"),
)


def request_tool(name, /, **arguments):
    return {"tool": name, "arguments": arguments}


def send(client, pid, docs, *, prompt, key="home", **fields):
    path = f"/api/projects/{pid}/runs/activity"
    req = {
        "session_id": "fixture",
        "request_id": key,
        "activity": "chat",
        "tools": ["materials"],
        "prompt": prompt,
        "material_ids": [d["id"] for d in docs],
        "editions": {d["id"]: d["version"] for d in docs},
        **fields,
    }
    tid = client.post(path, json=req).raise_for_status().json()["run_id"]
    assert client.get(path + "/receipts/" + key).raise_for_status().json()["run_id"] == tid
    return tid, f"/api/v2/projects/{pid}/turns/{tid}"


@pytest.fixture
def documents(tmp_path):
    with TestClient(create_app(tmp_path, research_sources={}), base_url=BASE) as client:
        pid = project(client)

        def upload(name, pages):
            return (
                client.post(
                    f"/api/projects/{pid}/materials",
                    files={"file": (name, pdf_bytes(*pages), "application/pdf")},
                )
                .raise_for_status()
                .json()
            )

        doc = upload(
            "selected.pdf", ["early"] * 5 + ["Six marker.", "Seven marker.", "Eight marker."]
        )
        other = upload("private-title.pdf", ["Private marker."] * 7)
    with closing(connect(tmp_path)) as db, db:
        # A separate, preview-only block shares the same physical page and parser.
        row = db.execute(
            "SELECT * FROM material_passages WHERE material_id=? AND page=7", (doc["id"],)
        ).fetchone()
        rid = db.execute(
            """INSERT INTO material_passages(id,material_id,version,page,text,evidence_use)
                            VALUES('preview-marker',?,?,7,'Preview marker.','preview_only')""",
            (doc["id"], doc["version"]),
        ).lastrowid
        location = dict(
            db.execute(
                "SELECT * FROM material_passage_locations WHERE passage_rowid=?",
                (row["passage_rowid"],),
            ).fetchone()
        )
        location["passage_rowid"] = rid
        db.execute(
            "INSERT INTO material_passage_locations ("
            + ",".join(location)
            + ") VALUES ("
            + ",".join("?" for _ in location)
            + ")",
            tuple(location.values()),
        )
    return pid, doc, other


@pytest.mark.parametrize(
    "mode",
    [
        "page",
        "compare",
        "reader",
        "preview_only",
        "foreign",
        "empty",
        "wrong_type",
        "extra",
        "limit",
    ],
)
def test_reads_through_home_and_reader(tmp_path, documents, mode):
    pid, doc, other = documents
    counts = {"local": 0}
    leaked = []

    def plan(packet, script):
        previous = packet["tool_results"]
        if not previous:
            return request_tool("list_selected")
        selected = previous[0]["data"]["materials"]
        if mode == "empty":
            assert selected == []
            return None
        assert selected == [{"id": doc["id"], "name": "selected.pdf"}]
        if len(previous) == 1:
            if mode == "limit":
                assert "search_materials" not in [t["name"] for t in packet["tools"]]
                return request_tool("search_materials", query="marker")
            args = {
                "material_id": other["id"] if mode == "foreign" else selected[0]["id"],
                "page": "7" if mode == "wrong_type" else 7,
            }
            if mode == "extra":
                args["project_id"] = pid
            return request_tool("read_page", **args)
        if mode == "compare" and len(previous) == 2:
            return request_tool("read_page", material_id=selected[0]["id"], page=6)
        return None

    def verify(packet):
        return {
            "answers_question": True,
            "checks": [
                {"claim": i, "verdict": "supported", "sources": [i]}
                for i in range(len(packet["claims"]))
            ],
        }

    script = ModelScript(plan, verify=verify)
    gate = replace(counting_gateway(pid, [doc["id"]], script, counts), max_searches=0)
    with loopback(tmp_path, gate, extra=READS, web=leaked.append) as client:
        fields = {}
        if mode == "reader":
            path = f"/api/projects/{pid}/materials/{doc['id']}/versions/{doc['version']}/units/6"
            with closing(connect(tmp_path)) as db:
                passage = library.unit_contents(db, pid, doc["id"], doc["version"], 6)[0]
            assert client.get(path).is_success
            fields["source"] = {
                "material_id": doc["id"],
                "version": doc["version"],
                "unit": 6,
                "passage_id": passage["id"],
            }
        if mode == "preview_only":
            with closing(connect(tmp_path)) as db, db:
                db.execute(
                    "UPDATE material_passages SET evidence_use='preview_only' WHERE material_id=? AND page=7",
                    (doc["id"],),
                )
        tid, url = send(
            client,
            pid,
            [] if mode == "empty" else [doc],
            prompt={"compare": "Compare pages 6 and 7.", "reader": "Explain my selection."}.get(
                mode, "Read page 7."
            ),
            **fields,
        )
        status = "failed" if mode == "limit" else "completed"
        view = observed(client, url, status)
        journal = calls(client, url)
        read_rows = [r for r in journal["calls"] if r["step"].startswith("read.")]
        expected_reads = (
            1
            if mode in {"empty", "extra", "wrong_type", "limit"}
            else 3
            if mode == "compare"
            else 2
        )
        assert len(read_rows) == expected_reads and all(r["attempts"] == 1 for r in read_rows)
        assert not counts["local"] and not leaked
        assert not any(
            r["step"].startswith(("search.", "external.")) and r["step"] != "search.seed"
            for r in journal["calls"]
        )
        with closing(connect(tmp_path)) as db:
            searches, models, _ = ledger.spent(db, tid)
        assert searches == 0 and models == len(script.stages)
        packets = str(script.packets)
        assert "Private marker." not in packets and "private-title.pdf" not in packets
        assert "Preview marker." not in packets and "Eight marker." not in packets
        if mode in {"page", "reader", "compare"}:
            expected = {"page": {7}, "reader": {6}, "compare": {6, 7}}[mode]
            assert {ref["page"] for ref in view["sources"]} == expected
            for ref in view["sources"]:
                path = f"/api/projects/{pid}/materials/{ref['material_id']}/versions/{ref['version']}/units/{ref['page']}/view"
                opened = client.get(
                    path, params={"passage_id": ref["passage_id"]}
                ).raise_for_status()
                assert ref["quote"] in opened.text
            if mode == "reader":
                assert "Seven marker." not in packets
            if mode == "page":
                assert "Six marker." not in packets
        else:
            assert view["sources"] == []
        if mode in {"foreign", "preview_only"}:
            assert view["reason"] == "missing_evidence"
        if mode in {"wrong_type", "extra"}:
            assert (
                view["reason"] == "partial" and script.packets[-1]["blocked"] == "invalid_arguments"
            )
        if mode == "limit":
            assert view["reason"] == "model_output_invalid"


@pytest.mark.parametrize("change", ["same", "revoked", "replaced"])
def test_saved_read_is_rechecked_before_continuation(tmp_path, documents, change):
    pid, doc, _ = documents

    def plan(packet, script):
        if not packet["tool_results"]:
            return request_tool("list_selected")
        if len(packet["tool_results"]) == 1:
            mid = packet["tool_results"][0]["data"]["materials"][0]["id"]
            return request_tool("read_page", material_id=mid, page=7)
        if not clarification(packet):
            return {
                "tool": "ask_user",
                "arguments": {"questions": [{"question_id": "detail", "text": "Which marker?"}]},
            }
        return None

    first = ModelScript(plan)
    with loopback(
        tmp_path, counting_gateway(pid, [doc["id"]], first, {"local": 0}), extra=READS
    ) as client:
        tid, url = send(client, pid, [doc], prompt="Read page 7")
        observed(client, url, "waiting_input")
        card = client.get(f"/api/projects/{pid}/runs/activity/{tid}").json()["chat_runtime"][
            "pending"
        ]
        assert len(first.packets) == 3
        if change == "replaced":
            replaced = (
                client.post(
                    f"/api/projects/{pid}/materials",
                    files={"file": ("selected.pdf", pdf_bytes("Replacement."), "application/pdf")},
                )
                .raise_for_status()
                .json()
            )
            assert replaced["id"] == doc["id"] and replaced["version"] != doc["version"]
    second = ModelScript(plan)
    permitted = [] if change == "revoked" else [doc["id"]]
    with loopback(
        tmp_path, counting_gateway(pid, permitted, second, {"local": 0}), extra=READS
    ) as client:
        endpoint = f"/api/projects/{pid}/runs/activity/{tid}"
        from test_task_api import listing

        base = f"/api/projects/{pid}"
        (task,) = listing(client, base, "fixture")
        assert task["pause_reason"] == "restart" and not second.packets
        assert answer_wait(client, endpoint, "the marker", card=card).status_code == 409
        if change == "same":
            continue_after_restart(client, base, session="fixture", run=endpoint)
            answer_wait(client, endpoint, "the marker", command="reply").raise_for_status()
            view = observed(client, url, "completed")
            assert view["sources"][0]["page"] == 7 and second.stages == ["decide", "verify"]
        else:
            continue_after_restart(client, base, session="fixture", run=endpoint)
            assert (
                answer_wait(client, endpoint, "the marker", card=card, command="reply").status_code
                == 409
            )
            assert not second.packets and observed(client, url, "waiting_input")["text"] is None
        with closing(connect(tmp_path)) as db:
            rows = db.execute(
                "SELECT step,attempts FROM runtime_calls WHERE turn_id=? AND step GLOB 'read.*' ORDER BY step",
                (tid,),
            ).fetchall()
            assert [tuple(row) for row in rows] == [("read.1", 1), ("read.2", 1)]


def test_reader_followup_keeps_user_history_and_only_the_new_selected_evidence(tmp_path, documents):
    pid, doc, _ = documents

    def plan(packet, _script):
        if not packet["tool_results"]:
            return request_tool("list_selected")
        if len(packet["tool_results"]) == 1:
            mid = packet["tool_results"][0]["data"]["materials"][0]["id"]
            page = 6 if packet["prompt"].startswith("Six") else 7
            return request_tool("read_page", material_id=mid, page=page)
        return None

    script = ModelScript(plan)
    with loopback(
        tmp_path, counting_gateway(pid, [doc["id"]], script, {"local": 0}), extra=READS
    ) as client:
        for page, prompt in [
            (6, "Six marker. Explain the selection."),
            (7, "Explain this selection only."),
        ]:
            with closing(connect(tmp_path)) as db:
                block = library.unit_contents(db, pid, doc["id"], doc["version"], page)[0]
            start = len(script.packets)
            _, url = send(
                client,
                pid,
                [doc],
                prompt=prompt,
                key=f"selected-{page}",
                source={
                    "material_id": doc["id"],
                    "version": doc["version"],
                    "unit": page,
                    "passage_id": block["id"],
                },
            )
            view = observed(client, url, "completed")
            assert {ref["page"] for ref in view["sources"]} == {page}
            if page == 7:
                later = script.packets[start:]
                assert any("Six marker." in str(p["history"]) for p in later)
                assert all("Six marker." not in str(p["passages"]) for p in later)
                assert "Six marker." not in view["text"]
