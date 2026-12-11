import base64
import json
from contextlib import closing
from dataclasses import replace
from io import BytesIO

import httpx
import pytest
from PIL import Image
from reportlab.pdfgen.canvas import Canvas
from test_chat_tool_planning import ModelScript, counting_gateway, loopback
from test_knowledge_workflow import finish, submit
from test_library_revocation import setup_library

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


@pytest.mark.parametrize("mode", ["main", "separate", "unavailable", "revoke", "unknown", "budget"])
def test_exactly_one_visual_recipient_and_safe_resume(tmp_path, mode):
    from study_route.agent import vision
    from study_route.agent.turn_gateway import ModelGateway

    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        doc = editions.put(db, tmp_path, lid, "figure.pdf", picture())

    def plan(packet, script):
        if not packet["tool_results"]:
            return {
                "action": "use_tool",
                "tool": "read_material_page",
                "arguments": {"material_id": doc.material_id, "page": 2, "view": "image"},
                "source_required": False,
            }
        return {"action": "answer", "source_required": False}

    script = ModelScript(plan, answer=lambda p: {"text": "blue from chart", "citations": []})
    images = []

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
        if mode != "unavailable":
            c.put(settings, json={"enabled": True}).raise_for_status()
        base = f"/api/projects/{pid}"
        tid = submit(c, base, "figure", prompt="read chart")
        phase = {"revoke": "failed", "unknown": "reconciliation_required", "budget": "failed"}.get(
            mode, "completed"
        )
        view = finish(c, base, tid, phase)
        assert len(images) == (0 if mode in ("unavailable", "budget") else 1)
        if mode in ("main", "separate"):
            assert images[0][0] == ("eyes" if mode == "separate" else "fixed-chat")
            assert "blue figure" in json.dumps(script.packets)
            history = c.get(base + "/chats/figure").json()
            assert history["messages"][0]["visual_sources"][0]["page"] == 2
        if mode == "unavailable":
            assert "看图" in str(view)
        with closing(connect(tmp_path)) as db:
            saved = " ".join(db.iterdump())
            assert "fake-key" not in saved and "data:image/" not in saved
            if images:
                assert images[0][1] not in saved
                assert ledger.spent(db, tid)[1] == len(script.packets) + 1
        if mode in ("revoke", "unknown"):
            assert "blue figure" not in str(script.packets) and "blue figure" not in saved
