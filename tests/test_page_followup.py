"""Only the adopted, still-authorized quote may answer a page follow-up."""

from contextlib import closing

import pytest
from chat_activity_client import chat_client
from native_chat import NativeResponder
from test_activity_runs import observed, submit
from test_agent_loop import call, output
from test_chat_web_sources import spec
from test_library_pages import _notice
from test_materials import pdf_bytes

from study_route.activities.chat_support import cited_page_reply
from study_route.db import connect
from study_route.materials import editions

FIRST = "请引用通知中的报到要求。"
FOLLOWUP = "能再核实下是哪一页吗？请带上原句。"
QUOTE = "请提前到场。"
OTHER = "请携带门票。"


def _script(mid, *, page=2, variant=None, other_mid=None):
    def respond(packet):
        first = packet["prompt"] == FIRST
        if packet["prompt"] == "随便打个招呼。":
            return dict(text="你好。", citations=[])
        if not first and variant == "revoke":
            return dict(text="当前没有可用资料。", citations=[])
        target = mid if first or not other_mid else other_mid
        if not packet["tool_results"]:
            return call("lookup", "read_material_page", material_id=target, page=page)
        hit = packet["passages"][-1]
        ref = dict(passage_id=hit["id"], quote=QUOTE)
        other = ref | {"quote": OTHER}
        if first:
            if variant == "subset":
                return dict(text=QUOTE, citations=[ref | {"quote": QUOTE + OTHER}])
            if variant == "multiple":
                return dict(text=QUOTE + OTHER, citations=[ref, other])
            return dict(text=QUOTE, citations=[ref])
        return dict(text="原文在第1页。" + QUOTE, citations=[other if variant == "other" else ref])

    def verify(packet):
        # Even a model that accepts its own page number cannot certify
        # a switch of source, quote, version or immediate parent.
        first = packet["prompt"] == FIRST
        accept = first or variant in {
            "other",
            "multiple",
            "intervening",
            "foreign",
            "memory",
            "replace",
        }
        return dict(
            answers_question=True,
            partial=not accept,
            checks=[
                dict(
                    claim=i,
                    verdict="supported" if accept or i else "contradicted",
                    sources=[i if first else 0],
                )
                for i in range(len(packet["claims"]))
            ],
        )

    return NativeResponder(respond, verify=verify)


@pytest.mark.parametrize(
    "prompt,quote,page",
    [
        (FOLLOWUP, True, 7),
        ("刚才那句话在第几页？", False, 2),
        ("请核对一下刚才引用的页码，并附上原话。", True, 2),
    ],
)
def test_page_followup_uses_published_location(tmp_path, prompt, quote, page):
    url, lid, doc = _notice(tmp_path, QUOTE + OTHER)
    if page != 2:
        with closing(connect(tmp_path)) as db, db:
            pages = ["intro"] * (page - 1) + [QUOTE + OTHER]
            doc = editions.put(db, tmp_path, lid, "notice.pdf", pdf_bytes(*pages))
    script = _script(doc.material_id, page=page)
    with chat_client(tmp_path, url, script=script) as client:
        first = submit(client, url, spec("read", FIRST))
        observed(client, first, "completed")
        (previous,) = output(client, first)["sources"]
        second = submit(client, url, spec("page", prompt))
        status = observed(client, second, "completed")
        result = output(client, second)
        assert not status.get("reason"), result["text"]
        assert f"第{page}页" in result["text"] and "第1页" not in result["text"]
        assert (QUOTE in result["text"]) == quote and OTHER not in result["text"]
        assert result["sources"] == [previous] and previous["page"] == page
        opened = client.get(
            url + f"/materials/{doc.material_id}/versions/{doc.version}/units/{page}/view",
            params=dict(passage_id=previous["passage_id"], turn_id=second.rsplit("/", 1)[1]),
        ).raise_for_status()
        assert QUOTE in opened.text


def test_shorter_followup_cannot_cut_a_prior_quotation(tmp_path):
    url, _, doc = _notice(tmp_path, QUOTE + OTHER)
    script = _script(doc.material_id, variant="subset")
    with chat_client(tmp_path, url, script=script) as client:
        first = submit(client, url, spec("read", FIRST))
        observed(client, first, "completed")
        (previous,) = output(client, first)["sources"]
        assert previous["quote"] == QUOTE + OTHER
        second = submit(client, url, spec("page", FOLLOWUP))
        status = observed(client, second, "completed")
        answer = output(client, second)
        assert not status.get("reason"), answer
        assert "第2页" in answer["text"] and QUOTE + OTHER in answer["text"]
        assert answer["sources"] == [previous]


@pytest.mark.parametrize(
    "variant,prompt",
    [
        ("other", FOLLOWUP),
        ("intervening", FOLLOWUP),
        ("foreign", FOLLOWUP),
        ("multiple", FOLLOWUP),
        ("extra", "刚才那句话在第几页？请带上原句，并解释原因。"),
        ("different", "“请携带门票”这句话在第几页？"),
        ("memory", FOLLOWUP),
        ("replace", FOLLOWUP),
    ],
)
def test_page_followup_requires_the_same_single_quote(tmp_path, variant, prompt):
    url, lid, doc = _notice(tmp_path, QUOTE + OTHER)
    other_mid = None
    if variant == "foreign":
        with closing(connect(tmp_path)) as db, db:
            other_mid = editions.put(
                db, tmp_path, lid, "copy.pdf", pdf_bytes("copy", QUOTE + OTHER)
            ).material_id
    script = _script(doc.material_id, variant=variant, other_mid=other_mid)
    with chat_client(tmp_path, url, script=script) as client:
        first = submit(client, url, spec("read", FIRST))
        observed(client, first, "completed")
        assert len(output(client, first)["sources"]) == (2 if variant == "multiple" else 1)
        if variant == "intervening":
            greeting = submit(client, url, spec("greet", "随便打个招呼。"))
            observed(client, greeting, "completed")
        if variant == "replace":
            with closing(connect(tmp_path)) as db, db:
                editions.put(db, tmp_path, lid, "notice.pdf", pdf_bytes("changed", QUOTE + OTHER))
        second = submit(client, url, spec("page", prompt, memory=variant != "memory"))
        status = observed(client, second, "completed")
        assert status.get("reason"), output(client, second)
        assert "页" not in output(client, second)["text"]
        if variant in {"extra", "different"}:
            assert script.stages[-1] == "verify"
        else:
            assert not output(client, second).get("sources")


def test_page_followup_cannot_restore_a_revoked_source(tmp_path):
    url, _, doc = _notice(tmp_path, QUOTE + OTHER)
    script = _script(doc.material_id, variant="revoke")
    with chat_client(tmp_path, url, script=script) as client:
        first = submit(client, url, spec("read", FIRST))
        observed(client, first, "completed")
        assert output(client, first)["sources"][0]["quote"] == QUOTE
        client.put(
            url + "/chat-library-selection/private-chat", json={"mode": "none", "library_ids": []}
        ).raise_for_status()
        script.packets.clear()
        second = submit(client, url, spec("page", FOLLOWUP))
        observed(client, second, "completed")
        result = output(client, second)
        assert not result.get("sources") and QUOTE not in result["text"]
        assert "第2页" not in result["text"]
        assert QUOTE not in str(script.packets) and doc.material_id not in str(script.packets)


@pytest.mark.parametrize(
    "location",
    [{}, {"page": False}, {"page": -1}, {"page": 1, "locator": {"kind": "sheet"}}],
)
def test_page_followup_cannot_guess_missing_pages(location):
    assert cited_page_reply(location | {"quote": QUOTE}, quote=True) is None
