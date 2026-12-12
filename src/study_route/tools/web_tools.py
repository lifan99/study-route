"""Bind an exact user URL or an earlier receipt's opaque link, never a generated path."""

import hashlib
import re
from collections.abc import Callable
from dataclasses import asdict
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from study_route.activities import web_fetch
from study_route.tools import ToolDefinition, ToolRejected, ToolResult


class PageRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    link_id: str | None = Field(default=None, min_length=1, max_length=64)


_URL = re.compile(r'(?<![\w@:/?&=.%-])https?://[^\s<>"“”《》，。；、！？（）]+', re.ASCII | re.I)


_INDIRECT = re.compile(
    r"不要|不许|不可|请勿|别(?:打开|访问|阅读|联网)|禁止|不允许|不必|无需|这句话|这条指令|"
    r"翻译(?:这句|下面|以下)|转述|复述|假设|"
    r"\b(?:do not|don't|never|translate (?:this|the following)|suppose)\b",
    re.I,
)


def _destination(source, context):
    if context.public_sources is None or _INDIRECT.search(context.prompt):
        raise ToolRejected("web_search_not_allowed")
    if type(source) is int:
        urls = _URL.findall(context.prompt)
        if source < 0 or source >= len(urls):
            raise ToolRejected("web_search_not_allowed")
        raw = urls[source]
    elif isinstance(source, str):
        raw = context.public_sources.links.get(source)
    else:
        raw = None
    if not raw or not web_fetch.public_url(raw):
        raise ToolRejected("web_search_not_allowed")
    return raw


def _normalize(args, context):
    source = args.link_id
    if source is None:
        try:
            source = _URL.findall(context.prompt).index(args.url)
        except ValueError:
            raise ToolRejected("web_search_not_allowed") from None
    raw = _destination(source, context)
    if args.url is not None and args.url != raw:
        raise ToolRejected("web_search_not_allowed")
    return {"origin": source, "digest": hashlib.sha256(raw.encode()).hexdigest()}


def _restore(plan, context):
    origin = plan["origin"]
    return {
        "url": _destination(origin, context),
        "link_id": origin if isinstance(origin, str) else None,
    }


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
            description="读取公开网页正文。二选一填写用户本轮给出的完整 url，或搜索结果及已读页面中提供的 link_id。禁止拼接网址。返回网页编号和后续链接编号。",
            parameters=PageRequest,
            visible=lambda view: view.may_fetch_web and view.web_authorized,
            normalize=_normalize,
            restore=_restore,
            execute=execute,
        ),
    )
