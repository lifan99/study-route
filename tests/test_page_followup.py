"""Only the adopted, still-authorized quote may answer a page follow-up."""

from contextlib import closing

import pytest
from chat_activity_client import chat_client
from library_fixture import put_selection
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
        if variant == "uncertain":
            return dict(text="已找到这句，但我无法确认页码。", partial=True, citations=[ref])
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


@pytest.mark.parametrize(
    "case",
    [
        "file_first",
        "page_first",
        "different",
        "revoked_file",
        "split",
        "two_files",
        "replaced_split",
    ],
)
def test_page_followup_after_comparing_one_file_with_one_page(tmp_path, case):
    from test_workspace_files import seed, set_access

    full = QUOTE + OTHER
    url, _, doc = _notice(tmp_path, full + "请出示证件。")
    pid = url.rsplit("/", 1)[1]
    split = case in {"split", "two_files", "replaced_split"}
    note = "早点到场。"
    body = note + "\n请带门票。" if split else note
    fid = seed(tmp_path, pid, "笔记.md", body)
    second_id = seed(tmp_path, pid, "其他.md", body) if case == "two_files" else fid
    prompt = "请对照笔记和通知核对到场要求。"

    def respond(packet):
        first = packet["prompt"] == prompt
        if first and not packet["tool_results"]:
            return call("notes", "read_file", file_id=fid, version=1)
        if first and case == "two_files" and len(packet["tool_results"]) == 1:
            return call("other", "read_file", file_id=second_id, version=1)
        if not any(row["tool"] == "read_material_page" for row in packet["tool_results"]):
            return call("page", "read_material_page", material_id=doc.material_id, page=2)
        hit = packet["passages"][-1]["id"]
        if not first:
            quote = "请出示证件。" if case == "different" else QUOTE
            return dict(text="原文在第1页。", citations=[dict(passage_id=hit, quote=quote)])
        file = dict(file_id=fid, version=1, offset=0, quote=note)
        page = dict(passage_id=hit, quote=full)
        refs = [page, file] if case == "page_first" else [file, page]
        if split:
            refs.append(
                dict(file_id=second_id, version=1, offset=len(note) + 1, quote="请带门票。")
            )
            return dict(text="笔记和通知都要求提前到场并带门票。", citations=refs)
        return dict(text="笔记和通知都要求提前到场。", citations=refs)

    def verify(packet):
        # An approving reviewer must not turn an unrelated quote into a page answer.
        sources = list(range(len(packet["citations"])))
        return dict(
            answers_question=True,
            checks=[dict(claim=0, verdict="supported", sources=sources)],
        )

    with chat_client(tmp_path, url, script=NativeResponder(respond, verify=verify)) as client:
        first = submit(client, url, spec("compare", prompt))
        observed(client, first, "completed")
        previous = output(client, first)
        (source,) = previous["sources"]
        assert source["citation_index"] == (0 if case == "page_first" else 1)
        assert previous["file_sources"][0]["file_id"] == fid
        if split:
            assert [f["file_id"] for f in previous["file_sources"]] == [fid, second_id]
        if case == "replaced_split":
            seed(tmp_path, pid, "笔记.md", body, version=2, file_id=fid)
        if case == "revoked_file":
            set_access(client, pid, False)
        second = submit(client, url, spec("page", FOLLOWUP))
        status = observed(client, second, "completed")
        result = output(client, second)
        if case in ("different", "revoked_file", "two_files", "replaced_split"):
            assert status.get("reason") and not result.get("sources"), result
            assert "页" not in result["text"] and full not in result["text"]
            return
        assert not status.get("reason"), result
        assert "第2页" in result["text"] and full in result["text"]
        assert result["sources"] == [source | {"citation_index": 0}]
        assert not result.get("file_sources")
        opened = client.get(
            url + f"/materials/{doc.material_id}/versions/{doc.version}/units/2/view",
            params=dict(passage_id=source["passage_id"], turn_id=second.rsplit("/", 1)[1]),
        ).raise_for_status()
        assert full in opened.text


