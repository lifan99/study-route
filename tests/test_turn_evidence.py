"""The retrieval checkpoint names exact, authorized passages in their saved order."""

import hashlib
import json
import socket
from contextlib import closing
from dataclasses import replace

import pytest

from study_route.db import connect
from study_route.materials import formats, library
from study_route.turns import store


@pytest.fixture
def db(tmp_path, monkeypatch):
    def offline(*args, **kwargs):
        pytest.fail("本地证据检索尝试联网")

    monkeypatch.setattr(socket, "getaddrinfo", offline)
    monkeypatch.setattr(socket.socket, "connect", offline)
    with closing(connect(tmp_path)) as conn, conn:
        store.init_db(conn)
        library.init_db(conn)
        conn.executemany(
            "INSERT INTO projects(id,title,goal) VALUES(?,'合成项目','合成目标')",
            [("p",), ("q",)],
        )
        yield conn


def test_scoped_lookup_and_ordered_checkpoint_read_after_index_disappears(db, tmp_path):
    from study_route.materials import turn_evidence

    first = "棱镜标记的位置在圆盘北侧。" + "每次读数需先等待指针停止摆动。" * 9
    second = "棱镜的备用基线固定在圆盘南侧。"
    note = library.ingest(db, tmp_path, "p", "合成观察.txt", (first + "\n\n" + second).encode())
    # Unselected hits outnumber the retrieval limit and match the query more strongly.
    distractors = "\n\n".join("棱镜棱镜棱镜。" + str(i) for i in range(9)).encode()
    other = library.ingest(db, tmp_path, "p", "未选.txt", distractors)
    foreign = library.ingest(db, tmp_path, "q", "另一个项目.txt", distractors)
    mids = [note["id"]]
    editions = turn_evidence.pin_scope(db, "p", mids, None)
    assert editions == {note["id"]: note["version"]}
    assert turn_evidence.pin_scope(db, "p", mids, editions) == editions
    for invalid_keys in ({}, editions | {other["id"]: other["version"]}):
        with pytest.raises(turn_evidence.ScopeChanged):
            turn_evidence.pin_scope(db, "p", mids, invalid_keys)
    with pytest.raises(turn_evidence.ScopeChanged):
        turn_evidence.pin_scope(db, "p", mids + [foreign["id"]], None)

    def read_authorized_only(raw: bytes) -> str:
        # SQLite calls this for every text value it hands to Python, before host-side filtering.
        value = raw.decode()
        assert value not in {other["id"], foreign["id"], other["name"], foreign["name"]}
        assert "棱镜棱镜棱镜。" not in value
        return value

    db.text_factory = read_authorized_only
    assert turn_evidence.search(db, "p", editions, "火山灰") == []
    assert turn_evidence.search(db, "p", {}, "棱镜") == []
    refs = turn_evidence.search(db, "p", editions, "棱镜")
    passages = {1: first, 2: second}
    assert sorted(ref["page"] for ref in refs) == [1, 2]
    for ref in refs:
        assert ref["material_id"] == note["id"] and ref["version"] == note["version"]
        assert ref["passage_id"] and ref["parser_version"] == formats.parser_version("txt")
        assert ref["locator"]["start_line"] == {1: 1, 2: 3}[ref["page"]]
        content = passages[ref["page"]]
        assert ref["text_sha256"] == hashlib.sha256(content.encode()).hexdigest()
        assert ref["summary"] and content.startswith(ref["summary"])
    assert first not in json.dumps(refs, ensure_ascii=False)

    # Persist the identity, reopen SQLite and read a deliberately different order.
    saved = json.loads(json.dumps(list(reversed(refs))))
    db.execute("DELETE FROM material_fts")
    db.commit()
    with closing(connect(tmp_path)) as reopened:
        assert turn_evidence.search(reopened, "p", editions, "棱镜") == []
        assert turn_evidence.read_evidence(reopened, "p", editions, saved) == [
            ref | {"text": passages[ref["page"]]} for ref in saved
        ]


@pytest.mark.parametrize("change", ["new_version", "retired_source", "different_project"])
def test_changed_selection_cannot_be_searched_or_reopened(db, tmp_path, change):
    from study_route.materials import turn_evidence

    note = library.ingest(db, tmp_path, "p", "台账.txt", "帆板的固定点在左舷。".encode())
    editions = turn_evidence.pin_scope(db, "p", [note["id"]], None)
    refs = turn_evidence.search(db, "p", editions, "帆板")
    assert len(refs) == 1
    if change == "new_version":
        library.ingest(db, tmp_path, "p", note["name"], "帆板的固定点在右舷。".encode())
    elif change == "retired_source":
        db.execute(
            """INSERT INTO material_sources(id,project_id,kind,location,period)
               VALUES('s','p','folder','synthetic',600)"""
        )
        db.execute("INSERT INTO source_members VALUES(?,'s','台账.txt',0)", (note["id"],))
    else:
        db.execute("UPDATE materials SET project_id='q' WHERE id=?", (note["id"],))

    with pytest.raises(turn_evidence.ScopeChanged):
        turn_evidence.check_scope(db, "p", editions)
    with pytest.raises(turn_evidence.ScopeChanged):
        turn_evidence.pin_scope(db, "p", [note["id"]], editions)
    with pytest.raises(turn_evidence.ScopeChanged):
        turn_evidence.search(db, "p", editions, "帆板")
    with pytest.raises(turn_evidence.ScopeChanged):
        turn_evidence.read_evidence(db, "p", editions, refs)


@pytest.mark.parametrize("change", ["parser", "source_text", "locator", "preview_only"])
def test_read_checks_every_saved_passage_against_its_current_source(
    db, tmp_path, monkeypatch, change
):
    from study_route.materials import turn_evidence

    content = "风帆试验用的合成段落，记录每天的风向。" * 9
    note = library.ingest(db, tmp_path, "p", "日志.txt", content.encode())
    editions = turn_evidence.pin_scope(db, "p", [note["id"]], None)
    refs = turn_evidence.search(db, "p", editions, "风帆")
    assert len(refs) == 1
    if change == "parser":
        monkeypatch.setitem(formats.FORMATS, "txt", replace(formats.FORMATS["txt"], version="new"))
        library.ingest(db, tmp_path, "p", note["name"], content.encode())
    elif change == "source_text":
        # The saved short excerpt still matches when the last character changes.
        db.execute("UPDATE material_passages SET text=?", (content[:-1] + "！",))
    elif change == "locator":
        db.execute(
            "UPDATE material_passage_locations SET locator=json_set(locator,'$.start_line',9)"
        )
    else:
        db.execute("UPDATE material_passages SET evidence_use='preview_only'")

    with pytest.raises(turn_evidence.ScopeChanged):
        turn_evidence.read_evidence(db, "p", editions, refs)
