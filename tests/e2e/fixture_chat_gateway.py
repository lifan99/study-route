"""Loopback-only fixed model with seeded, explicitly granted synthetic workspaces."""

from pathlib import Path

from chat_activity_client import clarification
from test_chat_tool_planning import ModelScript

FIXTURE_PROJECTS = {
    "organizer": [
        {"title": "合成地质观察", "goal": "解释地层记录", "files": []},
    ],
    "migration": [
        {
            "title": "植物观察",
            "goal": "观测叶片",
            "files": [
                ("观测.txt", "观测叶片：晨间记录叶片，午后再次比较。"),
                ("复测.txt", "观测叶片：复测记录与首份记录不同。"),
            ],
        },
        {
            "title": "地层观察",
            "goal": "观测地层",
            "files": [("观测.txt", "观测地层：上层为砂岩，下层为泥岩。")],
        },
    ],
    "workflow": [
        {
            "title": "植物观察",
            "goal": "比较叶片观测",
            "files": [("植物观察.txt", "同一株植物的两次叶片观测需要记录光照条件。")],
        },
        {
            "title": "地层观察",
            "goal": "比较地层观测",
            "files": [("地层观察.txt", "比较两次地层观测需要记录岩层顺序。")],
        },
    ],
}


def seed_chat_fixture(root: Path, mode: str) -> dict:
    """Create synthetic projects before the app is built so grants are explicit.

    Only the fixed model response is scripted. Projects, materials, imports,
    retrieval and every HTTP/UI write use the ordinary product code.
    """
    from fastapi.testclient import TestClient
    from migration_fixture import MigrationTutor
    from test_runtime_kernel import BASE

    from study_route.app import create_app

    if mode not in FIXTURE_PROJECTS:
        raise ValueError("unknown chat fixture mode: " + mode)
    root = Path(root)
    projects = []
    with TestClient(
        create_app(root, MigrationTutor(), research_sources={}), base_url=BASE
    ) as client:
        for spec in FIXTURE_PROJECTS[mode]:
            created = client.post(
                "/api/projects", json={"title": spec["title"], "goal": spec["goal"]}
            )
            created.raise_for_status()
            project_id = created.json()["id"]
            base = "/api/projects/" + project_id
            materials = []
            for name, text in spec["files"]:
                uploaded = client.post(base + "/materials", files={"file": (name, text.encode())})
                uploaded.raise_for_status()
                material = uploaded.json()
                materials.append(
                    {"id": material["id"], "name": name, "version": material["version"]}
                )
            projects.append(
                {
                    "id": project_id,
                    "title": spec["title"],
                    "goal": spec["goal"],
                    "materials": materials,
                }
            )
    return {
        "mode": mode,
        "projects": projects,
        # Imports are private input. Only the organizer fixture authorizes that queue;
        # migration/workflow fixtures authorize their material ids but no private input.
        "private_input_projects": [item["id"] for item in projects] if mode == "organizer" else [],
    }


def strict_chat_gateway(grant: dict):
    """Build the real ChatGateway; scripted_model only stands in for model responses."""
    from test_chat_tool_planning import scripted_model

    from study_route.activities.chat_turn import ChatGateway

    materials = {
        item["id"]: frozenset(material["id"] for material in item["materials"])
        for item in grant["projects"]
    }
    return ChatGateway(
        model=scripted_model(fixture_chat_script()),
        allowed_projects=frozenset(materials),
        model_materials=materials,
        private_input_projects=frozenset(grant["private_input_projects"]),
    )


def fixture_chat_script():
    """Script only the structured chat turns used by the fixed-model browser flows."""

    def plan(packet, _script):
        prompt = packet["prompt"]
        if prompt == "这指的是哪一处？" and not clarification(packet):
            return {
                "tool": "ask_user",
                "arguments": {
                    "questions": [
                        {
                            "question_id": "detail",
                            "text": "请指明要核对的条件。",
                            "allow_text": True,
                        }
                    ]
                },
            }
        if prompt in ("咋琢磨呀", "虚构恒星物种", "叶片观测记录什么？") and not packet.get(
            "tool_results"
        ):
            return {
                "tool": "search_materials",
                "arguments": {"query": "恒星物种" if prompt == "虚构恒星物种" else "观测"},
            }
        return None

    def answer(packet):
        if packet["prompt"] == "虚构恒星物种":
            return {"kind": "insufficient"}
        passages = packet.get("passages", [])
        if passages:
            source = passages[0]
            return {
                "text": "先读原始记录，再比较观测条件。",
                "citations": [{"passage_id": source["id"], "quote": source["text"]}],
            }
        hits = [
            hit
            for result in packet.get("tool_results", [])
            for hit in result.get("data", {}).get("hits", [])
        ]
        if hits:
            hit = hits[0]
            return {
                "text": "先读原始记录，再比较观测条件。",
                "citations": [
                    {"passage_id": hit.get("passage_id") or hit.get("id"), "quote": hit["text"]}
                ],
            }
        return {"text": "离线固定回答。", "citations": []}

    return ModelScript(plan, answer=answer)
