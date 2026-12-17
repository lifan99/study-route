"""Research by subquestion, with separately authorized local, web and paper evidence."""

import hashlib
import os
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from defusedxml.ElementTree import fromstring
from pydantic import BaseModel, Field

from study_route.agent.model import check_call_allowed, check_endpoint
from study_route.evidence.adjudication import checked_quotes
from study_route.materials.quotes import original_quote

from .authoring import compose
from .lessons import Reference
from .quiz import Text

Provider = Callable[[str], list[dict]]
MAX_TOPICS = 8


class Plan(BaseModel):
    task: Text
    topics: list[Text] = Field(min_length=1, max_length=MAX_TOPICS)


class Section(BaseModel):
    text: str = Field(max_length=5000)
    sources: list[Reference] = Field(max_length=8)
    gap: str = Field(max_length=400)
    conflict: str = Field(default="", max_length=1000)
    follow_up: Text | None = None
    search_query: Text | None = None


def _fetch(url, params, *, method="GET"):
    with (
        httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client,
        client.stream(
            method, url, **({"params": params} if method == "GET" else {"data": params})
        ) as response,
    ):
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > 1_500_000:
                raise ValueError("检索响应超过本轮限额")
        return bytes(body)


@dataclass(frozen=True)
class Searxng:
    base_url: str

    def __post_init__(self):
        check_endpoint(self.base_url)
        object.__setattr__(self, "base_url", self.base_url.rstrip("/"))

    @property
    def route_id(self) -> str:
        return "searxng:" + hashlib.sha256(self.base_url.encode()).hexdigest()

    def __call__(self, query: str) -> list[dict]:
        return self._search(query, method="GET")

    def chat_search(self, query: str) -> list[dict]:
        # Form POST keeps the search phrase out of request URLs/access logs.
        return self._search(query, method="POST")

    def _search(self, query: str, *, method: str) -> list[dict]:
        import json

        url, params = self.base_url + "/search", {"q": query, "format": "json"}
        payload = json.loads(
            _fetch(url, params) if method == "GET" else _fetch(url, params, method=method)
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            raise ValueError("检索响应缺少结果列表")
        return [
            {"title": r.get("title"), "url": r.get("url"), "text": r.get("content")}
            for r in payload["results"]
            if isinstance(r, dict)
        ]


def configured_sources() -> dict[str, Provider]:
    providers = {}
    if base := os.environ.get("STUDYROUTE_SEARXNG_URL"):
        providers["web"] = Searxng(base)
    if os.environ.get("STUDYROUTE_ARXIV_ENABLED") == "1":

        def papers(query):
            root = fromstring(
                _fetch(
                    "https://export.arxiv.org/api/query",
                    {"search_query": "all:" + query, "max_results": 5},
                )
            )
            ns = "{http://www.w3.org/2005/Atom}"
            return [
                {
                    "title": e.findtext(ns + "title", ""),
                    "url": e.findtext(ns + "id", "").replace(
                        "http://arxiv.org/", "https://arxiv.org/"
                    ),
                    "text": e.findtext(ns + "summary", ""),
                }
                for e in root.findall(ns + "entry")
            ]

        papers.route_id = "arxiv:api/query:v1"
        providers["papers"] = papers
    return providers


def collect(query, tools, providers, external=(), *, excerpt_limit: int = 2000):
    external = list(external)
    seen = {(p["url"], p["version"]) for p in external}

    unavailable = []
    for tool in sorted(set(tools) & providers.keys()):
        check_call_allowed()
        try:
            results = providers[tool](query)
        except (httpx.HTTPError, ValueError, KeyError, OSError, SyntaxError):
            unavailable.append(tool)
            continue
        if not isinstance(results, list):
            unavailable.append(tool)
            continue
        accepted = 0
        for row in results:
            if not isinstance(row, dict) or not all(
                isinstance(row.get(key), str) for key in ("title", "url", "text")
            ):
                continue
            title = row["title"][:250]
            excerpt = row["text"][:excerpt_limit]
            if not title.strip() or not excerpt.strip():
                continue
            try:
                address = urlsplit(row["url"])
                # urllib validates malformed or out-of-range ports only on access.
                if address.port == 0:
                    continue
            except ValueError:
                continue
            if (
                address.scheme not in ("https", "http")
                or not address.hostname
                or address.username
                or address.password
            ):
                continue
            version = hashlib.sha256(excerpt.encode()).hexdigest()
            identity = (row["url"], version)
            if identity in seen:
                continue
            seen.add(identity)
            external.append(
                {
                    "id": f"{tool}-{len(external)}",
                    "provider": tool,
                    "url": row["url"],
                    "title": title,
                    "text": excerpt,
                    "version": version,
                }
            )
            accepted += 1
            if accepted == 5:
                break
    return external, unavailable


def write_section(model, context, topic, external):
    check_call_allowed()
    return compose(
        model,
        "research_section",
        "写本节。用 conflict 单列证据冲突并引用双方原句。缺据写 gap，"
        "如能换关键词补搜则填 search_query。仅有证据支持且发现新问题时给 follow_up。",
        context | {"topic": topic, "external": external},
        Section,
    )


def retry_indices(output: dict) -> list[int]:
    return [i for i, section in enumerate(output.get("sections", [])) if section.get("unavailable")]


def read_section(model, context, topic, sources, tools, providers):
    external, unavailable = collect(topic, tools, providers)
    if unavailable and not sources and not external:
        section = Section(text="", sources=[], gap="本节来源暂时不可用")
    else:
        section = write_section(model, context, topic, external)
        query = section.search_query
        if section.gap.strip() and query and query.casefold() != topic.strip().casefold():
            extra, failed = collect(query, set(tools) - set(unavailable), providers, external)
            unavailable = sorted(set(unavailable) | set(failed))
            if len(extra) > len(external):
                external = extra
                section = write_section(model, context, topic, external)
    local = {p["id"]: p for p in sources}
    remote = {p["id"]: p for p in external}
    citations = []
    external_refs = []
    for ref in section.sources:
        if ref.passage_id in local:
            citations.extend(checked_quotes([ref.model_dump()], local))
        elif ref.passage_id in remote:
            p = remote[ref.passage_id]
            quote = original_quote(p["text"], ref.quote)
            if not quote:
                raise ValueError("研究引句与来源摘要不符")
            external_refs.append(
                {k: v for k, v in p.items() if k not in ("id", "text")} | {"quote": quote}
            )
        else:
            raise ValueError("报告引用了未授权来源")
    if not section.sources and (section.text.strip() or not section.gap.strip()):
        raise ValueError("报告小节缺少依据")
    distinct = {(p["material_id"], p["version"]) for p in citations}
    if section.conflict.strip() and len(distinct) + len({p["url"] for p in external_refs}) < 2:
        raise ValueError("报告冲突须有两份不同出处")
    labels = {"papers": "论文检索不可用", "web": "网页检索不可用"}
    result = {
        "title": topic,
        "text": section.text,
        "gap": "；".join(filter(None, [section.gap, *(labels[t] for t in unavailable)])),
        "unavailable": unavailable,
        "sources": citations,
        "external_sources": external_refs,
    }
    if section.conflict.strip():
        result["conflict"] = section.conflict
    follow_up = (
        section.follow_up
        if section.text.strip() and section.sources and not result["gap"]
        else None
    )
    return result, follow_up


def advance(model, context, output, sources, tools, providers):
    if "topics" not in output:
        plan = compose(
            model, "research_plan", "重述研究任务并分解为独立可核实的子题。", context, Plan
        )
        return "queued", plan.model_dump() | {"sections": []}
    topics = list(output["topics"])
    sections = list(output["sections"])
    retries = output.get("retry_indices", [])
    index = retries[0] if retries else len(sections)
    result, follow_up = read_section(model, context, topics[index], sources, tools, providers)
    if retries:
        previous = sections[index]
        if not result["text"].strip() and previous["text"].strip():
            # Do not discard already verified evidence when a new lookup still yields nothing.
            result = previous
        sections[index] = result
    else:
        sections.append(result)
        if (
            follow_up
            and len(topics) < MAX_TOPICS
            and follow_up.casefold() not in {topic.strip().casefold() for topic in topics}
        ):
            topics.append(follow_up)
    updated = output | {"topics": topics, "sections": sections}
    if len(retries) > 1:
        return "queued", updated | {"retry_indices": retries[1:]}
    updated.pop("retry_indices", None)
    return ("completed" if len(sections) == len(topics) else "queued"), updated
