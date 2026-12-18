"""Loopback-only fixed chat model and dynamic fixture authorization."""

from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from chat_activity_client import clarification
from study_route.activities.chat_turn import ChatGateway
from study_route.db import connect
from test_chat_tool_planning import ModelScript, scripted_model


class _DynamicMaterials(Mapping):
    """Current material ids are created after the fixture server starts."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def get(self, project_id: str, default=None):
        try:
            with closing(connect(self.root)) as db:
                rows = db.execute(
                    "SELECT id FROM current_materials WHERE project_id=?", (project_id,)
                ).fetchall()
            return frozenset(row[0] for row in rows)
        except Exception:
            return default if default is not None else frozenset()

    def __getitem__(self, project_id: str):
        return self.get(project_id)

    def __iter__(self):
        return iter(())

    def __len__(self):
        return 0


class _AnyProject:
    def __contains__(self, _item):
        return True


def dynamic_chat_gateway(root: Path, script, *, open_admission: bool = False):
    """Allow the temp server's own projects without hard-coding ids before UI creation."""
    root = Path(root)

    class FixtureGateway(ChatGateway):
        def __post_init__(self):
            super().__post_init__()
            object.__setattr__(self, "model_materials", _DynamicMaterials(root))
            object.__setattr__(self, "private_input_projects", _AnyProject())

        def dispatch_blocker(self, pid, editions):
            if self.model is None or not self.model.enabled:
                return "model_disabled"
            if not self.model_project(pid):
                return "egress_denied"
            return None

    return FixtureGateway(
        model=scripted_model(script),
        all_model_projects=True,
        open_admission=open_admission,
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
                        {"question_id": "detail", "text": "请指明要核对的条件。", "allow_text": True}
                    ]
                },
            }
        if prompt in ("咋琢磨呀", "虚构恒星物种", "叶片观测记录什么？") and not packet.get("tool_results"):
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
                "citations": [{"passage_id": hit.get("passage_id") or hit.get("id"), "quote": hit["text"]}],
            }
        return {"text": "离线固定回答。", "citations": []}

    return ModelScript(plan, answer=answer)
