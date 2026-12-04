"""WF-04: the public run API keeps accepted steps and exposes an unresolved condition."""

from test_activity_runs import observed, submit
from test_app import api
from test_quiz_workflow import setup_quiz
from test_solve_research import Writer


class Solver(Writer):
    def __init__(self, *, exhaust=False, offer=True):
        self.calls = []
        self.exhaust = exhaust
        self.offer = offer

    def compose(self, **kw):
        if kw["name"] == "solve_plan":
            return {"steps": ["核对原题", "使用旧条件", "输出旧结论"]}
        current = kw["context"]["current"]
        self.calls.append(current)
        if current == "使用旧条件" or (self.exhaust and current.startswith("替代")):
            return {
                "text": "这不是已完成的答案",
                "sources": [],
                "remaining": [f"替代条件 {len(self.calls)}"] if self.offer else [],
                "blocked": "题设中的条件互相矛盾",
            }
        return {"text": "已完成 " + current, "sources": [], "remaining": []}


def run_solve(client):
    url, _ = setup_quiz(client)
    card = client.get(url).json()["question"]
    spec = {
        "request_id": "wf04-solve",
        "activity": "solve",
        "prompt": card["prompt"],
        "objective_id": card["objective_id"],
        "question_id": card["question_id"],
    }
    return url, spec, submit(client, url, spec)


def test_replanning_does_not_commit_the_blocked_step_or_repeat_the_first(tmp_path):
    model = Solver()
    with api(tmp_path, model) as client:
        url, spec, endpoint = run_solve(client)
        done = observed(client, endpoint, "completed")
        assert submit(client, url, spec) == endpoint
        details = client.get(endpoint.replace("/runs/activity/", "/activities/")).json()
        assert model.calls == ["核对原题", "使用旧条件", "替代条件 2"]
        output = details["output"]
        assert output["plan"] == ["核对原题", "替代条件 2"]
        assert [s["title"] for s in output["steps"]] == output["plan"]
        assert "unresolved" not in output
        assert client.get(endpoint + "?after=" + str(done["last_seq"])).json()["events"] == []
        assert client.get(url).json()["turns"] == []


def test_replanning_budget_returns_partial_checkpoint_and_blocks_retry(tmp_path):
    model = Solver(exhaust=True)
    with api(tmp_path, model) as client:
        url, _, endpoint = run_solve(client)
        page = observed(client, endpoint, "partial")
        assert page["reason"] == "budget_exhausted"
        assert page["events"][-1]["state"] == "partial"
        assert page["has_checkpoint"]
        details = client.get(endpoint.replace("/runs/activity/", "/activities/")).json()
        output = details["output"]
        assert model.calls == ["核对原题", "使用旧条件", "替代条件 2", "替代条件 3"]
        assert [s["title"] for s in output["steps"]] == ["核对原题"]
        assert output["unresolved"] == "题设中的条件互相矛盾"
        assert client.post(endpoint + "/retry?after=" + str(page["last_seq"])).status_code == 409
        assert client.get(url).json()["turns"] == []


def test_no_alternative_is_reported_without_repeating_a_known_conflict(tmp_path):
    model = Solver(offer=False)
    with api(tmp_path, model) as client:
        _, _, endpoint = run_solve(client)
        page = observed(client, endpoint, "partial")
        assert page["reason"] == "conditions_unresolved"
        assert model.calls == ["核对原题", "使用旧条件"]
        assert client.post(endpoint + "/retry?after=" + str(page["last_seq"])).status_code == 409
