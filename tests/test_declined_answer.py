"""A verified refusal settles one file proposal independently of a cited answer."""

import pytest
from chat_activity_client import chat_client
from native_chat import from_passage
from test_activity_runs import observed, submit
from test_agent_loop import answer, call, output
from test_chat_support import _capture_services, _take_over
from test_chat_tool_planning import setup
from test_chat_turn_policy import scripted, search
from test_group_execution import rows
from test_learning_files import FILE, OLD, request
from test_tool_effects import choice
from test_workspace_files import base, item, seed

LESSON = "只按讲义讲讲什么是沉积。"
NOTE = f"重点放进《{FILE}》里吧。"
FACT = "水流搬运的泥沙落下并堆积的过程叫沉积。"


def proposal(packet):
    return call(
        "note",
        "write_file",
        operation="append",
        path=FILE,
        content="\n" + FACT.rstrip("。") + "[1]。",
        citations=from_passage(packet)["citations"],
    )


def conversation(*, declared=False, status="missing", verdict="supported"):
    steps = []
    if declared:
        steps.append(
            call(
                "intent",
                "declare_goal",
                items=[
                    dict(quote=LESSON, kind="answer", check="解释概念"),
                    dict(quote=NOTE, kind="effect", check="append"),
                ],
            )
        )

    def reply(packet):
        review = dict(
            revision=packet["revision"],
            items=[dict(quote=LESSON, status="done"), dict(quote=NOTE, status=status)],
            missing=[NOTE],
        )
        return answer(from_passage(packet) | dict(text="文件已保存。" + FACT, review=review))

    def check(packet):
        if verdict == "incomplete":
            return dict(answers_question=True, checks=[])
        supported = verdict == "supported"
        return dict(
            answers_question=supported,
            checks=[dict(claim=0, verdict=verdict, sources=[0] if supported else [])],
        )

    return scripted(*steps, search("沉积"), proposal, reply, verify=check)


def decline(client, run):
    card = observed(client, run, "waiting")["chat_runtime"]["pending"]
    client.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()


@pytest.mark.parametrize(
    "declared,status,verdict",
    [
        (True, "missing", "supported"),
        (False, "missing", "supported"),
        (False, "partial", "supported"),
        (False, "missing", "unknown"),
        (False, "missing", "incomplete"),
    ],
)
def test_file_review_cannot_decide_a_cited_answer(tmp_path, declared, status, verdict):
    pid, doc, _ = setup(tmp_path, FACT)
    fid = seed(tmp_path, pid, FILE, OLD)
    script = conversation(declared=declared, status=status, verdict=verdict)
    # An incomplete final review has no spare call for the optional correction.
    limits = dict(max_model_calls=4) if verdict == "incomplete" else {}
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script, gateway_options=limits) as c:
        run = submit(c, base(pid), request(doc, prompt=LESSON + NOTE))
        decline(c, run)
        page = observed(c, run, "completed")
        reply = output(c, run)
        assert not script.packets[0]["delivery"]["operations"]
        assert "取消" in reply["text"] and "已保存" not in reply["text"]
        assert (FACT in reply["text"]) is (verdict == "supported")
        assert [s["quote"] for s in reply["sources"]] == ([FACT] if verdict == "supported" else [])
        assert not page["chat_runtime"].get("effects") and page.get("reason") == "partial"
        assert script.stages.count("verify") == 1 and script.packets[-1]["claims"] == [FACT]
        assert all(t["name"] != "write_file" for t in script.packets[-2]["tools"])
        assert c.get(item(pid, fid)).text == OLD
        assert rows(tmp_path, "SELECT COUNT(*) FROM workspace_file_commits") == [(0,)]


@pytest.mark.parametrize("end", ["recover", "changed", "cancel"])
def test_declined_answer_before_publication(tmp_path, monkeypatch, end):
    pid, doc, _ = setup(tmp_path, FACT)
    fid = seed(tmp_path, pid, FILE, OLD)
    services = _capture_services(monkeypatch)
    script = conversation(declared=True)
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script, start_worker=False) as c:
        (service,) = services
        run = submit(c, base(pid), request(doc, prompt=LESSON + NOTE))
        owner = service.claim()
        assert service.finish(owner, service.execute(owner))
        decline(c, run)
        if end == "cancel":
            c.post(run + "/cancel").raise_for_status()
            observed(c, run, "canceled")
            assert service.claim() is None and len(script.requests) == 3
        else:
            owner = service.claim()
            result = service.execute(owner)
            assert result.declined and FACT in result.reply["text"]
            if end == "recover":
                current = _take_over(service, owner)
                assert service.finish(current, service.execute(current))
                observed(c, run, "completed")
                assert FACT in output(c, run)["text"]
            else:
                seed(tmp_path, pid, FILE, "新版本", file_id=fid, version=2)
                assert service.finish(owner, result)
                assert observed(c, run, "failed")["reason"] == "scope_changed"
            assert script.stages.count("verify") == 1
        assert rows(tmp_path, "SELECT COUNT(*) FROM workspace_file_commits") == [(0,)]
