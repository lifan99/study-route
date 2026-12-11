"""Exercise the one-shot wire contract with synthetic completions and no vendor connection."""

import json

import httpx
import pytest

from study_route.agent.turn_gateway import ModelFailure, ModelGateway

USAGE = {"prompt_tokens": 18, "completion_tokens": 7, "total_tokens": 25}
PASSAGE = {"id": "p-test", "text": "合成试片的标签为霜\n蓝。", "private_note": "本地内部备注"}
PROMPT = "合成试片的标签是什么？"


def completion(content, *, finish="stop", usage=USAGE):
    return httpx.Response(
        200,
        json={
            "choices": [
                {"message": {"role": "assistant", "content": content}, "finish_reason": finish}
            ],
            "usage": usage,
        },
    )


def gateway(handler, **options):
    return ModelGateway(
        **({"enabled": True, "model": "fixture", "base_url": "http://127.0.0.1/v1"} | options),
        transport=httpx.MockTransport(handler),
    )


def answer(model, passages=(), **options):
    return model.answer(
        PROMPT,
        list(passages),
        **(
            {"max_tokens": 51, "before_send": lambda: None, "on_usage": lambda counts: None}
            | options
        ),
    )


def test_selected_passage_and_original_quote_survive_one_fenced_request():
    events = []

    def provider(request):
        events.append("wire")
        assert request.method == "POST" and request.url.path == "/v1/chat/completions"
        sent = json.loads(request.content)
        assert sent["model"] == "fixture" and sent["max_tokens"] == 51
        assert sent["response_format"] == {"type": "json_object"} and sent["stream"] is False
        assert [m["role"] for m in sent["messages"]] == ["system", "user"]
        assert "json" in sent["messages"][0]["content"].lower()
        assert json.loads(sent["messages"][1]["content"]) == {
            "prompt": PROMPT,
            "passages": [{"id": "p-test", "text": "合成试片的标签为霜\n蓝。"}],
        }
        return completion(
            '{"text":"标签为霜蓝。","citations":[{"passage_id":"p-test","quote":"霜蓝"}]}'
        )

    result = answer(
        gateway(provider),
        [PASSAGE],
        before_send=lambda: events.append("fence"),
        on_usage=events.append,
    )
    assert result == {
        "text": "标签为霜蓝。",
        "citations": [{"passage_id": "p-test", "quote": "霜\n蓝"}],
    }
    assert events == ["fence", "wire", USAGE]


def test_zero_passages_allow_a_direct_answer_without_a_citation():
    model = gateway(lambda req: completion('{"text":"你好。","citations":[]}'))
    assert answer(model) == {"text": "你好。", "citations": []}


@pytest.mark.parametrize(
    "config,reason",
    [
        ({"enabled": False}, "model_disabled"),
        ({"base_url": "https://unapproved.invalid"}, "model_configuration"),
        ({"base_url": "https://api.deepseek.com:8888"}, "model_configuration"),
        ({"base_url": "https://api.deepseek.com/proxy"}, "model_configuration"),
        ({"base_url": "http://api.deepseek.com"}, "model_configuration"),
        ({"base_url": "https://not-allowed@api.deepseek.com"}, "model_configuration"),
        ({"base_url": "https://api.deepseek.com"}, "model_configuration"),
        ({"model": ""}, "model_configuration"),
    ],
)
def test_unconfigured_or_unapproved_route_never_reserves_or_sends(config, reason):
    def unexpected(*_):
        pytest.fail("unapproved destination attempted an operation")

    with pytest.raises(ModelFailure) as error:
        answer(gateway(unexpected, **config), before_send=unexpected, on_usage=unexpected)
    assert error.value.reason == reason


def test_revoked_scope_from_last_permission_check_reaches_its_owner_without_sending():
    class Revoked(ValueError):
        pass

    def revoke():
        raise Revoked("选材授权已改变")

    model = gateway(lambda _: pytest.fail("revoked request reached provider"))
    with pytest.raises(Revoked):
        answer(model, [PASSAGE], before_send=revoke)


@pytest.mark.parametrize(
    "reply,reason",
    [
        (completion("{", finish="length"), "model_output_truncated"),
        (completion(None, finish="content_filter"), "model_refused"),
        (completion("  "), "model_output_invalid"),
        (completion('{"text":"   ","citations":[]}'), "model_output_invalid"),
        (completion('{"text":"回答","citations":[],"tool":"web"}'), "model_output_invalid"),
        (completion('{"text":"回答","text":"重复字段","citations":[]}'), "model_output_invalid"),
        (
            completion('{"text":"回答","citations":[{"passage_id":"p-other","quote":"霜蓝"}]}'),
            "model_output_invalid",
        ),
        (
            completion('{"text":"回答","citations":[{"passage_id":"p-test","quote":"虚构引句"}]}'),
            "model_output_invalid",
        ),
    ],
)
def test_known_model_response_reports_usage_once_and_rejects_unpublishable_text(reply, reason):
    timeline = []

    def provider(_request):
        timeline.append("wire")
        return reply

    with pytest.raises(ModelFailure) as error:
        answer(gateway(provider), [PASSAGE], on_usage=timeline.append)
    assert error.value.reason == reason
    assert timeline == ["wire", USAGE]
    assert "回答" not in str(error.value) and PROMPT not in str(error.value)


