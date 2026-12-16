"""Observe both serialized requests from the real HTTP study flow, with an in-memory model."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from study_route.agent.runtime import OpenAICompatibleModel
from study_route.app import create_app
from study_route.materials import library

SAMPLES = Path(__file__).resolve().parents[1] / "examples" / "materials"
A = "速度既有大小，也有方向。"
B = "行车记录中，汽车在两个时刻的仪表盘读数都是每小时三十千米。"
OLD_ANSWER = "我在青禾页边写下了备注。"
QUESTION = "怎样比较汽车在两个时刻的速度？请从大小或方向中任选一个角度解释。"


class ModelHistoryScopeTest(unittest.TestCase):
    def setUp(self):
        self.payloads = []
        self.fail_teaching = False
        data = self.enterContext(tempfile.TemporaryDirectory())
        model = OpenAICompatibleModel(
            base_url="http://127.0.0.1:1/v1",
            model="offline",
            transport=httpx.MockTransport(self.respond),
        )
        self.client = self.enterContext(
            TestClient(create_app(Path(data), model), base_url="http://127.0.0.1:8787")
        )
        project = self.client.post("/api/projects", json={"title": "合成案例", "goal": QUESTION})
        self.base = "/api/projects/" + project.raise_for_status().json()["id"]
        self.a = self.upload("速度与方向.pdf")
        self.b = self.upload("仪表盘观察.pdf")
        self.parent = None
        self.sequence = 0

    def upload(self, sample, name=None):
        response = self.client.post(
            self.base + "/materials",
            files={"file": (name or sample, (SAMPLES / sample).read_bytes(), "application/pdf")},
        )
        return response.raise_for_status().json()["id"]

    def respond(self, request):
        body = json.loads(request.content)
        phase = body["response_format"]["json_schema"]["name"]
        self.payloads.append((phase, body))
        data = json.loads(body["messages"][-1]["content"])
        if phase == "material_coverage":
            has_basis = any(q in text for text in data["passages"] for q in (A, B))
            result = {
                "status": "full" if has_basis else "missing",
                "missing_basis": "" if has_basis else "缺少比较依据",
            }
        else:
            self.assertEqual(phase, "teaching_suggestion")
            if self.fail_teaching:
                return httpx.Response(503)
            quote, page = next((q, p) for p in data["passages"] for q in (A, B) if q in p["text"])
            ref = {"passage_id": page["id"], "quote": quote}
            sufficient = "我的完整解释" in data["answer"]["a1"]
            result = {
                "answer_excerpt_id": "a1",
                "sufficiency": "sufficient" if sufficient else "insufficient",
                "support": [ref],
                "help_kind": "clarification" if sufficient else "key_hint",
                "citations": [] if sufficient else [ref],
                "text": quote,
                "transfer_prompt": "",
            }
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(result, ensure_ascii=False)},
                    }
                ]
            },
        )

    def turn(
        self, materials, answer=QUESTION, *, phases=("material_coverage", "teaching_suggestion")
    ):
        self.sequence += 1
        self.payloads.clear()
        response = (
            self.client.post(
                self.base + "/turns",
                json={
                    "submission_id": str(self.sequence),
                    "in_reply_to": self.parent,
                    "answer": answer,
                    "material_ids": materials,
                },
            )
            .raise_for_status()
            .json()
        )
        self.assertEqual([phase for phase, _ in self.payloads], list(phases))
        if response["state"] == "completed":
            self.parent = response["id"]
            self.client.post(self.base + "/turns/" + self.parent + "/receipt").raise_for_status()
        return response

    def assert_private(self, *markers):
        for phase, data in self.payloads:
            for marker in markers:
                self.assertFalse(
                    marker in json.dumps(data, ensure_ascii=False),
                    f"{phase} unexpectedly contained {marker!r}",
                )

    def test_cut_old_words_but_keep_local_evidence_of_help(self):
        first = self.turn([self.a], OLD_ANSWER)
        self.assertEqual(first["citations"][0]["quote"], A)
        second = self.turn(
            [self.b], "我的完整解释是两次仪表盘读数相同，说明这两个时刻汽车的速率相同。"
        )
        self.assertEqual(second["status"], "assisted")
        self.assertEqual(second["key_hint_ids"], [first["id"]])
        self.assertEqual(self.client.get(self.base).json()["turns"][0]["answer"], OLD_ANSWER)
        self.assert_private(OLD_ANSWER, A)
        teaching = json.loads(self.payloads[-1][1]["messages"][-1]["content"])
        self.assertIn(B, teaching["passages"][0]["text"])

    def test_same_selection_keeps_conversation_even_if_reordered(self):
        self.turn([self.a, self.b], OLD_ANSWER)
        self.turn([self.b, self.a])
        history = json.loads(self.payloads[-1][1]["messages"][-1]["content"])["history"]
        self.assertIn(OLD_ANSWER, [h.get("answer") for h in history])

    def test_student_may_explicitly_repeat_the_old_quote_in_new_answer(self):
        self.turn([self.a], OLD_ANSWER)
        self.turn([self.b], A)
        for phase, body in self.payloads:
            data = json.loads(body["messages"][-1]["content"])
            if phase == "teaching_suggestion":
                self.assertIn(A, json.dumps(data.pop("answer"), ensure_ascii=False), phase)
            else:
                self.assertNotIn("answer", data)
            self.assertNotIn(A, json.dumps(data, ensure_ascii=False), phase)
        self.assert_private(OLD_ANSWER)

    def test_returning_to_a_after_a_failed_b_turn_does_not_restore_old_dialogue(self):
        self.turn([self.a], OLD_ANSWER)
        self.fail_teaching = True
        self.assertEqual(self.turn([self.b])["state"], "failed")
        self.fail_teaching = False
        self.turn([self.a])
        self.assert_private(OLD_ANSWER)

    def test_retry_after_restoring_an_older_edition_starts_fresh(self):
        self.turn([self.a], OLD_ANSWER)
        self.upload("仪表盘观察.pdf", name="速度与方向.pdf")
        self.fail_teaching = True
        self.assertEqual(self.turn([self.a])["state"], "failed")
        self.upload("速度与方向.pdf")
        self.fail_teaching = False
        self.sequence -= 1  # A retry sends the same id, answer and selected material IDs.
        self.turn([self.a])
        self.assert_private(OLD_ANSWER)

    def test_retry_in_the_same_edition_keeps_its_original_history(self):
        self.turn([self.a], OLD_ANSWER)
        self.fail_teaching = True
        self.assertEqual(self.turn([self.a])["state"], "failed")
        self.fail_teaching = False
        self.sequence -= 1
        self.turn([self.a])
        history = json.loads(self.payloads[-1][1]["messages"][-1]["content"])["history"]
        self.assertIn(OLD_ANSWER, [h.get("answer") for h in history])

    def test_read_failure_preserves_retrieved_sources_and_history_for_retry(self):
        self.turn([self.a], OLD_ANSWER)
        with patch.object(library, "page_issues", side_effect=RuntimeError("unavailable")):
            failed = self.turn([self.a], phases=())
        self.assertEqual(failed["error_code"], "processing_failed")
        self.assertEqual({p["material_id"] for p in failed["retrieved"]}, {self.a})
        self.sequence -= 1
        retried = self.turn([self.a])
        self.assertEqual(retried["id"], failed["id"])
        history = json.loads(self.payloads[-1][1]["messages"][-1]["content"])["history"]
        self.assertIn(OLD_ANSWER, [entry.get("answer") for entry in history])

    def test_replacing_a_pdf_under_the_same_name_starts_fresh(self):
        self.turn([self.a], OLD_ANSWER)
        self.assertEqual(self.upload("仪表盘观察.pdf", name="速度与方向.pdf"), self.a)
        self.turn([self.a])
        self.assert_private(A, OLD_ANSWER)


if __name__ == "__main__":
    unittest.main()
