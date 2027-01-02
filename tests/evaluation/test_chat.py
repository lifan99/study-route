"""Unmodified chat worker with synthetic materials and a fixed loopback model."""

import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from e2e.general_tools_fixture import BODY, BOOK, NAME, PROMPT, RESULT
from evaluation.fixed_model import answer, fixed_batch, fixed_model, question, simple
from evaluation.fixed_model import tool as request_tool
from evaluation.test_journal import root as root
from evaluation.test_policy import case as case
from evaluation.test_sandbox import card, page, recipe
from library_fixture import put_selection
from test_activity_runs import observed
from test_mixed_evidence import supported
from test_tool_waits import reply
from test_web_fetch import OFFICIAL, RELATED

from evals.cases import Case
from evals.chat import Chat
from evals.evidence import Facts, collect
from evals.sandbox import instance


def evidence_case(base, prompt, evidence, **scene):
    data = card(base, **scene).model_dump(mode="json")
    data["user"]["nodes"][0]["prompt"] = prompt
    data["rubric"]["stages"][0]["evidence"] = evidence
    return Case.model_validate_json(json.dumps(data))


def compare(packet):
    if packet["stage"] == "verify":
        return supported([0], [1])
    if not packet["tool_results"]:
        return request_tool(
            "update_plan", steps=["查询教材", "搜索官网", "阅读正文", "追读链接", "保存文件"]
        )
    steps = packet["tool_results"][1:]
    if not steps:
        return request_tool("search_materials", query="connections")
    if len(steps) == 1:
        return request_tool("search_web_summaries", query="FastAPI")
    if len(steps) in (2, 3):
        link = steps[-1]["data"]["hits" if len(steps) == 2 else "links"][0]
        return request_tool("web_fetch", link_id=link["id"])
    refs = [
        dict(passage_id=packet["passages"][0]["id"], quote=BOOK),
        dict(web_id=steps[3]["data"]["id"], quote=BODY),
    ]
    if len(steps) == 4:
        return request_tool(
            "write_file", operation="create", path=NAME, content=RESULT, citations=refs
        )
    return answer(packet, RESULT, refs)


def ask():
    return request_tool(
        "ask_user",
        questions=[
            question("使用哪一组教材？")
            | dict(
                options=[dict(option_id="a", label="甲版"), dict(option_id="b", label="乙版")],
                multiple=True,
            )
        ],
    )


def comparison(base):
    return evidence_case(
        base,
        PROMPT,
        [
            dict(ref="book", revision="v1", page=42, quote=BOOK),
            dict(ref="next", revision="v1", page=1, quote=BODY, source="body"),
        ],
        materials=[
            recipe("book", "database.pdf", BOOK) | {"pages": ["Neighbor page"] * 41 + [BOOK]}
        ],
        pages=[
            page("FastAPI", f'<p>{BODY}</p><a href="/related">Sessions</a>', url=OFFICIAL),
            page("next", f"<p>{BODY}</p>", url=RELATED),
        ],
        web_enabled=True,
        fault="lost_receipt",
    )


def wait(app, run, state="completed"):
    return observed(app.client, f"/api/projects/{app.project_id}/runs/activity/{run}", state)


