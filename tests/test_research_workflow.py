"""WF-05 public research workflow with synthetic providers and temporary persistence."""

from fastapi.testclient import TestClient
from test_activity_runs import observed, submit

from study_route.app import create_app


class Analyst:
    def compose(self, *, name, instructions, context, schema):
        if name == "research_plan":
            return {"task": "Compare claims", "topics": ["Unavailable", "Compare"]}
        assert name == "research_section"
        topic = context["topic"]
        refs = [{"passage_id": p["id"], "quote": p["text"]} for p in context["external"]]
        return {
            "text": "Findings for " + topic if refs else "",
            "sources": refs,
            "gap": "" if refs else "No matching evidence",
            "conflict": "The two sources disagree" if topic == "Compare" and refs else "",
            "follow_up": "Scope",
        }


def test_report_survives_failed_subtopic_and_reopens_only_that_subtopic(tmp_path):
    calls = []
    fail = True

    def source(provider):
        def lookup(topic):
            calls.append((provider, topic))
            if topic == "Unavailable" and fail:
                raise OSError("offline")
            return [
                {
                    "url": f"https://example.org/{provider}",
                    "title": provider,
                    "text": "Supports claim" if provider == "papers" else "Rejects claim",
                }
            ]

        return lookup

    app = create_app(
        tmp_path, Analyst(), research_sources={name: source(name) for name in ("papers", "web")}
    )
    with TestClient(app, base_url="http://localhost") as client:
        project = client.post("/api/projects", json={"title": "T05", "goal": "Compare"}).json()
        url = "/api/projects/" + project["id"]
        spec = dict(
            request_id="retry",
            activity="research",
            prompt="Compare",
            tools=["papers", "web"],
        )
        run = submit(client, url, spec)
        detail = run.replace("/runs/activity/", "/activities/")
        partial = observed(client, run, "partial")
        assert partial["reason"] == "source_gap"
        report = client.get(detail).json()
        first, comparison, added = report["output"]["sections"]
        assert first["text"] == "" and first["unavailable"] == ["papers", "web"]
        assert comparison["conflict"] == "The two sources disagree"
        assert len(comparison["external_sources"]) == 2
        assert added["title"] == "Scope"
        assert client.get(detail + "/download").status_code == 200

        calls.clear()
        fail = False
        retry = run + "/retry?after=" + str(partial["last_seq"])
        assert client.post(retry).status_code == 200
        assert client.post(retry).status_code == 409
        observed(client, run, "completed")
        assert calls == [("papers", "Unavailable"), ("web", "Unavailable")]
        recovered = client.get(detail).json()["output"]["sections"]
        assert recovered[0]["text"] == "Findings for Unavailable"
        assert recovered[1:] == [comparison, added]


def test_local_only_research_never_calls_configured_external_sources(tmp_path):
    def unexpected(topic):
        raise AssertionError("External lookup was not authorized")

    app = create_app(tmp_path, Analyst(), research_sources={"web": unexpected})
    with TestClient(app, base_url="http://localhost") as client:
        project = client.post("/api/projects", json={"title": "T05", "goal": "Compare"}).json()
        url = "/api/projects/" + project["id"]
        run = submit(
            client,
            url,
            dict(request_id="local", activity="research", prompt="Compare", tools=["materials"]),
        )
        page = observed(client, run, "failed")
        assert page["reason"] == "missing_evidence"
        assert client.post(run + "/retry?after=" + str(page["last_seq"])).status_code == 409


def test_gap_can_trigger_one_supplementary_query_only(tmp_path):
    requests = []

    def source(query):
        requests.append(query)
        return (
            [{"url": "https://example.org/new", "title": "Evidence", "text": "New observation"}]
            if query == "narrow"
            else []
        )

    class Narrow(Analyst):
        def compose(self, *, name, instructions, context, schema):
            if name == "research_plan":
                return {"task": "Check", "topics": ["broad"]}
            if not context["external"]:
                return {"text": "", "sources": [], "gap": "Missing", "search_query": "narrow"}
            return {
                "text": "New observation, further evidence still needed",
                "sources": [
                    {"passage_id": context["external"][0]["id"], "quote": "New observation"}
                ],
                "gap": "Still incomplete",
                "search_query": "wider",
                "follow_up": "Cannot expand without enough evidence",
            }

    app = create_app(tmp_path, Narrow(), research_sources={"web": source})
    with TestClient(app, base_url="http://localhost") as client:
        project = client.post("/api/projects", json={"title": "T05", "goal": "Check"}).json()
        url = "/api/projects/" + project["id"]
        run = submit(
            client, url, dict(request_id="gap", activity="research", prompt="Check", tools=["web"])
        )
        page = observed(client, run, "partial")
        assert page["reason"] == "source_gap"
        assert requests == ["broad", "narrow"]
        detail = client.get(run.replace("/runs/activity/", "/activities/")).json()
        assert detail["output"]["topics"] == ["broad"]
        assert detail["output"]["sections"][0]["external_sources"][0]["quote"] == "New observation"
