"""Clearly labelled rehearsal, through the same fenced chat transport.

No natural-language classifier. Show an actual search extract when one is
available. Requests, quotes and usage are simulated, not provider receipts.
"""

import json
from uuid import uuid4

import httpx


def choice(request):
    packet = json.loads(request["messages"][1]["content"])
    if packet.get("stage") == "verify":
        # Rehearsal only ever cites a single literal extract.
        result = {
            "answers_question": True,
            "checks": [
                {"claim": i, "verdict": "supported", "sources": [0]}
                for i in range(len(packet["claims"]))
            ],
        }
    else:
        tools = {x["function"]["name"] for x in request.get("tools", ())}
        passages = packet.get("passages", [])
        if "search_materials" in tools and not passages and not packet.get("searches"):
            call = {
                "id": "call_" + uuid4().hex,
                "type": "function",
                "function": {
                    "name": "search_materials",
                    "arguments": json.dumps({"query": packet["current"][:120]}, ensure_ascii=False),
                },
            }
            return {
                "finish_reason": "tool_calls",
                "message": {"role": "assistant", "content": None, "tool_calls": [call]},
            }
        result = {
            "text": "离线演练已收到问题。这里可以保留你的思路，重新进入这段讨论后继续。当前没有连接真实教学模型。",
            "citations": [],
        }
        if passages:
            hit = passages[0]
            extract = hit["text"][:240]
            result = {"text": extract, "citations": [{"passage_id": hit["id"], "quote": extract}]}
        if packet.get("review_required"):
            result["review"] = dict(
                revision=packet["revision"],
                items=[
                    dict(quote=item["quote"], status="done")
                    for item in packet["items"] or [dict(quote=packet["current"])]
                ],
                missing=[],
            )
    return {
        "finish_reason": "stop",
        "message": {"role": "assistant", "content": json.dumps(result, ensure_ascii=False)},
    }


def respond(request: httpx.Request):
    item = choice(json.loads(request.content))
    # Simulated token counts scale with the request, not with a topic or fixture.
    prompt = max(1, len(request.content) // 3)
    completion = max(1, len(json.dumps(item, ensure_ascii=False).encode()) // 3)
    return httpx.Response(
        200,
        json={
            "choices": [item],
            "usage": dict(
                prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion
            ),
        },
    )
