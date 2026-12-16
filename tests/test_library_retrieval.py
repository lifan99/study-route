from contextlib import closing

import pytest
from test_materials import pdf_bytes

from study_route.app import create_app
from study_route.db import connect
from study_route.materials import editions, library, turn_evidence
from study_route.source_library import catalog, scope, selection
from study_route.turns.store import create_project


def test_filter_before_rank_and_count(tmp_path):
    create_app(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        a = create_project(db, "a", "study")["id"]
        x, y = catalog.create(db, "public"), catalog.create(db, "secret")
        catalog.assign(db, a, [x])
        selection.set_defaults(db, a, [x, x])
        for i in range(32):
            editions.put(db, tmp_path, x, f"{i:02}.txt", b"Hello")
        raw = pdf_bytes("First page", "quartzsignal")
        d = editions.put(db, tmp_path, x, "folder/33.pdf", raw)
        secret = editions.put(db, tmp_path, y, "33.pdf", pdf_bytes("quartzsignal " * 5))
        policy = scope.Policy(True, "local-test")
        frozen = scope.pin(db, a, "s", policy)
        selected = scope.check(db, frozen, policy, "read")
        page1 = library.file_page(db, selected, "", 0)
        page3 = library.file_page(db, selected, "", 24)
        assert (len(page1["files"]), page1["total"], page1["next_offset"]) == (12, 33, 12)
        assert (len(page3["files"]), page3["next_offset"]) == (9, None)
        assert library.file_page(db, selected, "33", 0)["total"] == 1
        hits = turn_evidence.search(db, a, selected, "quartzsignal")
        assert [(h["material_id"], h["page"]) for h in hits] == [(d.material_id, 2)]
        assert secret.material_id not in str([hits, page3])
        assert not turn_evidence.search(db, a, selected, "nomatchingtoken")
        editions.put(db, tmp_path, x, "folder/33.pdf", pdf_bytes("updated"))
        assert turn_evidence.search(db, a, selected, "quartzsignal") == hits
        assert turn_evidence.read_evidence(db, a, selected, hits)[0]["text"] == "quartzsignal"
        with pytest.raises(scope.ScopeChanged):
            turn_evidence.search(db, a, dict(selected), "quartzsignal")
        catalog.assign(db, a, [x, y])
        selection.set_defaults(db, a, [x, y])
        assert len(scope.pin(db, a, "s", policy).editions) == 34
