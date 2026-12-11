import json
from contextlib import closing

import pytest
from pydantic import ValidationError
from test_chat_tool_planning import ModelScript, counting_gateway, loopback
from test_library_revocation import setup_library
from test_materials import pdf_bytes
from test_source_library_workflow import finish, submit

from study_route.db import connect
from study_route.materials import editions
from study_route.source_library import scope


def test_registered_reader_returns_exact_page_only(tmp_path):
    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        doc = editions.put(
            db, tmp_path, lid, "three.pdf", pdf_bytes("P1 Neighbor", "P2 Selected", "P3 Neighbor")
        )

    def plan(packet, script):
        if not packet["tool_results"]:
            assert [t["name"] for t in packet["tools"]].count("read_material_page") == 1
            return {
                "action": "use_tool",
                "tool": "read_material_page",
                "arguments": {"material_id": doc.material_id, "page": 2},
                "source_required": True,
            }
        return {"action": "answer", "source_required": True}

    script = ModelScript(plan)
    with loopback(tmp_path, counting_gateway(pid, [], script, {"local": 0})) as client:
        base = f"/api/projects/{pid}"
        view = finish(client, base, submit(client, base, "page", prompt="read"))
        ref = view["sources"][0]
        assert ref["page"] == 2 and "P2" in ref["quote"]
    info = script.packets[1]["tool_results"][0]["data"]
    assert info["page_ref"] == dict(
        material_id=doc.material_id, version=doc.version, page=2, view="text"
    )
    assert "Neighbor" not in json.dumps(script.packets)
    from study_route.materials import pages
    from study_route.tools.library_tools import Page

    for bad in [0, -1, True, 1.5]:
        with pytest.raises(ValidationError):
            Page(material_id=doc.material_id, page=bad)
    with closing(connect(tmp_path)) as db:
        policy = scope.Policy(True, "test")
        allowed = scope.check(db, scope.pin(db, pid, "s", policy), policy, "read")
        for mid, num in [(doc.material_id, 4), ("foreign", 1)]:
            result = pages.read_page(db, allowed, mid, num, "text")
            assert result["refs"] == [] and "page_ref" not in result["information"]
        result = pages.read_page(db, allowed, doc.material_id, 2, "image")
        assert not result["refs"] and result["information"]["page_ref"]["view"] == "image"