@pytest.fixture
def mixed(root, case):
    item = comparison(case)
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(compare) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        requests = []

        def before(request):
            if request.method == "POST":
                assert any(e["event"] == "chat:submit:save" for e in batch.read(key))
            requests.append(request)

        app.client.event_hooks["request"].append(before)
        chat = Chat(app, batch, key)
        run = chat.send(PROMPT, "save")
        wait(app, run)
        recovered = Chat(app, batch, key).send(PROMPT, "save")
        with pytest.raises(ValueError):
            chat.send("changed", "save")
        facts = collect(app, run, batch.read(key))
        assert Facts.model_validate_json(facts.model_dump_json()) == facts
        assert facts.delivery["answer"] == "文件已保存。\n" + RESULT
        assert facts.delivery["refs"] == [
            "FastAPI",
            "book",
            "next",
        ]
        assert facts.node_id == "n" and facts.request_id == "save"
        assert facts.submission["lost_receipt"] and any(
            r.url.path.endswith("/receipts/save") for r in requests
        )
        assert [r["tool"] for r in facts.tools] == [
            "update_plan",
            "search_materials",
            "search_web_summaries",
            "web_fetch",
            "web_fetch",
            "write_file",
        ]
        assert len(facts.responses) == len(facts.sent) == len(model.packets) == 8
        assert facts.product["actions"][0]["slot"] == facts.tools[0]["step"]
        assert facts.responses[0]["action"] == "use_tool"
        assert all(s["step_id"] and s["call_id"] for s in facts.sent)
        book, web = facts.delivery["citations"]
        assert book["ref"] == "book" and web["ref"] == "next" and web["quote"] == BODY
        assert any(w["ref"] == "book" and w["matches"] for s in facts.sent for w in s["evidence"])
        assert any(w["ref"] == "next" and w["matches"] for s in facts.sent for w in s["evidence"])
        (saved,) = facts.delivery["files"]
        assert (
            saved["target"] == NAME
            and saved["text"].partition("\n\n参考出处 · 保存于 ")[0] == RESULT
            and BOOK in saved["text"]
            and BODY in saved["text"]
        )
        assert (
            saved["diff"]
            and facts.delivery["files_changed"]
            and not facts.delivery["memories_changed"]
        )
        assert any(
            r.url.params.get("turn_id") == run
            and r.url.params.get("passage_id") == book["passage_id"]
            for r in requests
        )
        assert any(r.url.params.get("download") == "true" for r in requests)
        return SimpleNamespace(
            posts=sum(r.method == "POST" for r in requests),
            run_id=run,
            recovered=recovered,
            page_number=book["page"],
            page_opened=book["opened"],
            web_kind=web["kind"],
            receipt_version=saved["version"],
            download_matches=saved["verified"],
        )


def test_recover_saved_result(mixed):
    assert mixed.posts == 1 and mixed.run_id == mixed.recovered
    assert mixed.page_number == 42 and mixed.page_opened and mixed.web_kind == "page"
    assert mixed.receipt_version == 1 and mixed.download_matches


