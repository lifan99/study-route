"""Fixed Chat Completions replies, exercising the real HTTP gateway."""

import json

import httpx


class NativeScript:
    """Replies are provider choices or complete envelopes. No fallback on exhaustion."""

    def __init__(self, replies: list[dict]):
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
