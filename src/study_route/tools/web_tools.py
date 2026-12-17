"""Bind an exact user URL or an earlier receipt's opaque link, never a generated path."""

import hashlib
import re
from collections.abc import Callable
from dataclasses import asdict
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from study_route.activities import chat_web, web_fetch
from study_route.agent.runtime import encode_context
from study_route.tools import ToolDefinition, ToolRejected, ToolResult
from study_route.tools.catalog import ToolFact, fields


class PageRequest(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        json_schema_extra={"oneOf": [{"required": ["url"]}, {"required": ["link_id"]}]},
    )
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    link_id: str | None = Field(default=None, min_length=1, max_length=64)


_URL = re.compile(r'(?<![\w@:/?&=.%-])https?://[^\s<>"“”《》，。；、！？（）]+', re.ASCII | re.I)


# Preserve URL positions while parsing the user's request. A quoted instruction
# or another clause cannot turn an adjacent destination into a permitted one.
_QUOTED = re.compile(r'“[^”]*”|"[^"]*"|「[^」]*」|‘[^’]*’|`[^`]*`')
_REPORTED = re.compile(
    r"(?:翻译|复述|转述|解释)(?:这句|下列|以下|这条|下面).{0,6}(?:话|指令|命令|句子)|\btranslate (?:this|the following) (?:command|sentence)\b",
    re.I,
)
_READ = re.compile(
    r"(?:(?:请你?|麻烦)?(?:帮我)?(?:打开|点开|访问|阅读|读|查阅|查看|参考|分析|翻译|总结|对照|对比|比较|核对)"
    r"(?:一下)?(?:以下|下面|这|这个|这些|两个|这两个)?(?:的)?(?:网页|链接|网址|页面|文档|内容|网站)?"
    r"|(?:please\s+)?(?:open|visit|check|read|translate|summarize|compare|review)"
    r"(?:\s+(?:this|the following|these))?(?:\s+(?:pages?|websites?|links?))?)\s*[:：]?\s*",
    re.I,
)
_LIST = re.compile(r"\x00(?:\s*(?:和|与|及|、|and|vs\.?)\s*\x00)*", re.I)


def _requested(prompt):
    if "\x00" in prompt:
        return []
    urls = _URL.findall(prompt)
    text = _URL.sub("\x00", prompt)
    text = _QUOTED.sub(lambda match: "引文" + "\x00" * match[0].count("\x00"), text)
    requested = []
    index = 0
    for sentence in re.split(r"[。！？；;\n]", text):
        # A command to translate or restate may span several subsequent lines.
        # A line break does not turn a quoted instruction into a new request.
        if _REPORTED.search(sentence):
            break
        for part in re.split(r"[，,]", sentence):
            count = part.count("\x00")
            if not count:
                continue
            part = part.strip()
            lead = _READ.match(part)
            bare = text.strip().rstrip("。!?！？") == part
            if (lead or bare) and _LIST.fullmatch(part[lead.end() if lead else 0 :]):
                requested.extend(urls[index : index + count])
            index += count
    return requested


def _destination(source, context):
    if context.public_sources is None:
        raise ToolRejected("web_search_not_allowed")
    if type(source) is int:
        urls = _requested(context.prompt)
        if source < 0 or source >= len(urls):
            raise ToolRejected("web_search_not_allowed")
        raw = urls[source]
    elif isinstance(source, str):
        raw = context.public_sources.links.get(source)
        if raw and raw in _URL.findall(context.prompt) and raw not in _requested(context.prompt):
            raise ToolRejected("web_search_not_allowed")
    else:
        raw = None
    if not raw or not web_fetch.public_url(raw):
        raise ToolRejected("web_search_not_allowed")
    return raw


def _normalize(args, context):
    if len(args.model_fields_set) != 1 or (args.url is None) == (args.link_id is None):
        raise ToolRejected("web_search_not_allowed")
    source = args.link_id
    if source is None:
        try:
            source = _requested(context.prompt).index(args.url)
        except ValueError:
            raise ToolRejected("web_search_not_allowed") from None
    raw = _destination(source, context)
    # Only the server fills the address for a trusted opaque link. The catalog
    # executes this validated instance, persisting only origin and digest.
    args.url = raw
    return {"origin": source, "digest": hashlib.sha256(raw.encode()).hexdigest()}