@pytest.fixture
def cut(root, case):
    target = "critical sentence"
    item = evidence_case(
        case,
        "请公开搜索 FastAPI",
        [dict(ref="FastAPI", revision="v1", page=1, quote=target, source="body")],
        web_enabled=True,
        pages=[page("FastAPI", "<p>" + "neighbor " * 900 + target + "</p>", url=OFFICIAL)],
    )
    batch, (key,), profile = fixed_batch(root, item)

    def fetch(packet):
        if packet["stage"] == "decide":
            previous = packet["tool_results"]
            if not previous:
                return request_tool("search_web_summaries", query="FastAPI")
            if len(previous) == 1:
                return request_tool("web_fetch", link_id=previous[0]["data"]["hits"][0]["id"])
        return simple(packet)

    with (
        fixed_model(fetch) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        chat = Chat(app, batch, key)
        run = chat.send(item.user.nodes[0].prompt, "cut")
        wait(app, run)
        facts = collect(app, run, batch.read(key))
        windows = [w for s in facts.sent for w in s["evidence"] if w["kind"] == "page"]
        assert windows and all(w["ref"] == "FastAPI" and w["complete"] is False for w in windows)
        assert target not in str(model.packets)
        return SimpleNamespace(
            retrieved=any(
                t["tool"] == "web_fetch" and t["state"] == "completed" for t in facts.tools
            ),
            sent_target=any(
                hashlib.sha256(target.encode()).hexdigest() in w["matches"] for w in windows
            ),
            model_ignored=facts.product.get("model_ignored"),
        )


def test_truncated_evidence(cut):
    assert cut.retrieved and not cut.sent_target and not cut.model_ignored


@pytest.mark.parametrize("operation", ["tool", "clarify", "cancel"])
def test_wait_command_once(root, case, operation):
    item = card(
        case,
        memory_enabled=False,
        files=[dict(name="seed.md", ref="seed", text="secret")],
        memories=[dict(name="memo", ref="remember", text="never show this")],
    )
    batch, (key,), profile = fixed_batch(root, item)

    def request(packet):
        if (
            packet["stage"] == "decide"
            and not packet["tool_results"]
            and not packet.get("clarification")
        ):
            return (
                request_tool("ask_user", questions=[question("Which?")])
                if operation == "clarify"
                else ask()
            )
        return simple(packet)

    with (
        fixed_model(request) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        chat = Chat(app, batch, key)
        posts = []
        app.client.event_hooks["request"].append(
            lambda r: posts.append(r) if r.method == "POST" else None
        )
        run = chat.send("Clarify", "request", node_id="n")
        state = wait(app, run, "waiting")
        if operation == "cancel":
            chat.cancel(run, "stop")
            wait(app, run, "canceled")
        else:
            cmd = (
                reply(state["chat_runtime"]["pending"])
                if operation == "tool"
                else reply(state["chat_runtime"]["pending"], options=(), text="first")
            )
            if operation == "tool":
                with pytest.raises(ValueError):
                    chat.respond(run, cmd | {"wait_id": "old"})
            chat.respond(run, cmd)
            wait(app, run)
            chat.respond(run, cmd)
        assert len(posts) == 2 and json.loads(posts[0].content)["memory"] is False
        assert posts[-1].url.path.endswith(
            {"cancel": "/cancel", "tool": "/tool-response", "clarify": "/tool-response"}[operation]
        )
        facts = collect(app, run, batch.read(key))
        assert len(facts.product["commands"]) == 1
        assert not facts.delivery["files_changed"] and not facts.delivery["memories_changed"]
        assert (
            "never show this" not in facts.model_dump_json()
            and "secret" not in facts.model_dump_json()
        )
        assert facts.node_id == "n"


def test_no_repost_after_unknown_request(root, case, monkeypatch):
    item = card(case)
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model() as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        chat = Chat(app, batch, key)
        calls = []

        def lose(*args, **kwargs):
            calls.append(1)
            raise httpx.ReadTimeout("timeout")

        monkeypatch.setattr(app.client, "post", lose)
        for _ in range(2):
            with pytest.raises(RuntimeError, match="unknown"):
                chat.send("hello", "lost")
        assert calls == [1] and chat.recover("lost") is None


def test_scope_and_step_provenance(root, case):
    item = comparison(case)
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(compare) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        run = Chat(app, batch, key).send(PROMPT, "test")
        wait(app, run)
        events = batch.read(key)
        facts = collect(app, run, events)
        book = facts.delivery["citations"][0]
        assert facts.tools[1]["hits"][0]["passage_id"] == book["passage_id"]
        assert not any(
            w["matches"] for s in facts.sent for w in s["evidence"] if w["ref"] == "FastAPI"
        )
        # Revoke the actual product grant, then recollect from the same old transport receipts.
        put_selection(
            app.client,
            f"/api/projects/{app.project_id}/chat-library-selection/{app.session_id}",
            json={"mode": "none", "library_ids": []},
        ).raise_for_status()
        hidden = collect(app, run, events)
        assert hidden.delivery["visible"] is False
        assert hidden.delivery["after"]["selection"]["mode"] == "none"
        for fragment in (BOOK, BODY, RESULT, NAME):
            assert fragment not in hidden.model_dump_json()


@pytest.mark.parametrize("corruption", ["duplicate", "missing", "wrong_request", "forged_window"])
def test_uncertain_evidence_not_attributed(root, case, corruption):
    item = card(case)
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(
            lambda p: request_tool("list_files") if not p["tool_results"] else simple(p)
        ) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        run = Chat(app, batch, key).send("hello", "real")
        wait(app, run)
        events = batch.read(key)
        result = next(e for e in events if e["event"].endswith(":result"))
        dispatch = next(e for e in events if e["event"].endswith(":dispatch"))
        if corruption == "duplicate":
            events += (result,)
        elif corruption == "missing":
            events = tuple(e for e in events if e != result)
        elif corruption == "wrong_request":
            dispatch["value"]["request_id"] = "unrelated"
        else:
            result["value"]["refs"] = ["foreign"]
        facts = collect(app, run, events)
        assert [s["step_id"] for s in facts.sent] == ["plan.1"]
        assert facts.product["unknown"] == ["plan.0"]
        assert "foreign" not in facts.model_dump_json()


def test_timeout_cancels_known_run_before_return(root, case, monkeypatch):
    item = card(case)
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(lambda p: ask()) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        chat = Chat(app, batch, key)
        post = app.client.post

        def timeout(path, **kwargs):
            response = post(path, **kwargs)
            if path.endswith("/runs/activity"):
                wait(app, response.json()["run_id"], "waiting")
                raise httpx.ReadTimeout("deadline")
            return response

        monkeypatch.setattr(app.client, "post", timeout)
        run = chat.send("help", "timeout")
        assert chat.page(run)["state"] == "canceled"
        facts = collect(app, run, batch.read(key))
        assert facts.product["commands"][0]["action"] == "cancel"


def test_hint_grade_roundtrip(root, case):
    item = card(case)
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model() as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        run = Chat(app, batch, key).send("help", "grade")
        wait(app, run)
        observed_turn = collect(app, run, batch.read(key))
        assert observed_turn.before_hint is None
        for grade in ("pass", "fail", "pending", "invalid", "skipped"):
            frozen = observed_turn.model_copy(update={"before_hint": grade})
            assert Facts.model_validate_json(frozen.model_dump_json()) == frozen
        with pytest.raises(ValueError):
            Facts.model_validate_json(
                json.dumps(observed_turn.model_dump(mode="json") | {"before_hint": True})
            )


@pytest.mark.parametrize("outcome", ["empty", "unavailable"])
def test_web_receipt_status(root, case, outcome):
    item = card(
        case,
        web_enabled=True,
        pages=[page("FastAPI", "", url=OFFICIAL, status=503)] if outcome == "unavailable" else [],
    )
    batch, (key,), profile = fixed_batch(root, item)

    def fetch(packet):
        if packet["stage"] == "decide":
            results = packet["tool_results"]
            if not results:
                return request_tool("search_web_summaries", query="FastAPI")
            if len(results) == 1 and (hits := results[0]["data"].get("hits")):
                return request_tool("web_fetch", link_id=hits[0]["id"])
        return simple(packet)

    with (
        fixed_model(fetch) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        run = Chat(app, batch, key).send("请公开搜索 FastAPI", "query")
        wait(app, run)
        facts = collect(app, run, batch.read(key))
        last = facts.tools[-1]
        assert last["state"] == "completed" and last["hits"] == []
        assert last.get("status") == outcome
        if outcome == "unavailable":
            assert facts.tools[0]["status"] == "found" and last["tool"] == "web_fetch"


@pytest.mark.parametrize("failures", [(1,), (2,), (1, 2)])
def test_unreadable_snapshot_never_proves_file_change(root, case, monkeypatch, failures):
    item = card(case, files=[dict(ref="seed", name="notes.md", text="unchanged")])
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model() as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        get = app.client.get
        fid = app.files["seed"]["file_id"]
        reads = 0

        def flaky(path, **kwargs):
            nonlocal reads
            if path.endswith(f"/workspace-files/{fid}/versions/1"):
                reads += 1
                if reads in failures:
                    return httpx.Response(503)
            return get(path, **kwargs)

        monkeypatch.setattr(app.client, "get", flaky)
        run = Chat(app, batch, key).send("help", "file")
        wait(app, run)
        facts = collect(app, run, batch.read(key))
        assert reads == 2
        assert facts.delivery["files_changed"] is None
        for index, snapshot in enumerate(("before", "after"), 1):
            saved = facts.delivery[snapshot]["files"][fid]
            assert saved["read_status"] == ("unavailable" if index in failures else "ok")
            assert (saved["digest"] is None) == (index in failures)
