"""End-to-end regressions from the source-library V3 review."""

from contextlib import closing

import pytest
from library_fixture import put_selection
from test_chat_tool_planning import ModelScript, counting_gateway, loopback
from test_library_revocation import search, setup_library
from test_materials import pdf_bytes
from test_source_library_workflow import finish, submit

from study_route.db import connect
from study_route.materials import editions, sync, turn_evidence
from study_route.source_library import catalog, folders, scope, selection


def test_switch_to_inherit_revokes_former_explicit_grant(tmp_path):
    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        selection.set_defaults(db, pid, [])
        selection.set_selection(db, pid, "s", "selected", [lid])
        policy = scope.Policy(True, "fixed")
        old = scope.pin(db, pid, "s", policy)
        selection.set_selection(db, pid, "s", "inherit", [])
        selection.set_selection(db, pid, "s", "selected", [lid])
        with pytest.raises(scope.ScopeChanged):
            scope.check(db, old, policy, "send")


def test_unselected_books_cannot_change_order_of_visible_hits(tmp_path):
    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        for i in range(32):
            editions.put(db, tmp_path, lid, f"file-{i}.txt", b"alpha")
        rare = editions.put(db, tmp_path, lid, "file-33.txt", b"bravo")
        policy = scope.Policy(True, "fixed")
        visible = scope.check(db, scope.pin(db, pid, "s", policy), policy, "read")

        def hits():
            return [r["material_id"] for r in turn_evidence.search(db, pid, visible, "alpha bravo")]

        original = hits()
        assert original[0] == rare.material_id
        other = catalog.create(db, "hidden")
        for i in range(100):
            editions.put(db, tmp_path, other, f"hidden-{i}.txt", b"bravo")
        assert hits() == original


@pytest.mark.parametrize("page", [2, 99])
def test_page_read_binds_evidence_even_when_planner_does_not(tmp_path, page):
    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        doc = editions.put(
            db, tmp_path, lid, "two.pdf", pdf_bytes("Neighbor", "Exactly second page.")
        )

    def plan(packet, _):
        if not packet["tool_results"]:
            return {
                "tool": "read_material_page",
                "arguments": {"material_id": doc.material_id, "page": page},
            }
        return None

    script = ModelScript(plan)
    base = "/api/projects/" + pid
    with loopback(tmp_path, counting_gateway(pid, [], script, {"local": 0})) as c:
        tid = submit(c, base, "read-one")
        seen = finish(c, base, tid)
        if page == 2:
            assert seen["sources"] and seen["sources"][0]["page"] == 2 and "Exactly" in seen["text"]
        else:
            assert not seen["sources"] and "页" in seen["text"]
            assert "verify" not in script.stages


@pytest.mark.parametrize("case", ["other_book", "wrong_page", "journal", "search", "disabled"])
def test_open_and_observe_only_actual_evidence(tmp_path, case, monkeypatch):
    if case == "search":
        # Search must deliver usable locations even if the page reader isn't registered.
        from study_route.tools import library_tools

        definitions = library_tools.definitions
        monkeypatch.setattr(
            library_tools,
            "definitions",
            lambda gateway: tuple(
                d for d in definitions(gateway) if d.name != library_tools.PAGE_TOOL
            ),
        )
    pid, lid, hidden = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        doc = editions.put(
            db, tmp_path, lid, "real.pdf", pdf_bytes("Neighbor", "Only this page has zephyrproof.")
        )

    def plan(packet, script):
        result = search(packet, script)
        if result and "arguments" in result:
            result["arguments"]["query"] = "zephyrproof"
        return result

    script = ModelScript(plan)
    base = "/api/projects/" + pid
    with loopback(tmp_path, counting_gateway(pid, [], script, {"local": 0})) as c:
        tid = submit(c, base, "read-real", prompt="zephyrproof")
        view = finish(c, base, tid)
        ref = view["sources"][0]
        assert ref["material_id"] == doc.material_id

        def url(d, page=2):
            return base + f"/materials/{d.material_id}/versions/{d.version}/units/{page}/view"

        assert (
            c.get(url(doc), params={"turn_id": tid, "passage_id": ref["passage_id"]}).status_code
            == 200
        )
        if case == "other_book":
            assert c.get(url(hidden, 1), params={"turn_id": tid}).status_code == 404
        if case == "wrong_page":
            assert c.get(url(doc, 1), params={"turn_id": tid}).status_code == 404
        if case == "search":
            hit = next(p["passages"][0] for p in script.packets if p.get("passages"))
            (ref,) = view["sources"]
            assert hit["id"] == ref["passage_id"] and ref["quote"] in hit["text"]
            assert (ref["material_id"], ref["version"], ref["page"]) == (
                doc.material_id,
                doc.version,
                2,
            )
        if case == "journal":
            path = f"/api/v2/projects/{pid}/turns/{tid}/calls"
            assert c.get(path).json()["evidence"]
            put_selection(
                c,
                base + "/chat-library-selection/read-real",
                json={"mode": "none", "library_ids": []},
            ).raise_for_status()
            assert c.get(path).json()["evidence"] == []
    if case == "disabled":
        with loopback(tmp_path, counting_gateway("other", [], script, {"local": 0})) as c:
            assert c.get(url(doc)).status_code == 200
            assert c.get(url(doc), params={"turn_id": tid}).status_code == 404


