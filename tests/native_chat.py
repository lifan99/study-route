"""Fixed Chat Completions replies, exercising the real HTTP gateway."""

import json
from collections.abc import Iterable

import httpx


class NativeScript:
    """Replies are provider choices or complete envelopes. No fallback on exhaustion."""

    def __init__(self, replies: Iterable[dict]):
        self.replies = iter(replies)
        self.requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        self.requests.append(json.loads(request.content))
        reply = next(self.replies)
        if "choices" not in reply:
            reply = {
                "choices": [reply],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            }
        return httpx.Response(200, json=reply)


class NativeResponder(NativeScript):
    """Dynamic fixed responses based only on the current authorized model packet."""

    def __init__(self, respond, *, verify=None):
        self.packets = []
        self.stages = []
        self.respond = respond
        self.verify = verify
        super().__init__(self._choices())

    def _choices(self):
        from test_agent_loop import answer, facts

        while True:
            request = self.requests[-1]
            packet = facts(request)
            assert packet["tool_protocol"] == 4
            self.packets.append(packet)
            if packet.get("stage") == "verify":
                self.stages.append("verify")
                if self.verify:
                    yield answer(self.verify(packet))
                else:
                    yield answer(
                        dict(
                            answers_question=True,
                            checks=[
                                dict(claim=i, verdict="supported", sources=[0])
                                for i in range(len(packet["claims"]))
                            ],
                        )
                    )
                continue
            assert "stage" not in packet and "response_format" not in request
            self.stages.append("decide")
            packet["tools"] = [t["function"] for t in request.get("tools", [])]
            result = self.respond(packet)
            if "finish_reason" in result:
                yield result
                continue
            if packet.get("review_required"):
                result["review"] = dict(
                    revision=packet["revision"],
                    items=[
                        dict(quote=x["quote"], status="done")
                        for x in packet["items"] or [dict(quote=packet["current"])]
                    ],
                    missing=[],
                )
            yield answer(result)


def from_passage(packet):
    """Quote the selected passage or a search hit exactly as returned by the worker."""
    hit = packet["passages"][0]
    return dict(text=hit["text"], citations=[dict(passage_id=hit["id"], quote=hit["text"])])