@pytest.mark.parametrize(
    "status,reason",
    [
        (307, "model_request_rejected"),
        (403, "model_request_rejected"),
        (502, "model_result_unknown"),
    ],
)
def test_http_failures_do_not_redirect_or_resend_or_expose_response(status, reason):
    called = []

    def provider(req):
        called.append(req.url.host)
        return httpx.Response(
            status, headers={"Location": "https://unapproved.invalid"}, text="合成敏感错误"
        )

    with pytest.raises(ModelFailure) as error:
        answer(gateway(provider))
    assert called == ["127.0.0.1"] and error.value.reason == reason
    assert "合成敏感错误" not in str(error.value)


def test_disconnected_after_send_stays_unknown_and_never_resends():
    events = []

    def provider(_request):
        events.append("wire")
        raise httpx.ReadTimeout("合成上游已收到请求，回执丢失")

    with pytest.raises(ModelFailure) as error:
        answer(
            gateway(provider), before_send=lambda: events.append("fence"), on_usage=events.append
        )
    assert events == ["fence", "wire"]
    assert error.value.reason == "model_result_unknown" and "合成上游" not in str(error.value)


def test_explicit_official_route_ignores_environment_transport_settings(monkeypatch):
    def local_wire(_transport, request):
        assert request.url == "https://api.deepseek.com/chat/completions"
        assert request.headers["Authorization"] == "Bearer synthetic-for-test"
        return completion('{"text":"你好。","citations":[]}')

    # Replace the socket transport before constructing anything that can send. An
    # inherited trust store or proxy would instead fail client construction.
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", local_wire)
    monkeypatch.setenv("SSL_CERT_FILE", "/does/not/exist/synthetic-test.pem")
    monkeypatch.setenv("HTTPS_PROXY", "invalid-scheme://unused.invalid")
    model = ModelGateway(
        enabled=True,
        base_url="https://api.deepseek.com",
        model="fixture",
        api_key="synthetic-for-test",
    )
    assert answer(model)["text"] == "你好。"
    assert "synthetic-for-test" not in repr(model)


@pytest.mark.parametrize("field", ["tool_calls", "server_tool_calls"])
def test_answer_only_stage_refuses_a_reply_that_claims_provider_side_tools(field):
    receipts = []
    reply = {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "content": '{"text":"已获取外部资料。","citations":[]}',
                    field: [{"id": "synthetic-tool"}],
                },
            }
        ],
        "usage": USAGE,
    }
    with pytest.raises(ModelFailure) as error:
        answer(gateway(lambda req: httpx.Response(200, json=reply)), on_usage=receipts.append)
    assert error.value.reason == "model_output_invalid" and receipts == [USAGE]


def test_legacy_invalid_proxy_is_still_a_safe_model_configuration_error(monkeypatch):
    import time

    from study_route.agent.model import ModelUnavailable, complete

    def forbid_wire(*args):
        pytest.fail("invalid proxy configuration reached a socket transport")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbid_wire)
    monkeypatch.setenv("HTTPS_PROXY", "invalid-scheme://synthetic-private.invalid")
    monkeypatch.setenv("https_proxy", "invalid-scheme://synthetic-private.invalid")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    with pytest.raises(ModelUnavailable, match="无法连接") as error:
        complete(
            base_url="https://local-fixture.invalid/v1",
            model="fixture",
            api_key="",
            messages=[],
            schema={},
            name="legacy",
            max_tokens=20,
            deadline=time.monotonic() + 5,
            transport=None,
        )
    assert "synthetic-private" not in str(error.value)


@pytest.mark.parametrize(
    "passages",
    [
        [{"id": "one", "text": "有界片段"}] * 2,
        [{"id": "one", "text": "长" * 1601}],
        [{"id": "one", "text": "  "}],
    ],
)
def test_invalid_input_does_not_fence_or_charge_a_call(passages):
    def unexpected(*_):
        pytest.fail("invalid input reserved a request")

    with pytest.raises(ModelFailure) as error:
        answer(gateway(unexpected), passages, before_send=unexpected, on_usage=unexpected)
    assert error.value.reason == "model_input_invalid"


