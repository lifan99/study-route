"""A fresh, explicit loopback chat-completions service for offline entry tests."""

import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

from evals.capabilities import NATIVE_CHECKS
from evals.cases import Case, Key
from evals.journal import Journal
from evals.profile import Authorization, Profile, Route, freeze


def fixed_profile(*cases: Case) -> Profile:
    def route(model):
        return Route(
            channel="fixed",
            endpoint="https://fixed.invalid/v1",
            model=model,
            capabilities=NATIVE_CHECKS,
        )

    profile = Profile(
        mode="offline",
        primary=route("flash"),
        control=route("pro"),
        simulator=route("flash"),
        judge=route("qwen"),
    )
    return profile.model_copy(
        update={
            "grants": tuple(
                Authorization(
                    case_id=card.case_id,
                    revision=card.revision,
                    recipient=profile.recipient(rule.role),
                    **rule.model_dump(),
                )
                for card in cases
                for rule in card.scene.grants
            )
        }
    )


def fixed_batch(root, *cards: Case):
    profile = fixed_profile(*cards)
    keys = tuple(Key(c.case_id, c.revision, "primary", 1) for c in cards)
    return Journal.create(root, freeze(profile, cards, keys, False), 0), keys, profile


class _GeneratedCall(dict):
    """Generated choices need a fresh ID. Raw protocol fixtures stay byte-for-byte intact."""


def tool(name, /, **arguments):
    """One native proposal. The service assigns a fresh ID per HTTP request."""
    return _GeneratedCall(
        finish_reason="tool_calls",
        message=dict(
            role="assistant",
            content=None,
            tool_calls=[
                dict(
                    type="function",
                    function=dict(name=name, arguments=json.dumps(arguments, ensure_ascii=False)),
                )
            ],
        ),
    )


def answer(packet, text, citations=()):
    result = dict(text=text, citations=list(citations), partial=False)
    if packet.get("review_required"):
        items = packet["items"] or [dict(quote=packet["current"])]
        result["review"] = dict(
            revision=packet["revision"],
            items=[dict(quote=item["quote"], status="done") for item in items],
            missing=[],
        )
    return result


def save(packet):
    if not packet["tool_results"]:
        return tool(
            "write_file", operation="create", path="回执.md", content="已提交", citations=[]
        )
    return simple(packet)


def question(text, ident="course"):
    return dict(question_id=ident, text=text, allow_text=True)


def simple(packet):
    return answer(packet, "普通回答。")


@contextmanager
def fixed_model(reply=simple):
    """reply(packet) returns product JSON or a raw content string; never use with real data."""
    requests = []
    packets = []
    errors = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/v1/chat/completions" or self.headers.get("Authorization"):
                self.send_error(403)
                return
            try:
                request = json.loads(self.rfile.read(int(self.headers["content-length"])))
                requests.append(request)
                packet = json.loads(request["messages"][1]["content"])
                schema = request.get("response_format", {}).get("json_schema")
                native = "response_format" not in request
                if schema:
                    packet["stage"] = schema["name"]
                elif native:
                    packet["stage"] = "decide"
                    packet["tools"] = [tool["function"] for tool in request.get("tools", ())]
                packets.append(packet)
                result = reply(packet)
                content = result if isinstance(result, str) else json.dumps(result)
                choice = (
                    result
                    if native and isinstance(result, dict) and "finish_reason" in result
                    else {"finish_reason": "stop", "message": {"content": content}}
                )
                if isinstance(choice, _GeneratedCall):
                    choice["message"]["tool_calls"][0]["id"] = f"fixed-{len(requests)}-0"
                raw = json.dumps(
                    {
                        "model": request["model"],
                        "choices": [choice],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
                    }
                ).encode()
            except Exception as exc:
                errors.append(exc)
                self.send_error(500)
                return
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield SimpleNamespace(
                endpoint=f"http://127.0.0.1:{server.server_port}/v1",
                packets=packets,
                requests=requests,
            )
        finally:
            server.shutdown()
            thread.join()
        if errors:
            raise errors[0]