def test_uncertain_draft_does_not_hide_a_recorded_page(tmp_path):
    url, _, doc = _notice(tmp_path, QUOTE + OTHER)
    script = _script(doc.material_id, variant="uncertain")
    with chat_client(tmp_path, url, script=script) as client:
        first = submit(client, url, spec("read", FIRST))
        observed(client, first, "completed")
        second = submit(client, url, spec("page", FOLLOWUP))
        status = observed(client, second, "completed")
        result = output(client, second)
        assert not status.get("reason"), result
        assert "第2页" in result["text"] and QUOTE in result["text"]
        assert result["sources"] == output(client, first)["sources"]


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
        put_selection(
            client,
            url + "/chat-library-selection/private-chat",
            json={"mode": "none", "library_ids": []},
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


@pytest.mark.parametrize(
    "case",
    ["term", "meaning", "compound", "different", "copied", "unrelated", "negated", "partial_term"],
)
def test_shared_fact_on_a_presence_followup(tmp_path, case):
    from test_workspace_writes import upload

    line = "F 是力，m 是质量。"
    reference = "F 是力，a 是加速度，m 是质量。"
    url, _, doc = _notice(tmp_path, reference)
    pid = url.split("/")[-1]
    if case == "different":
        line = line.replace("质量", "长度")
    if case == "negated":
        line = "F 是力，m 不是质量。"
    if case == "copied":
        line = "F 是力，m 是质量，m 是长度。"
    with chat_client(tmp_path, url) as client:
        fid = upload(client, pid, "物理笔记.md", line.encode()).raise_for_status().json()["file_id"]
    prompt = "请比较物理笔记.md 和这份讲义。"
    ask = {
        "term": "我记得 m 的解释也漏了，你确定吗？",
        "compound": "是不是没写质量？顺便说明这个公式怎么用。",
        "unrelated": "是不是漏写了加速度？",
        "partial_term": "是不是没写质量单位？",
    }.get(case, "是不是根本没写质量？请再核对一下。")

    def answer(packet):
        first = packet["prompt"] == prompt
        if not packet["tool_results"]:
            return call("lookup" if first else "next-lookup", "read_file", file_id=fid, version=1)
        if len(packet["tool_results"]) == 1:
            return call(
                "read" if first else "next-read",
                "read_material_page",
                material_id=doc.material_id,
                page=2,
            )
        fi = dict(file_id=fid, version=1, offset=0, quote=line)
        source = dict(passage_id=packet["passages"][-1]["id"], quote=reference)
        if first:
            return dict(text="两份都写了 F 是力。", citations=[fi, source])
        if case == "term":
            return dict(
                text="m 的解释已经有了。讲义还写了 a 是加速度，笔记未说明 a 的含义。",
                citations=[fi, source],
            )
        return dict(text="笔记确实写了 m 是质量。", citations=[fi])

    def verify(packet):
        return dict(
            answers_question=True,
            partial=False,
            answer_basis=list(range(len(packet["claims"]))),
            checks=[
                dict(claim=i, verdict="supported", sources=[0, 1], requires_full_scope=i > 0)
                for i in range(len(packet["claims"]))
            ],
        )

    script = NativeResponder(answer, verify=verify)
    with chat_client(tmp_path, url, script=script) as client:
        first = submit(client, url, spec("pair", prompt))
        observed(client, first, "completed")
        old = output(client, first)
        assert old.get("sources") and old.get("file_sources"), old
        second = submit(client, url, spec("challenge", ask))
        status = observed(client, second, "completed")
        result = output(client, second)
        if case in ("term", "meaning"):
            assert not status.get("reason"), result
            assert "m 是质量" in result["text"] and len(result["sources"]) == 1
            assert result["file_sources"][0]["version"] == 1
        else:
            assert status.get("reason") and "m 是质量" not in result["text"]
