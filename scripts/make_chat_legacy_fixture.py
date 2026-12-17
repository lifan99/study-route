"""Generate the pre-tool-planning chat fixture with the original V1/V2 chat producers.

Run from the repository root with the project interpreter. The script writes only into
a fresh temporary workspace and the requested fixture directory. It never reads an
operator model route, provider credential or user database.
"""

import argparse
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

import httpx
from fastapi.testclient import TestClient

from scripts.verify_chat_turn import fixed_body, fixed_response
from study_route.activities.chat_turn import ChatGateway
from study_route.agent.chat_model import ChatModelGateway
from study_route.agent.runtime import OpenAICompatibleModel
from study_route.app import create_app
from study_route.db import DATABASE
from study_route.runtime import gateway

NOTE = "月标规程规定，积水时不得启动纸轮。"
PROMPT = "请说明指定规程里纸轮的启动条件。"
WEB_PROMPT = "请帮我查：SQLite 最新稳定版。"
WEB_QUERY = "SQLite 最新稳定版"
QUOTE = "SQLite 9 is the latest stable release."
HIT = {
    "title": "SQLite releases",
    "url": "https://sqlite.org/wiki.php?id=releases#stable",
    "text": QUOTE,
}
OFFLINE = "http://127.0.0.1/v1"


class FlakyGateway(ChatGateway):
    fail_search = False

    def search(self, db, pid, editions, prompt):
        if type(self).fail_search:
            raise gateway.Failure("execution_failed")
        return super().search(db, pid, editions, prompt)


def project(client):
    return (
        client.post("/api/projects", json={"title": "旧格式合成夹具", "goal": "离线升级复核"})
        .raise_for_status()
        .json()["id"]
    )


def upload(client, pid, text):
    return (
        client.post(
            f"/api/projects/{pid}/materials",
            files={"file": ("月标.txt", text.encode(), "text/plain")},
        )
        .raise_for_status()
        .json()
    )