def _restore(plan, context):
    origin = plan["origin"]
    return (
        {"link_id": origin} if isinstance(origin, str) else {"url": _destination(origin, context)}
    )


def _receipt(page, slot):
    if page.status != "found":
        return {"status": page.status, "reason": page.reason, "hits": []}
    hit = {
        "type": "web",
        "kind": "page",
        "id": "page-" + slot.split(".")[1],
        "version": hashlib.sha256(page.text.encode()).hexdigest(),
        "url": page.url,
        "title": page.title,
        "date": page.date,
        "text": page.text,
        "truncated": page.truncated,
        "links": [asdict(link) for link in page.links],
    }
    return {"status": "found", "hits": [hit]}


def _observation(receipt):
    if not receipt["hits"]:
        return ToolResult(
            "external",
            receipt=receipt,
            status=receipt["status"],
            information={"reason": receipt.get("reason", "unavailable")},
        )
    hit = receipt["hits"][0]
    data = {k: hit[k] for k in ("kind", "id", "title", "date", "text", "truncated")}
    data["host"] = urlsplit(hit["url"]).hostname
    data["links"] = [
        {"id": link["id"], "title": link["title"], "host": urlsplit(link["url"]).hostname}
        for link in hit["links"]
    ]
    return ToolResult(
        "external", receipt=receipt, status="found", refs=(hit["id"],), information=data
    )


def summary_fact(bound, result):
    receipt = result.receipt or {}
    if receipt.get("status") != "found":
        return ToolFact("web_summary", receipt.get("status", "unavailable"), (), {}, False)
    hits = chat_web.checked_hits(receipt, bound.slot, "summary")
    if not hits:
        return ToolFact("web_summary", "invalid", (), {}, False)
    shown = []
    for hit in hits:
        item = chat_web.model_hit(hit)
        if len(encode_context([*shown, item])) > 3800:
            break
        shown.append(item)
    return ToolFact(
        "web_summary",
        "found",
        tuple(h["id"] for h in shown),
        {"hits": shown},
        len(shown) == len(hits),
    )


def _page_fact(bound, result):
    receipt = result.receipt or {}
    if receipt.get("status") != "found":
        return ToolFact(
            "web_page",
            receipt.get("status", "unavailable"),
            (),
            fields(result.information or {}, "reason"),
            False,
        )
    if len(chat_web.checked_hits(receipt, bound.slot, "page")) != 1:
        return ToolFact("web_page", "invalid", (), {}, False)
    shown = _observation(receipt)
    data = shown.information
    if len(encode_context(data)) > 8700:
        data["truncated"] = True
        while data["links"] and len(encode_context(data)) > 8700:
            data["links"].pop()
        while data["text"] and len(encode_context(data)) > 8700:
            data["text"] = data["text"][: len(data["text"]) // 2]
    return ToolFact("web_page", "found", shown.refs, data, not data["truncated"])


def definitions(
    reader: Callable[[str], web_fetch.Page] | None = None,
    *,
    transport: web_fetch.PublicTransport | None = None,
) -> tuple[ToolDefinition, ...]:
    connection = transport or web_fetch.PublicTransport()

    def execute(bound, execution):
        if bound.authorized is None:
            return _observation({"status": "revoked", "hits": []})

        def invoke():
            url = bound.arguments["url"]
            page = (
                reader(url)
                if reader
                else web_fetch.fetch_public(
                    url,
                    transport=connection,
                    allowed=lambda: execution.allows_external(bound.authorized),
                )
            )
            return _receipt(page, bound.slot)

        return _observation(
            execution.external(bound.slot, authorized=bound.authorized, invoke=invoke)
        )

    return (
        ToolDefinition(
            name="web_fetch",
            version="1.0.0",
            channel="external",
            description="读取公开网页正文。只填一项。url 用用户本轮要求读取的完整网址，link_id 用摘要 data.hits[].id 或正文 data.links[].id。禁止拼接网址。",
            parameters=PageRequest,
            visible=lambda view: view.may_fetch_web and view.web_authorized,
            normalize=_normalize,
            restore=_restore,
            execute=execute,
            project=_page_fact,
            produces_evidence=True,
        ),
    )
