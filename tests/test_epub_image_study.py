"""A real upload, optional OCR draft and study submission using an EPUB and blackboard photo."""

from io import BytesIO

import pytest
from PIL import Image, ImageDraw
from test_app import api
from test_epub_materials import book

from study_route.agent.runtime import TutorReply

DEFINITION = "速度同时包含速率和方向，方向变化也会导致速度变化。"
PHOTO = "黑板.jpg"


def board_photo():
    raw = BytesIO()
    with Image.new("RGB", (360, 100), "white") as image:
        ImageDraw.Draw(image).text((15, 25), "v = 24 km/h", fill="black")
        image.save(raw, "JPEG")
    return raw.getvalue()


@pytest.mark.parametrize(
    "requires_photo", [True, False], ids=["read_blackboard", "textbook_definition"]
)
def test_readable_chapter_can_support_its_own_claim_but_not_the_blackboard_value(
    tmp_path, monkeypatch, requires_photo
):
    from study_route.materials import ocr

    class Tutor:
        def reply(self, *, answer, passages, stage, reading_issues=None, **kwargs):
            assert [(p["name"], p["text"]) for p in passages] == [("运动.epub", DEFINITION)]
            if stage != "transfer":
                assert any(i["name"] == PHOTO and i["kind"] == "needs_ocr" for i in reading_issues)
            ref = {"passage_id": passages[0]["id"], "quote": DEFINITION}
            return TutorReply(
                "sufficient",
                answer,
                "请另举一个例子。",
                "clarification",
                [ref],
                "怎样解释指针转弯？",
                support=[ref],
                coverage="full",
                readable_basis=not requires_photo,
            )

    # Keep both native-image rendering and SQLite real. Only the OCR engine and tutor are fixed.
    monkeypatch.setattr(ocr, "_recognize_png", lambda _: "v = 42 km/h")
    goal = "用黑板的速度数值和课文定义解释转弯。" if requires_photo else "用速度的定义解释转弯。"
    answer = "仪表盘上是 24。车转弯时方向变了，所以速度也会变。"
    with api(tmp_path, Tutor()) as client:
        pid = (
            client.post("/api/projects", json={"title": "黑板与课文", "goal": goal})
            .raise_for_status()
            .json()["id"]
        )
        base = f"/api/projects/{pid}"
        ebook = (
            client.post(
                base + "/materials",
                files={"file": ("运动.epub", book({"z": f"<p>{DEFINITION}</p>"}, spine=("z",)))},
            )
            .raise_for_status()
            .json()
        )
        picture = (
            client.post(base + "/materials", files={"file": (PHOTO, board_photo())})
            .raise_for_status()
            .json()
        )
        image_url = f"{base}/materials/{picture['id']}/versions/{picture['version']}/image"
        draft = client.post(image_url + "/ocr").raise_for_status().json()
        assert draft["text"] == "v = 42 km/h"

        response = (
            client.post(
                base + "/turns",
                json={
                    "answer": answer,
                    "submission_id": "board-and-reader",
                    "material_ids": [ebook["id"], picture["id"]],
                },
            )
            .raise_for_status()
            .json()
        )
        assert response["state"] == "completed"
        assert client.get(base).raise_for_status().json()["turns"][0]["answer"] == answer
        if requires_photo:
            assert response["status"] == "unconfirmed" and response["sufficiency"] == "unknown"
            assert not response["citations"] and not response["support"]
            assert PHOTO in response["text"] and "原图" in response["text"]
        else:
            assert response["next_action"] == "verify_in_new_situation"
            assert not response["citations"]
            client.post(f"{base}/turns/{response['id']}/receipt").raise_for_status()
            transfer = (
                client.post(
                    base + "/turns",
                    json={
                        "answer": "钟的秒针针尖不断改变方向，所以速度也一直变化。",
                        "submission_id": "new-motion",
                        "in_reply_to": response["id"],
                        "material_ids": [ebook["id"], picture["id"]],
                    },
                )
                .raise_for_status()
                .json()
            )
            assert transfer["next_action"] == "complete_goal"
            (citation,) = transfer["support"]
            assert citation["quote"] == DEFINITION
            location = citation["locator"]
            assert (location["resource"], location["paragraph"]) == ("OPS/text/z.xhtml", 1)
            edition = f"{base}/materials/{ebook['id']}/versions/{ebook['version']}"
            view = client.get(edition + f"/units/{location['unit']}/view").raise_for_status()
            assert DEFINITION in view.text
