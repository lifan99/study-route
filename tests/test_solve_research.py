from fastapi.testclient import TestClient
from test_app import api
from test_quiz_workflow import TEXT, setup_quiz

from study_route.app import create_app


class Writer:
    def compose(self, *, name, instructions, context, schema):
        ref = (
            {"passage_id": context["passages"][0]["id"], "quote": TEXT}
            if context["passages"]
            else {}
        )
        if name == "solve_plan":
            return {"steps": ["Find label", "Read address"]}
        if name == "solve_step":
            return {"text": "Find the index under the label.", "sources": [ref], "remaining": []}
        if name == "research_plan":
            return {"task": "Compare the claims", "topics": ["Lookup", "Uncovered topic"]}
        if name == "research_section":
            if context["topic"] == "Uncovered topic":
                return {"text": "", "sources": [], "gap": "没有数据"}
            return {
                "text": "The sources differ.",
                "gap": "",
                "sources": [
                    ref,
                    {"passage_id": context["external"][0]["id"], "quote": "Different claim"},
                ],
            }
        raise AssertionError(name)


def test_solve_resumes_original_step_and_only_disclosed_steps_count_as_help(tmp_path):
    with api(tmp_path, Writer()) as client:
        url, req = setup_quiz(client)
        card = client.get(url).json()["question"]
        body = {
            "activity": "solve",
            "request_id": "s",
            "prompt": card["prompt"],
            "question_id": card["question_id"],
            "objective_id": card["objective_id"],
            "material_ids": req["material_ids"],
        }
        job = client.post(url + "/activities", json=body)
        assert job.status_code == 201, job.text
        endpoint = url + "/activities/" + job.json()["id"]
        assert client.post(endpoint + "/advance").json()["output"]["plan"] == [
            "Find label",
            "Read address",
        ]
        assert len(client.post(endpoint + "/advance").json()["output"]["steps"]) == 1
    with api(tmp_path, Writer()) as client:
        assert len(client.get(endpoint).json()["output"]["steps"]) == 1
        assert client.post(endpoint + "/advance").json()["state"] == "completed"
        assert client.get(url).json()["turns"] == []
        exposed = (
            client.post(endpoint + "/display", json={"index": 0, "delivery": "uncertain"})
            .raise_for_status()
            .json()
        )
        assert exposed["id"]
        assert (
            client.post(endpoint + "/display", json={"index": 0, "delivery": "delivered"}).json()[
                "id"
            ]
            == exposed["id"]
        )


def test_replanned_remaining_steps_survive_restart(tmp_path):
    class Replanner(Writer):
        def compose(self, **kw):
            result = super().compose(**kw)
            if kw["name"] == "solve_step" and not kw["context"]["steps"]:
                result["remaining"] = ["Check the new address"]
            return result

    with api(tmp_path, Replanner()) as c:
        url, q = setup_quiz(c)
        job = (
            c.post(
                url + "/activities",
                json={
                    "activity": "solve",
                    "request_id": "replan",
                    "prompt": "index",
                    "material_ids": q["material_ids"],
                },
            )
            .raise_for_status()
            .json()
        )
        base = url + "/activities/" + job["id"]
        c.post(base + "/advance").raise_for_status()
        before = c.post(base + "/advance").raise_for_status().json()["output"]
        assert before["replans_left"] == 1 and before["plan"][-1] == "Check the new address"
    with api(tmp_path, Replanner()) as c:
        assert c.get(base).json()["output"] == before
        result = c.post(base + "/advance").raise_for_status().json()
        assert result["state"] == "completed" and result["output"]["steps"][0] == before["steps"][0]
        assert result["output"]["steps"][1]["title"] == "Check the new address"


def test_research_keeps_conflicts_gaps_and_external_shutdown_separate(tmp_path):
    queries = []

    def search(topic):
        queries.append(topic)
        return [{"title": "Paper", "url": "https://example.org/paper", "text": "Different claim"}]

    app = create_app(tmp_path, Writer(), research_sources={"papers": search})
    with TestClient(app, base_url="http://localhost") as client:
        url, req = setup_quiz(client)
        body = {
            "activity": "research",
            "request_id": "r",
            "prompt": "index",
            "material_ids": req["material_ids"],
            "tools": ["materials", "papers"],
        }
        job = client.post(url + "/activities", json=body).raise_for_status().json()
        endpoint = url + "/activities/" + job["id"]
        for _ in range(3):
            run = client.post(endpoint + "/advance").raise_for_status().json()
        assert run["state"] == "completed", run
        assert queries == ["Lookup", "Uncovered topic"]
        a, b = run["output"]["sections"]
        assert (
            a["sources"][0]["quote"] == TEXT
            and a["external_sources"][0]["url"] == "https://example.org/paper"
        )
        assert b["gap"] == "没有数据" and client.get(url).json()["turns"] == []
        assert (
            client.post(
                url + "/activities", json=body | {"tools": ["web"], "request_id": "off"}
            ).status_code
            == 403
        )


def test_configured_search_adapters_use_only_controlled_responses(monkeypatch):
    import httpx

    from study_route.activities import research

    client = httpx.Client
    seen = []

    def reply(request):
        seen.append((request.url.host, request.url.path))
        if request.url.host == "papers.example":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "Synthetic web",
                            "url": "https://example.org",
                            "content": "source excerpt",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            text='<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Synthetic paper</title><id>http://arxiv.org/abs/test</id><summary>paper excerpt</summary></entry></feed>',
        )

    monkeypatch.setattr(
        research.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(reply), **kw)
    )
    monkeypatch.delenv("STUDYROUTE_SEARXNG_URL", raising=False)
    monkeypatch.delenv("STUDYROUTE_ARXIV_ENABLED", raising=False)
    assert research.configured_sources() == {}
    monkeypatch.setenv("STUDYROUTE_SEARXNG_URL", "https://papers.example")
    monkeypatch.setenv("STUDYROUTE_ARXIV_ENABLED", "1")
    providers = research.configured_sources()
    assert providers["web"]("test")[0]["text"] == "source excerpt"
    assert providers["papers"]("test")[0]["url"] == "https://arxiv.org/abs/test"
    assert seen == [("papers.example", "/search"), ("export.arxiv.org", "/api/query")]
