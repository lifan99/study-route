from contextlib import closing

import pytest

from study_route.app import create_app
from study_route.db import connect
from study_route.materials import editions
from study_route.source_library import catalog as c
from study_route.source_library import management
from study_route.source_library import scope as g
from study_route.source_library import selection as s
from study_route.turns.store import create_project


def test_pin_does_not_expand_and_revocation_wins(tmp_path):
    create_app(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        a, b = [create_project(db, name, "study")["id"] for name in ("a", "b")]
        x, y = c.create(db, "x"), c.create(db, "y")
        dx, dy = [editions.put(db, tmp_path, lid, "note.txt", b"Hello") for lid in (x, y)]
        c.assign(db, a, [x, y])
        s.set_defaults(db, a, [x])
        policy = g.Policy(True, "fixed")
        old = g.pin(db, a, "s", policy)
        s.set_defaults(db, a, [y])
        assert g.check(db, old, policy, "send") == {dx.material_id: dx.version}
        assert g.pin(db, a, "s", policy).editions == {dy.material_id: dy.version}
        assert g.pin(db, b, "s", policy).editions == {}
        with pytest.raises(g.ScopeChanged):
            g.check(db, old, g.Policy(False, "fixed"), "send")
        with pytest.raises(g.ScopeChanged):
            g.check(db, old, g.Policy(True, "changed"), "send")
        with pytest.raises(KeyError):
            g.authorize_open(db, b, dx.material_id, dx.version, None)
        g.authorize_open(db, a, dx.material_id, dx.version, None)
        s.set_selection(db, a, "s", "none", [])
        s.set_selection(db, a, "s", "selected", [x])
        with pytest.raises(g.ScopeChanged):
            g.check(db, old, policy, "resume")
        saved = g.pin(db, a, "s", policy)
        c.assign(db, a, [])
        c.assign(db, a, [x])
        s.set_selection(db, a, "s", "selected", [x])
        with pytest.raises(g.ScopeChanged):
            g.check(db, saved, policy, "read")
        frozen = g.pin(db, a, "s", policy)
        management.delete(
            db, tmp_path, x, dx.material_id, management.impact(db, x, dx.material_id)["revision"]
        )
        with pytest.raises(g.ScopeChanged):
            g.check(db, frozen, policy, "publish")
