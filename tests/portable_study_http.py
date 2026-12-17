"""用解压版的 runtime/python.exe 执行本文件，并传入解压目录。"""

import argparse
import json
import socket
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import uvicorn

from study_route import app
from study_route.agent.runtime import OpenAICompatibleModel

GOAL = "比较汽车匀速转弯时速度的大小和方向是否发生变化。"
TURNING = "汽车以不变的速率转弯时，速度的方向改变，所以速度发生变化。"
READINGS = "行车记录中，汽车在两个时刻的仪表盘读数都是每小时三十千米。"
INITIAL = "从仪表盘读数看速率相同，转弯使方向不同，因此速度改变。"
TRANSFER = "即使仪表盘两次都读每小时三十千米，乘客的运动方向改变，速度仍不同。"


class OfflineProvider:
    def __init__(self):
        self.requests = []

    def respond(self, request):
        body = json.loads(request.content)
        phase = body["response_format"]["json_schema"]["name"]
        data = json.loads(body["messages"][-1]["content"])
        self.requests.append((phase, data))
        if phase == "material_coverage":
            if any(TURNING in p for p in data["passages"]):
                result = {"status": "full", "missing_basis": ""}
            elif any(READINGS in p for p in data["passages"]):
                result = {"status": "partial", "missing_basis": "方向"}
            else:
                result = {"status": "missing", "missing_basis": GOAL}
        else:
            assert phase == "teaching_suggestion"
            passage, quote = next(
                (p, q) for q in (TURNING, READINGS) for p in data["passages"] if q in p["text"]
            )
            # 故意让教学阶段在 partial 时也返回充分，验证应用最终能否拦住。
            result = {
                "sufficiency": "sufficient",
                "answer_excerpt_id": "a1",
                "support": [{"passage_id": passage["id"], "quote": quote}],
                "help_kind": "clarification",
                "citations": [],
                "text": "请说明理由。",
                "transfer_prompt": "",
            }
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}]
            },
        )


@contextmanager
def serve(root, provider):
    model = OpenAICompatibleModel(
        base_url="http://127.0.0.1:1/v1",
        model="offline",
        transport=httpx.MockTransport(provider.respond),
    )
    server = uvicorn.Server(
        uvicorn.Config(app.create_app(root, model), access_log=False, log_level="warning")
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                if not thread.is_alive():
                    raise RuntimeError("便携包 HTTP 服务意外停止")
                time.sleep(0.05)
            else:
                raise RuntimeError("便携包 HTTP 服务未就绪")
            with httpx.Client(base_url=url, trust_env=False, timeout=20) as client:
                yield client
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive(), "便携包 HTTP 服务没有如期结束"


def run(client, samples, provider, *, withdraw):
    project = (
        client.post("/api/projects", json={"title": "离线验收", "goal": GOAL})
        .raise_for_status()
        .json()
    )
    base = "/api/projects/" + project["id"]
    assert client.get(base).raise_for_status().json()["project"]["goal"] == GOAL
    materials = []
    for name in ("速度与方向.pdf", "仪表盘观察.pdf"):
        response = client.post(
            base + "/materials",
            files={"file": (name, (samples / name).read_bytes(), "application/pdf")},
        )
        materials.append(response.raise_for_status().json()["id"])
    velocity, readings = materials
    parent = None

    def submit(key, answer, selected):
        nonlocal parent
        provider.requests.clear()
        res = client.post(
            base + "/turns",
            json={
                "submission_id": key,
                "answer": answer,
                "material_ids": selected,
                "in_reply_to": parent,
            },
        )
        turn = res.raise_for_status().json()
        assert turn["state"] == "completed", turn.get("error")
        assert turn["answer"] == answer
        parent = turn["id"]
        client.post(f"{base}/turns/{parent}/receipt").raise_for_status()
        snapshot = client.get(base).raise_for_status().json()
        for public in (turn, snapshot):
            assert '"issued_question"' not in json.dumps(public)
        if turn["next_action"] != "complete_goal":
            assert not turn["support"] and all(not t["support"] for t in snapshot["turns"])
            assert TURNING not in json.dumps(snapshot, ensure_ascii=False)
        return turn

    partial = submit("partial", TRANSFER, [readings])
    assert (partial["status"], partial["next_action"]) == ("unconfirmed", "ask_for_explanation")
    assert [phase for phase, _ in provider.requests] == ["material_coverage", "teaching_suggestion"]
    assert provider.requests[-1][1]["material_coverage"]["status"] == "partial"

    issued = submit("issued", INITIAL, materials)
    assert issued["next_action"] == "verify_in_new_situation"
    seen = provider.requests[-1][1]["passages"]
    assert any(READINGS in p["text"] for p in seen) and any(TURNING in p["text"] for p in seen)

    if withdraw:
        old_answer = "旧题私有标记：这次我只记下了表针的读数。"
        recovery = submit("selection-changed", old_answer, [readings])
        assert recovery["status"] == "unconfirmed" and recovery["next_action"] != "complete_goal"
        assert not provider.requests
        assert (
            recovery["transfer_prompt"] and recovery["transfer_prompt"] != issued["transfer_prompt"]
        )

        retry = submit("new-selection", TRANSFER, [readings])
        assert retry["status"] == "unconfirmed" and retry["next_action"] == "ask_for_explanation"
        assert provider.requests[-1][1]["material_coverage"]["status"] == "partial"
        assert old_answer not in json.dumps(provider.requests, ensure_ascii=False)

        return

    valid = submit("reordered", TRANSFER, [readings, velocity])
    assert (valid["status"], valid["next_action"]) == ("independent", "complete_goal")
    assert valid["prompt"] == issued["transfer_prompt"]
    compared = provider.requests[-1][1]
    assert compared["question"] == issued["transfer_prompt"]
    assert all(p["name"] == "速度与方向.pdf" for p in compared["passages"])
    assert all(TURNING in p["text"] for p in compared["passages"])
    assert (
        valid["support"][0]["material_id"] == velocity and valid["support"][0]["quote"] == TURNING
    )
    assert client.get(base).raise_for_status().json()["turns"][-1]["support"] == valid["support"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path)
    package = parser.parse_args().package.resolve()
    assert Path(sys.executable).samefile(package / "runtime" / "python.exe"), (
        "请使用此发行包的内嵌 Python"
    )
    assert Path(app.__file__).resolve().is_relative_to(package / "app"), (
        "需加载本次发行包内的 StudyRoute"
    )
    with tempfile.TemporaryDirectory() as temp:
        provider = OfflineProvider()
        with serve(Path(temp), provider) as client:
            for withdraw in (True, False):
                run(client, package / "samples", provider, withdraw=withdraw)
    print("便携包真实 HTTP 已通过目标创建、部分覆盖、出题依据隐私、切换与重排材料、引用完成检查。")


if __name__ == "__main__":
    main()
