import base64
import json
from contextlib import closing
from dataclasses import replace
from io import BytesIO
from threading import Event

import httpx
import pytest
from PIL import Image
from reportlab.pdfgen.canvas import Canvas
from test_chat_tool_planning import ModelScript, counting_gateway, loopback
from test_library_revocation import setup_library
from test_materials import pdf_bytes
from test_source_library_workflow import finish, submit

from study_route.db import connect
from study_route.materials import editions
from study_route.runtime import ledger


def picture():
    stream = BytesIO()
    pdf = Canvas(stream, pagesize=(100, 100))
    for color in ((1, 0, 0), (0, 0, 1)):
        pdf.setFillColorRGB(*color)
        pdf.rect(0, 0, 100, 100, fill=True)
        pdf.drawString(4, 4, "labels")
        pdf.showPage()
    pdf.save()
    return stream.getvalue()


@pytest.mark.parametrize(
    "mode",
    [
        "main",
        "separate",
        "unavailable",
        "fallback",
        "revoke",
        "unknown",
        "budget",
        "cancel",
        "repeat",
    ],
)
def test_exactly_one_visual_recipient_and_safe_resume(tmp_path, mode):
    from study_route.agent import vision
    from study_route.agent.turn_gateway import ModelGateway

    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        doc = editions.put(
            db,
            tmp_path,
            lid,
            "figure.pdf",
            pdf_bytes("other-page", "labels on this page.") if mode == "fallback" else picture(),
        )

    def plan(packet, script):
        if len(packet["tool_results"]) < (2 if mode == "repeat" else 1):
            return {
                "tool": "read_material_page",
                "arguments": {"material_id": doc.material_id, "page": 2, "view": "image"},
            }
        return None

    script = (
        ModelScript(plan)
        if mode == "fallback"
        else ModelScript(plan, answer=lambda p: {"text": "blue from chart", "citations": []})
    )
    images = []
    started, release = Event(), Event()

    def handle(request):
        data = json.loads(request.content)
        content = data["messages"][-1]["content"]
        if isinstance(content, str):
            return script(request)
        assert len(content) == 2 and "history" not in content[0]["text"]
        png = content[1]["image_url"]["url"].split(",")[1]
        with Image.open(BytesIO(base64.b64decode(png))) as image:
            assert image.convert("RGB").getpixel((50, 50)) == (0, 0, 255)
        images.append((data["model"], png))
        if mode == "cancel":
            started.set()
            assert release.wait(10)
        if mode == "revoke":
            with closing(connect(tmp_path)) as db, db:
                vision.set_enabled(db, config, False)
        if mode == "unknown":
            raise httpx.ReadTimeout("test")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"description": "blue figure"})},
                    }
                ],
                "usage": {"total_tokens": 10, "prompt_tokens": 6, "completion_tokens": 4},
            },
        )

    transport = httpx.MockTransport(handle)
    gate = counting_gateway(pid, [], script, {"local": 0})
    auxiliary = ModelGateway(
        base_url="http://127.0.0.1:9989/v1",
        enabled=True,
        model="eyes",
        api_key="fake-key",
        transport=transport,
    )
    config = vision.Vision(tmp_path, mode == "main", auxiliary)
    gate = replace(
        gate,
        model=replace(gate.model, transport=transport),
        vision=config,
        max_model_calls=1 if mode == "budget" else 8,
    )
    with loopback(tmp_path, gate) as c:
        settings = "/api/settings/vision"
        assert "fake-key" not in c.get(settings).text
        if mode not in ("unavailable", "fallback"):
            c.put(
                settings, json={"enabled": True, "revision": c.get(settings).json()["revision"]}
            ).raise_for_status()
        base = f"/api/projects/{pid}"
        tid = submit(c, base, "figure", prompt="read chart")
        phase = {
            "revoke": "interrupted",
            "unknown": "reconciliation_required",
            "budget": "failed",
        }.get(mode, "completed")
        if mode == "cancel":
            try:
                assert started.wait(8)
                url = f"/api/v2/projects/{pid}/turns/{tid}"
                c.post(
                    url + "/commands",
                    json={
                        "action": "cancel",
                        "command_id": "stop",
                        "expected_revision": c.get(url).json()["revision"],
                    },
                ).raise_for_status()
            finally:
                release.set()
            phase = "canceled"
        view = finish(c, base, tid, phase)
        assert len(images) == (0 if mode in ("unavailable", "fallback", "budget") else 1)
        if mode in ("main", "separate"):
            assert images[0][0] == ("eyes" if mode == "separate" else "fixed-chat")
            assert "blue figure" in json.dumps(script.packets)
            history = c.get(base + "/chats/figure").json()
            source = history["messages"][0]["visual_sources"][0]
            assert source["page"] == 2
            page_url = base + f"/materials/{doc.material_id}/versions/{doc.version}/pages/2/image"
            opened = c.get(page_url, params={"turn_id": tid}).raise_for_status()
            with Image.open(BytesIO(opened.content)) as image:
                assert image.convert("RGB").getpixel((50, 50)) == (0, 0, 255)
            assert c.get(page_url.replace("/2/", "/1/"), params={"turn_id": tid}).status_code == 404
        if mode == "unavailable":
            assert "看图" in view["text"] and not view["sources"]
        if mode == "fallback":
            assert "other-page" not in str(script.packets) and "labels" in str(script.packets)
            assert (
                "看图" in view["text"]
                and "labels" in view["text"]
                and view["sources"][0]["page"] == 2
            )
        with closing(connect(tmp_path)) as db:
            saved = " ".join(db.iterdump())
            assert "fake-key" not in saved and "data:image/" not in saved
            if images:
                assert images[0][1] not in saved
                records = db.execute(
                    """SELECT i.refs,t.parents FROM chat_model_inputs i
                    JOIN agent_task_inputs t USING(turn_id,step)
                    WHERE i.turn_id=? AND i.step GLOB 'vision.*'""",
                    (tid,),
                ).fetchall()
                assert len(records) == 1
                refs, parents = records[0]
                assert f"edition:{doc.material_id}:{doc.version}" in json.loads(refs)
                assert any(r.startswith("slot:read.") for r in json.loads(refs))
                assert [json.loads(p) for p in json.loads(parents)] == [[tid, "plan.0"]]
                assert ledger.spent(db, tid)[1] == len(script.packets) + 1
        if mode in ("revoke", "unknown", "cancel"):
            assert "blue figure" not in str(script.packets) and "blue figure" not in saved


def test_cannot_enable_a_changed_visual_recipient(tmp_path):
    from study_route.agent import vision
    from study_route.agent.turn_gateway import ModelGateway

    pid, _, _ = setup_library(tmp_path)
    gateway = counting_gateway(pid, [], ModelScript(lambda *_: None), {"local": 0})

    def at(port):
        return replace(
            gateway,
            vision=vision.Vision(
                tmp_path,
                False,
                ModelGateway(enabled=True, base_url=f"http://127.0.0.1:{port}/v1", model="eye"),
            ),
        )

    path = "/api/settings/vision"
    with loopback(tmp_path, at(9987)) as c:
        shown = c.get(path).json()
    with loopback(tmp_path, at(9988)) as c:
        actual = c.get(path).json()
        assert "9987" in shown["recipient"] and "9988" in actual["recipient"]
        assert c.put(path, json={"enabled": True, "revision": shown["revision"]}).status_code == 409
        assert not c.get(path).json()["enabled"]
        assert c.put(path, json={"enabled": True, "revision": actual["revision"]}).json()["enabled"]
        assert (
            c.put(path, json={"enabled": True, "revision": actual["revision"]}).status_code == 409
        )
