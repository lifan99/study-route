"""Differences between the two 24s must survive both a schema upgrade and a new import."""

import json
from contextlib import closing
from pathlib import Path

import httpx
from portable_multiformat import OfflineProvider, fixtures, project, upload
from test_app import api

from study_route.agent.runtime import OpenAICompatibleModel
from study_route.db import connect
from study_route.materials import library
from study_route.turns import store

GOAL = "在采样结果找到火山组乙 2025 温度及单位。"
ANSWER = "火山组乙 2025 温度看起来是 24℃。"


def check_turn(client, root, project_id, material):
    base = f"/api/projects/{project_id}"
    edition = f"{base}/materials/{material['id']}/versions/{material['version']}"
    units = []
    for n in (1, 2):
        unit = client.get(f"{edition}/units/{n}").raise_for_status().json()
        units.append({b["locator"]["range"]: b for b in unit["blocks"]})

    target = units[0]["C2"]
    preview = units[1]["A1:C2"]
    assert target["evidence_use"] == "eligible"
    assert target["text"] == "实验\t2025 温度（℃）\n火山组乙\t24"
    assert target["locator"]["sheet"] == "采样结果"
    assert target["locator"]["records"] == [1, 2] and target["locator"]["columns"] == ["A", "C"]
    assert units[0]["B2"]["text"] == "实验\t2024 温度（℃）\n火山组乙\t24"
    assert preview["evidence_use"] == "preview_only" and preview["locator"]["sheet"] == "复核记录"
    for n, block in ((1, target), (2, preview)):
        assert "preview_only" not in block["locator"]
        view = client.get(
            f"{edition}/units/{n}/view", params={"parser": "xlsx-2", "passage_id": block["id"]}
        ).raise_for_status()
        assert f'id="p-{block["id"]}" aria-current="location"' in view.text

    with closing(connect(root)) as db, db:
        rowid = db.execute(
            "SELECT passage_rowid FROM material_passages WHERE id=?", (preview["id"],)
        ).fetchone()[0]
        assert (
            db.execute("SELECT words FROM material_fts WHERE rowid=?", (rowid,)).fetchone() is None
        )
        # A stale index hit and a direct preview ID must each be rejected on their own.
        db.execute(
            "INSERT INTO material_fts(rowid,words) VALUES (?, ?)",
            (rowid, "previewtoken 火山组乙 采样 结果 2025 温度 单位 24"),
        )
        selected = [material["id"]]
        assert not library.search_candidates(db, project_id, selected, "previewtoken")
        ref = {"id": preview["id"], "material_id": material["id"], "version": material["version"]}
        for current in (True, False):
            assert not library.read_passages(
                db, project_id, selected, [ref], current_editions=current
            )

    turn = (
        client.post(
            base + "/turns",
            json={
                "submission_id": "double-24",
                "in_reply_to": None,
                "answer": ANSWER,
                "material_ids": [material["id"]],
            },
        )
        .raise_for_status()
        .json()
    )
    assert turn["state"] == "completed"
    assert turn["answer"] == ANSWER and turn["coverage"] == "full"
    assert (turn["status"], turn["reason"], turn["next_action"]) == (
        "unconfirmed",
        "assessment_uncertain",
        "ask_for_explanation",
    )
    assert turn["help_kind"] == "key_hint" and turn["key_hint_ids"] == []
    assert turn["support"] == []
    [cite] = turn["citations"]
    assert (cite["passage_id"], cite["version"], cite["quote"], cite["locator"]) == (
        target["id"],
        material["version"],
        target["text"],
        target["locator"],
    )
    with closing(connect(root)) as db:
        [saved] = store.snapshot(db, project_id)["turns"]
        assert saved["support"] == [cite] and saved["id"] == turn["id"]
    return target, preview


def check_model_materials(root, *, new_file=None):
    provider = OfflineProvider()
    requests = []

    def respond(request):
        body = json.loads(request.content)
        phase = body["response_format"]["json_schema"]["name"]
        requests.append((phase, json.loads(body["messages"][-1]["content"])))
        return provider.respond(request)

    model = OpenAICompatibleModel(
        base_url="http://127.0.0.1/v1", model="fixture", transport=httpx.MockTransport(respond)
    )
    with api(root, model) as client:
        if new_file is not None:
            base = project(client, GOAL)
            upload(client, base, "trials.xlsx", new_file).raise_for_status()
        with closing(connect(root)) as db:
            [p] = [
                row
                for row in store.list_projects(db)
                if row["id"] != db.execute("SELECT project_id FROM home_workspace").fetchone()[0]
            ]
            [material] = library.list_materials(db, p["id"])
        target, preview = check_turn(client, root, p["id"], material)

    assert [phase for phase, _ in requests] == ["material_coverage", "teaching_suggestion"]
    (_, coverage), (_, teaching) = requests
    assert coverage["goal"] == teaching["goal"] == GOAL
    assert coverage["question"] == teaching["question"] == ""
    assert "answer" not in coverage and "history" not in coverage
    assert teaching["answer"] == {"a1": ANSWER} and teaching["stage"] == "initial"
    assert teaching["history"] == [
        {"stage": "initial", "prompt": f"围绕「{GOAL}」，先用自己的话说说你目前的理解。"}
    ]
    assert teaching["material_coverage"] == {"status": "full", "missing_basis": ""}
    assert coverage["passages"] == teaching["passages"]
    entries = [(p["location"], p["text"]) for p in teaching["passages"]]
    assert (target["locator"]["label"], target["text"]) in entries
    assert all(
        loc != preview["locator"]["label"] and text != preview["text"] for loc, text in entries
    )
    return target["id"], preview["id"]


def test_5420cb9_excel_before_reimport(tmp_path):
    with closing(connect(tmp_path)) as db, db:
        db.executescript(store.SCHEMA)  # Build the old learning schema before loading its rows.
        db.executescript(
            (Path(__file__).parent / "fixtures/xlsx_5420cb9.sql").read_text(encoding="utf-8")
        )
        db.execute("ALTER TABLE materials ADD COLUMN library_id TEXT")
        db.execute("ALTER TABLE materials ADD COLUMN relative_directory TEXT NOT NULL DEFAULT ''")
        ids = db.execute(
            """SELECT p.id FROM material_passages p JOIN material_passage_locations l USING(passage_rowid)
               WHERE (p.page=1 AND json_extract(l.locator,'$.range')='C2')
                  OR json_extract(l.locator,'$.preview_only')=1 ORDER BY p.page"""
        ).fetchall()
    assert check_model_materials(tmp_path) == tuple(row[0] for row in ids)


def test_new_excel_import(tmp_path):
    check_model_materials(tmp_path, new_file=fixtures()["trials.xlsx"])