@pytest.mark.parametrize("which", ["library", "legacy"])
def test_managed_folder_cannot_be_bound_as_source(tmp_path, monkeypatch, which):
    pid, lid, _ = setup_library(tmp_path)
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDERS", "1")
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDER_ROOTS", str(tmp_path))
    folder = tmp_path / "materials"
    with closing(connect(tmp_path)) as db, db, pytest.raises(PermissionError):
        if which == "library":
            folders.bind(db, lid, folder)
        else:
            sync.register(db, pid, "folder", str(folder), 60)


def test_policy_restart_does_not_revive_old_history(tmp_path):
    pid, lid, doc = setup_library(tmp_path)
    base = "/api/projects/" + pid
    script = ModelScript(search)
    granted = counting_gateway(pid, [], script, {"local": 0})
    with loopback(tmp_path, granted) as c:
        tid = submit(c, base, "before", session_id="s")
        finish(c, base, tid)
    with loopback(tmp_path, counting_gateway("other", [], script, {"local": 0})) as c:
        assert not c.get(base + "/chats/s").json()["messages"][0]["sources"]
    with loopback(tmp_path, granted) as c:
        assert not c.get(base + "/chats/s").json()["messages"][0]["sources"]
        assert (
            c.get(
                base + f"/materials/{doc.material_id}/versions/{doc.version}/units/1/view",
                params={"turn_id": tid},
            ).status_code
            == 404
        )


def test_catalog_identifies_same_path_in_separate_libraries(tmp_path):
    from study_route.materials import library

    pid, lid, doc = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        other = catalog.create(db, "other library")
        editions.put(db, tmp_path, other, "private33.txt", b"same name")
        selection.set_defaults(db, pid, [lid, other])
        policy = scope.Policy(True, "fixed")
        allowed = scope.check(db, scope.pin(db, pid, "s", policy), policy, "read")
        assert {f["library_name"] for f in library.file_page(db, allowed, "", 0)["files"]} == {
            "hidden-title",
            "other library",
        }


def test_orphan_recovery_does_not_remove_committed_editions(tmp_path):
    from study_route.app import create_app

    pid, lid, doc = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db:
        db.execute("BEGIN IMMEDIATE")
        editions.put(db, tmp_path, lid, "other.txt", b"rolled back")
        editions.put(db, tmp_path, lid, "private33.txt", b"never published")
        db.rollback()
    create_app(tmp_path)
    originals = list((tmp_path / "materials").rglob("original.txt"))
    assert len(originals) == 1 and originals[0].read_bytes() == b"quartzsignal REV-TEXT"


def test_owner_can_navigate_long_units_and_preview_scans(tmp_path):
    from fastapi.testclient import TestClient
    from test_library_vision import picture

    from study_route.app import create_app

    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        scan = editions.put(db, tmp_path, lid, "scan.pdf", picture())
        text = editions.put(
            db,
            tmp_path,
            lid,
            "long.csv",
            ("Item,Value\n" + "\n".join(f"entry-{i}-{'a' * 70},{i}" for i in range(60))).encode(),
        )
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:

        def page(doc):
            return f"/api/source-libraries/{lid}/files/{doc.material_id}/versions/{doc.version}/units/1/"

        preview = c.get(page(scan) + "view").raise_for_status()
        assert "<img " in preview.text
        assert c.get(page(scan) + "image").content.startswith(b"\x89PNG")
        initial = c.get(page(text) + "view").raise_for_status()
        assert "下一组片段" in initial.text and "entry-59" not in initial.text
        assert "entry-59" in c.get(page(text) + "view?part=2").raise_for_status().text