def observed(client, url, phase, timeout=20):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        view = client.get(url).raise_for_status().json()
        if view["phase"] == phase:
            return view
        sleep(0.02)
    raise AssertionError(f"missing phase {phase}: {view}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "legacy.db").unlink(missing_ok=True)
    (args.output / "legacy.json").unlink(missing_ok=True)
    current = {"scenario": "local"}
    web_calls = []

    def respond(request):
        packet = json.loads(json.loads(request.content)["messages"][-1]["content"])
        scenario = current["scenario"]
        if packet["stage"] == "plan":
            if scenario == "wait":
                if not packet["searches"]:
                    return fixed_response(fixed_body(packet, "search:月标"))
                return fixed_response(
                    {
                        "action": "clarify",
                        "source_required": True,
                        "question": "请指明要核对哪一版合成规程？",
                    }
                )
            if scenario in {"local", "retry"}:
                return fixed_response(fixed_body(packet, "search:月标"))
            if scenario in {"web_ok", "web_unknown"}:
                return fixed_response(
                    {
                        "action": "search_web",
                        "source_required": False,
                        "query": WEB_QUERY,
                    }
                )
        if packet["stage"] == "answer" and scenario in {"web_ok", "web_unknown"}:
            return fixed_response(
                {
                    "text": QUOTE,
                    "citations": [{"web_id": packet["web_evidence"][0]["id"], "quote": QUOTE}],
                }
            )
        return fixed_response(fixed_body(packet, "answer"))

    def lookup(query):
        web_calls.append(query)
        if current["scenario"] == "web_unknown":
            raise httpx.ReadTimeout(
                "synthetic search timeout",
                request=httpx.Request("POST", "https://search.invalid/"),
            )
        return [HIT]

    with TemporaryDirectory(prefix="study-route-legacy-fixture-") as folder:
        root = Path(folder)
        with TestClient(
            create_app(root, OpenAICompatibleModel(base_url="", model=""), research_sources={}),
            base_url="http://127.0.0.1:8787",
        ) as setup:
            pid = project(setup)
            doc = upload(setup, pid, NOTE)
        model = ChatModelGateway(
            enabled=True,
            base_url=OFFLINE,
            model="legacy-fixture",
            transport=httpx.MockTransport(respond),
        )
        gate = FlakyGateway(
            model=model,
            allowed_projects=frozenset({pid}),
            model_materials={pid: frozenset({doc["id"]})},
        )
        app = create_app(
            root,
            OpenAICompatibleModel(base_url="", model=""),
            runtime_v2=True,
            chat_gateway=gate,
            enabled_activities={"chat"},
            research_sources={"web": lookup},
        )
        manifest = {
            "source_commit": "d0a90e9bcd1544b41484dbef11a91cfc82dd7388",
            "generated_by": "scripts/make_chat_legacy_fixture.py",
            "note": "Produced by the original chat gateway with the tool-planning candidate off.",
            "project_id": pid,
            "material": doc,
            "web": {"prompt": WEB_PROMPT, "query": WEB_QUERY, "hit": HIT},
            "turns": {},
        }
        with TestClient(app, base_url="http://127.0.0.1:8787") as client:
            settings = client.get("/api/chat-settings").raise_for_status().json()
            client.put(
                "/api/chat-settings",
                json={"web_search_enabled": True, "revision": settings["revision"]},
            ).raise_for_status()

            def submit(key, prompt, *, tools, materials, scenario, phase, direct=False):
                current["scenario"] = scenario
                FlakyGateway.fail_search = scenario == "retry"
                if direct:
                    body = {
                        "capability": "chat",
                        "submission_id": key,
                        "prompt": prompt,
                        "session_id": key,
                    }
                    path = f"/api/v2/projects/{pid}/turns"
                    entry = "POST " + path
                    response = client.post(path, json=body)
                else:
                    body = {
                        "activity": "chat",
                        "request_id": key,
                        "prompt": prompt,
                        "session_id": key,
                        "tools": tools,
                        "material_ids": [doc["id"]] if materials else [],
                    }
                    if materials:
                        body["editions"] = {doc["id"]: doc["version"]}
                    path = f"/api/projects/{pid}/runs/activity"
                    entry = "POST " + path
                    response = client.post(path, json=body)
                response.raise_for_status()
                tid = response.json().get("turn_id") or response.json()["run_id"]
                v2 = f"/api/v2/projects/{pid}/turns/{tid}"
                view = observed(client, v2, phase)
                calls = client.get(v2 + "/calls").raise_for_status().json()
                old = client.get(f"/api/projects/{pid}/activities/{tid}").json()["output"]
                manifest["turns"][key] = {
                    "turn_id": tid,
                    "entry": entry,
                    "request": body,
                    "phase": view["phase"],
                    "reason": view["reason"],
                    "allowed_actions": view["allowed_actions"],
                    "calls": calls["calls"],
                    "sources": view["sources"],
                    "external_sources": view["external_sources"],
                    "old_output": old,
                }
                FlakyGateway.fail_search = False
                return view

            submit(
                "local-completed",
                PROMPT,
                tools=["materials"],
                materials=True,
                scenario="local",
                phase="completed",
            )
            submit(
                "local-waiting",
                PROMPT,
                tools=["materials"],
                materials=True,
                scenario="wait",
                phase="waiting_input",
            )
            submit(
                "local-retryable",
                PROMPT,
                tools=["materials"],
                materials=True,
                scenario="retry",
                phase="failed",
            )
            submit(
                "web-completed",
                WEB_PROMPT,
                tools=["materials", "web"],
                materials=False,
                scenario="web_ok",
                phase="completed",
                direct=True,
            )
            submit(
                "web-unknown",
                WEB_PROMPT,
                tools=["materials", "web"],
                materials=False,
                scenario="web_unknown",
                phase="reconciliation_required",
                direct=True,
            )
            manifest["web_calls"] = web_calls
        # Admit one old-route turn without entering the lifespan, so no worker claims it.
        # This is the exact queued fixture a new-route worker must leave alone.
        current["scenario"] = "local"
        queued_app = create_app(
            root,
            OpenAICompatibleModel(base_url="", model=""),
            runtime_v2=True,
            chat_gateway=gate,
            enabled_activities={"chat"},
            research_sources={"web": lookup},
        )
        queued_body = {
            "activity": "chat",
            "request_id": "local-queued",
            "prompt": PROMPT,
            "session_id": "local-queued",
            "tools": ["materials"],
            "material_ids": [doc["id"]],
            "editions": {doc["id"]: doc["version"]},
        }
        queued_client = TestClient(queued_app, base_url="http://127.0.0.1:8787")
        queued_path = f"/api/projects/{pid}/runs/activity"
        admitted = queued_client.post(queued_path, json=queued_body)
        admitted.raise_for_status()
        queued_tid = admitted.json()["run_id"]
        queued = queued_client.get(f"/api/v2/projects/{pid}/turns/{queued_tid}").json()
        queued_calls = queued_client.get(f"/api/v2/projects/{pid}/turns/{queued_tid}/calls").json()[
            "calls"
        ]
        queued_client.close()
        if queued["phase"] != "queued":
            raise AssertionError("queued fixture advanced without a worker")
        manifest["turns"]["local-queued"] = {
            "turn_id": queued_tid,
            "entry": "POST " + queued_path,
            "request": queued_body,
            "phase": queued["phase"],
            "reason": queued["reason"],
            "allowed_actions": queued["allowed_actions"],
            "calls": queued_calls,
            "sources": [],
            "external_sources": [],
            "old_output": {},
        }
        with closing(sqlite3.connect(root / DATABASE)) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        shutil.copy2(root / DATABASE, args.output / "legacy.db")
        (args.output / "legacy.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print(
        json.dumps({"turns": list(manifest["turns"]), "web_calls": web_calls}, ensure_ascii=False)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