def test_a_failed_usage_write_cannot_publish_or_resend():
    class ReceiptStorageError(ValueError):
        pass

    calls = []

    def provider(request):
        calls.append("wire")
        return completion('{"text":"回答。","citations":[]}')

    def failed_write(counts):
        calls.append(counts)
        raise ReceiptStorageError

    with pytest.raises(ReceiptStorageError):
        answer(gateway(provider), on_usage=failed_write)
    assert calls == ["wire", USAGE]


def test_route_identity_follows_actual_endpoint_and_model_across_credential_rotation():
    initial = ModelGateway(
        enabled=True, base_url="https://api.deepseek.com/v1", model="synthetic-a", api_key="first"
    )
    equivalent = ModelGateway(
        enabled=False,
        base_url="HTTPS://API.DEEPSEEK.COM:443/v1/",
        model="synthetic-a",
        api_key="rotated",
        transport=httpx.MockTransport(lambda _: pytest.fail("route identity sent a request")),
    )
    assert initial.route_id == equivalent.route_id
    assert len(initial.route_id) == 64 and set(initial.route_id) <= set("0123456789abcdef")
    other_routes = [
        ModelGateway(base_url="https://api.deepseek.com/v1", model="synthetic-b"),
        ModelGateway(base_url="http://127.0.0.1:8100/v1", model="synthetic-a"),
        ModelGateway(base_url="http://127.0.0.1:8101/v1", model="synthetic-a"),
        ModelGateway(base_url="http://127.0.0.1:8101", model="synthetic-a"),
    ]
    assert len({initial.route_id, *(route.route_id for route in other_routes)}) == 5


@pytest.mark.parametrize(
    "response,receipts",
    [
        (
            httpx.Response(202, json={"status": "processing", "usage": {"total_tokens": 7}}),
            [{"total_tokens": 7}],
        ),
        (httpx.Response(202, json={"status": "processing"}), []),
        (httpx.Response(202, text="pending"), []),
        (httpx.Response(202, content=b"x" * 65537), []),
        (httpx.Response(204), []),
    ],
)
def test_acceptance_without_a_final_completion_never_resends(response, receipts):
    events = []

    def provider(_request):
        events.append("wire")
        return response

    with pytest.raises(ModelFailure) as error:
        answer(
            gateway(provider), before_send=lambda: events.append("fence"), on_usage=events.append
        )
    assert error.value.reason == "model_result_unknown"
    assert events == ["fence", "wire", *receipts]


# Hand-written bytes preserve duplicates that a Python dict or response.json= would erase.
_COMPLETE_CHOICE = (
    rb'{"finish_reason":"stop","message":{"content":"{\"text\":\"ok\",\"citations\":[]}"}}'
)
_AMBIGUOUS_FINISH = (
    rb'{"choices":[{"finish_reason":"length","finish_reason":"stop",'
    rb'"message":{"content":"{\"text\":\"ok\",\"citations\":[]}"}}],"usage":{"total_tokens":7}}'
)


@pytest.mark.parametrize(
    "raw,receipts",
    [
        (_AMBIGUOUS_FINISH, [{"total_tokens": 7}]),
        (
            b'{"choices":[],"choices":[' + _COMPLETE_CHOICE + b'],"usage":{"total_tokens":7}}',
            [{"total_tokens": 7}],
        ),
        (
            b'{"choices":['
            + _COMPLETE_CHOICE
            + b'],"usage":{"total_tokens":1},"usage":{"total_tokens":99}}',
            [],
        ),
        (
            b'{"choices":['
            + _COMPLETE_CHOICE
            + b'],"usage":{"total_tokens":1,"total_tokens":99,"prompt_tokens":2}}',
            [{"prompt_tokens": 2}],
        ),
    ],
)
def test_ambiguous_wire_receipt_cannot_publish_or_charge_an_ambiguous_counter(raw, receipts):
    events = []

    def provider(_request):
        events.append("wire")
        return httpx.Response(200, content=raw)

    with pytest.raises(ModelFailure) as error:
        answer(gateway(provider), on_usage=events.append)
    assert error.value.reason == "model_output_invalid"
    assert events == ["wire", *receipts]


def test_legacy_schema_mode_preserves_its_outer_receipt_parser():
    import time

    from study_route.agent.model import complete

    text, usage = complete(
        base_url="http://127.0.0.1/v1",
        model="fixture",
        api_key="",
        messages=[],
        schema={},
        name="legacy",
        max_tokens=20,
        deadline=time.monotonic() + 5,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=_AMBIGUOUS_FINISH)),
    )
    assert json.loads(text) == {"text": "ok", "citations": []}
    assert usage == {"total_tokens": 7}
