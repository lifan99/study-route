import json

from test_app import api, project


def test_csl_import_is_atomic_idempotent_and_source_scoped(tmp_path):
    sample = {
        "id": "7",
        "type": "article-journal",
        "title": "合成地层观测",
        "author": [{"family": "石", "given": "示例"}],
        "DOI": "10.0000/fixture",
    }
    with api(tmp_path) as c:
        a = "/api/projects/" + project(c) + "/organizer"
        b = "/api/projects/" + project(c) + "/organizer"

        def add(source, items):
            return c.post(
                a + "/references",
                params={"source": source},
                files={"file": ("fixture.json", json.dumps(items), "application/json")},
            )

        assert add("fixture-a", [sample]).status_code == 201
        first = c.get(a).json()["references"]
        assert len(first) == 1 and first[0]["item"] == sample
        assert add("fixture-a", [sample]).status_code == 201
        assert (
            add("fixture-a", [sample | {"id": "8"}, sample | {"title": "changed"}]).status_code
            == 409
        )
        assert add("fixture-a", [sample | {"id": "8"}, {"id": "9"}]).status_code == 422
        assert c.get(a).json()["references"] == first
        assert add("fixture-b", [sample | {"title": "alternate"}]).status_code == 201
        assert c.get(b).json()["references"] == []
    with api(tmp_path) as c:
        assert {r["source"] for r in c.get(a).json()["references"]} == {"fixture-a", "fixture-b"}


def test_raw_csl_keeps_integer_precision_and_rejects_duplicate_keys(tmp_path):
    with api(tmp_path) as c:
        u = "/api/projects/" + project(c) + "/organizer"

        def send(raw):
            return c.post(
                u + "/references",
                params={"source": "fixture"},
                files={"file": ("fixture.json", raw, "application/json")},
            )

        a = b'{"id":9007199254740992,"title":"A","type":"book"}'
        b = b'{"id":9007199254740993,"title":"A","type":"book"}'
        assert send(b"[" + a + b"," + b + b"]").status_code == 201
        rows = c.get(u).json()["references"]
        assert {json.loads(r["original_json"])["id"] for r in rows} == {
            9007199254740992,
            9007199254740993,
        }
        assert send(b'[{"id":"x","id":"y","title":"A","type":"book"}]').status_code == 422
        assert c.get(u).json()["references"] == rows
