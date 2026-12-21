"""Bind ordinary-chat search to permitted public topics and receipt-backed evidence."""

import hashlib
import ipaddress
import json
import re
import sqlite3
import unicodedata
from contextlib import closing
from urllib.parse import parse_qsl, urlsplit

import httpx

from study_route.materials.quotes import original_quote
from study_route.runtime import interactions, ledger
from study_route.runtime.gateway import Failure
from study_route.tools.catalog import PublicSources

from . import chat_settings, research
from .chat_support import claims_absence, single_request

STEP = "external.1"
_MORE_THAN_PUBLIC = re.compile(
    r"https?://|www\.|[\w.+-]+@[\w.-]+|\b\d{6,}\b|"
    r"\b(?:api[ _-]?key|access[ _-]?token|authorization|password|passport|secret|"
    r"private|confidential|bearer)\b|"
    r"密码|口令|密钥|令牌|身份证|护照|手机号|银行卡|私有|隐私|机密|保密|内部资料|"
    r"\b(?:sk|pk|ghp|gho|AKIA)[_-][\w-]{8,}|"
    r"\\|(?:^|\s)(?:~|\.\.|/)[/\w.-]|[<>={}`]",
    re.IGNORECASE,
)
_LETTER = re.compile(r"[^\W\d_]")
_MODEL_LINK = re.compile(r"https?://|www\.|(?:javascript|data):|\[[^\]]*\]\s*\(", re.IGNORECASE)
_QUERY_PUNCTUATION = frozenset(" .-+，、·()（）#")


def route(provider: research.Provider | None) -> str | None:
    if provider is None:
        return None
    # Production always uses the validated operator configuration; the callable
    # branch is for trusted in-process injection and requires no network probe.
    if isinstance(provider, (research.Searxng, research.DeepSeekSearch)):
        return provider.route_id
    identity = f"{type(provider).__module__}.{type(provider).__qualname__}"
    name = getattr(provider, "__qualname__", identity)
    return "injected:" + hashlib.sha256(f"{identity}:{name}".encode()).hexdigest()


def has_consent(
    db: sqlite3.Connection, pin: dict | None, provider: str | None, *, fetch: bool = False
) -> bool:
    if not pin:
        return False
    grant = chat_settings.web_grant(db, route=provider, fetch=fetch)
    return bool(
        grant.available
        and grant.revision == pin["revision"]
        and grant.mode == pin.get("mode", "summary")
        and grant.route == pin["route"]
        and (not pin.get("fetch") or grant.fetch)
    )


def phrase_span(prompt: str, query: str) -> list[int] | None:
    """Accept a small exact slice, never rewriting or exporting the whole prompt."""
    if (
        not 3 <= len(query) <= 96
        or len(query.encode("utf-8", errors="replace")) > 256
        or len(_LETTER.findall(query)) < 2
        or query == prompt.strip()
        or any(unicodedata.category(c).startswith("C") and c not in "\n\r\t" for c in prompt)
        or _MORE_THAN_PUBLIC.search(prompt)
        or not all(c.isalnum() or c in _QUERY_PUNCTUATION for c in query)
    ):
        return None
    start = prompt.find(query)
    if start < 0:
        return None
    end = start + len(query)
    # Do not accept a safe-looking ASCII substring cut out of a larger token.
    if (start and prompt[start - 1].isascii() and prompt[start - 1].isalnum()) or (
        end < len(prompt) and prompt[end].isascii() and prompt[end].isalnum()
    ):
        return None
    return [start, end]


def from_span(prompt: str, span: list[int] | None) -> str | None:
    if span is None:
        return None
    query = prompt[span[0] : span[1]]
    return query if phrase_span(prompt, query) == span else None


# Only a declared public topic, approved free text, or an earlier public result.
# The model cannot promote a private substring by putting it in a search request.
# Match the full lead. An isolated "search" can refer to a local attachment
# or be part of a quoted instruction; neither gives the provider the term.
_REQUEST = r"\s*(?:请你?|麻烦)?(?:帮我)?\s*"
_PUBLIC_LEAD = re.compile(
    _REQUEST
    + r"(?:(?:公开(?:搜索词|关键词|主题)|(?:公开|联网|上网|在网上|在官网)(?:搜(?:索|一下)?|检索|查询|查找|查))|"
    r"(?:please\s+)?(?:search (?:the web|online)(?: for)?|public topic|web search))\s*[:：]?\s*",
    re.I,
)
_DOC_LEAD = re.compile(
    _REQUEST + r"(?:查阅|查看|查找|查询|参考|核对|阅读|搜索|"
    r"(?:对照|比较|对比)(?:(?:我选的|所选的?|我的|这份)?(?:教材|资料|课本|讲义|附件)(?:和|与))?|"
    r"(?:please\s+)?(?:check|read|compare|consult))?\s*",
    re.I,
)
_PUBLIC_DOC = re.compile(
    r"^\s*(?:的)?(?:官方文档|官网|官方说明|公开文档|official docs?|documentation\b)", re.I
)
_PRIVATE = re.compile(
    r"不要(?:再)?(?:搜|查|联网|检索)|请勿|禁止|别(?:搜|查|联网)|不允许|"
    r"\b(?:do not|don't|never|token|credential|secret|password)\b",
    re.I,
)
_FILE = re.compile(r"\.(?:pdf|md|txt|csv|json|docx?|pptx?|xlsx?|png|jpe?g)(?![a-z0-9])", re.I)
_INDIRECT = re.compile(
    r"翻译|转述|改写|复述|转发|假设|这句话|这句命令|这条指令|保密|代号|凭据|账号|邮箱|学号|手机号|电话号码|身份证|"
    r"不要|请勿|禁止|不许|无需|不用|"
    r"\b(?:translate|paraphrase|rephrase|suppose|email|phone|username|login)\b",
    re.I,
)
_PRIVATE_TOPIC = re.compile(
    r"[，、]|(?:我的|我们|本地|文件名|个人|附件|资料库|教材|记忆|历史|目录|路径|另存|保存|并且)|"
    r"\b(?:my|our|file|home|filename|attachment|history|memory)\b",
    re.I,
)


# Only well-defined output instructions may follow a public topic. Validate
# each clause so that a filename or a trailing local qualifier cannot be lost.
_CITE_OUTPUT = r"(?:附上|给出|标明|列出|注明)(?:出处|来源|引用)"
_OUTPUT_CLAUSE = re.compile(
    r"(?:看看|说明|比较|总结|列出)?(?:两边|两者|二者|双方)"
    r"(?:关于[\w +.#-]{1,40})?(?:的)?(?:建议|做法|说法|观点)?(?:有)?(?:什么|哪些)?(?:差别|区别|差异|不同)|"
    rf"{_CITE_OUTPUT}|"
    r"(?:把|将)?(?:结果|比较结果|对比结果)?保存(?:到|为)(?:工作区里?的?)?"
    r"(?:文件|《[^《》，。；\n]{1,100}》)"
)


def _output_only(tail: str) -> bool:
    tail = tail.strip()
    if not tail or tail in (".", "。", "？", "?", "！", "!"):
        return True
    if tail[0] not in "，,。；;":
        return False
    clauses = re.split(r"[，,。；;]", tail[1:].rstrip("。！？!?"))
    return all(_OUTPUT_CLAUSE.fullmatch(clause.strip()) for clause in clauses)


def _declared_topic(before: str, query: str, after: str) -> bool:
    """Validate the whole request, including anything after the proposed term."""
    if _INDIRECT.search(before + query + after) or _PRIVATE_TOPIC.search(query):
        return False
    if _PUBLIC_LEAD.fullmatch(before):
        return _output_only(after)
    if not _DOC_LEAD.fullmatch(before):
        return False
    name = re.match(r"[a-zA-Z][a-zA-Z0-9.+#-]*", query)
    if not name:
        return False
    # Accept either the product name alone or the complete official-docs
    # phrase. The same trailing scope check applies to both choices.
    suffix = query[name.end() :]
    if suffix:
        return bool(_PUBLIC_DOC.fullmatch(suffix) and _output_only(after))
    doc = _PUBLIC_DOC.match(after)
    return bool(doc and _output_only(after[doc.end() :]))


_PUBLIC_QUESTION = {
    "question_id": "public_terms",
    "text": "请输入一组可以发送给公开搜索服务的关键词。请勿填写私人信息。",
    "options": [],
    "multiple": False,
    "allow_text": True,
}


def public_question():
    return dict(_PUBLIC_QUESTION)


def can_correct_search(packet: dict, sources: PublicSources | None, *, fetch: bool) -> bool:
    """Look for a visible, approved alternative. Never reuse a denied query."""
    if not sources or not packet.get("public_web"):
        return False
    results = packet["tool_results"]
    if any(row["slot"].startswith("external.") for row in results):
        # An empty search is not an invitation to try the same terms again.
        return fetch and any(
            link["id"] in sources.links
            for row in results
            if row["status"] == "found" and row["tool"] in {"search_web_summaries", "web_fetch"}
            for link in row["data"].get("hits", row["data"].get("links", ()))
        )
    return any(
        answer.get("question_id") == "public_terms"
        and (term := answer.get("text"))
        and term in sources.terms
        and public_binding(term, packet["prompt"], sources.terms) is not None
        for row in results
        if row["tool"] == "ask_user" and row["data"].get("questions") == [_PUBLIC_QUESTION]
        for answer in row["data"].get("answers", ())
    )


def link_id(url: str) -> str:
    return "link-" + hashlib.sha256(url.encode()).hexdigest()[:20]


def public_sources(execution, prior) -> PublicSources:
    """Rebuild public inputs from earlier receipts in this turn, also during recovery."""
    eligible = [
        item
        for item in prior
        if (item.channel == "external" and item.tool in {"search_web_summaries", "web_fetch"})
        or (item.tool == "ask_user" and item.arguments == {"questions": [_PUBLIC_QUESTION]})
    ]
    if not eligible:
        return PublicSources()
    sources = []
    links = {}
    with closing(execution.open_db()) as db:
        db.execute("BEGIN")
        for item in eligible:
            if item.channel == "interaction":
                response = interactions.responses(db, execution.tid).get(item.slot)
                if response and response["kind"] == "answer":
                    for answer in response["answers"]:
                        if answer["question_id"] == "public_terms" and answer.get("text"):
                            sources.append(answer["text"])
                continue
            row = ledger.call(db, execution.tid, item.slot)
            if not row or row["state"] != "completed":
                continue
            receipt = json.loads(row["checkpoint"])
            for hit in receipt.get("hits", ()):
                if (
                    hit.get("type") == "web"
                    and safe_url(hit["url"]) == hit["url"]
                    and hashlib.sha256(hit["text"].encode()).hexdigest() == hit["version"]
                ):
                    sources.extend([hit["title"], hit["text"]])
                    links[hit["id"]] = hit["url"]
                    for link in hit.get("links", ()):
                        if link["id"] == link_id(link["url"]):
                            links[link["id"]] = link["url"]
    return PublicSources(tuple(sources), links)


def public_binding(query: str, prompt: str, public: tuple[str, ...]) -> dict | None:
    if query == prompt.strip() or query != query.strip() or _FILE.search(query):
        return None
    for index, origin in enumerate((prompt, *public)):
        # A supplied public keyword or result title may itself be the whole term.
        span = phrase_span(origin + "。" if index else origin, query)
        if not span or _PRIVATE.search(origin):
            continue
        start, end = span
        before, after = origin[:start], origin[end:]
        if (
            (before and before[-1] in "_.-/@")
            or (after and after[0] in "_-/@")
            or re.match(r"^\.[a-z0-9]", after, re.I)
        ):
            continue
        if index == 0 and not _declared_topic(before, query, after):
            continue
        return {
            "origin": index,
            "web_span": span,
            "digest": hashlib.sha256(origin.encode()).hexdigest(),
        }
    return None


def public_query(query: str, prompt: str, public: tuple[str, ...]) -> str | None:
    """Reconstruct the approved term, never forward an unverified model argument."""
    binding = public_binding(query, prompt, public)
    if binding is None:
        return None
    start, end = binding["web_span"]
    return (prompt, *public)[binding["origin"]][start:end]


def safe_url(raw: str) -> str | None:
    if len(raw) > 2048 or any(
        c.isspace() or unicodedata.category(c).startswith("C") or c == "\\" for c in raw
    ):
        return None
    try:
        parsed = urlsplit(raw)
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port == 0
        ):
            return None
        host = parsed.hostname.rstrip(".").lower()
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            if (
                all(re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)", part) for part in host.split("."))
                or "." not in host
                or host.endswith((".localhost", ".local", ".internal", ".onion", ".test"))
            ):
                return None
            encoded = host.encode("idna").decode()
            if not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z0-9-]+", encoded):
                return None
    except (ValueError, UnicodeError):
        return None
    # Parameters and anchors can identify the exact cited page; do not rewrite them.
    return parsed.geturl()


def _clean(value: str, cap: int) -> str:
    return "".join(
        c for c in value[:cap] if not unicodedata.category(c).startswith("C") or c in "\r\n\t"
    ).strip()


def lookup(provider: research.Provider, query: str, *, slot: str = STEP) -> dict:
    try:
        payload = (
            provider.chat_search(query)
            if isinstance(provider, research.Searxng)
            else provider(query)
        )
    except (httpx.HTTPStatusError, ValueError):
        # A response (including a bad status, oversized body or invalid JSON) is known.
        return {"status": "unavailable", "hits": []}
    except (httpx.RequestError, OSError):
        raise Failure("external_result_unknown") from None
    if not isinstance(payload, list):
        return {"status": "unavailable", "hits": []}
    prefix = "web" if slot == STEP else "web-" + slot.split(".")[1]
    hits = []
    seen = set()
    for row in payload[:50]:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(key), str) for key in ("title", "url", "text")
        ):
            continue
        title, text, url = (
            _clean(row["title"], 240),
            _clean(row["text"], 1200),
            safe_url(row["url"]),
        )
        if not title or not text or not url:
            continue
        if any(
            key.casefold() in {"q", "query", "search"} and value.casefold() == query.casefold()
            for key, value in parse_qsl(urlsplit(url).query)
        ):
            continue
        version = hashlib.sha256(text.encode()).hexdigest()
        identity = (url, version)
        if identity in seen:
            continue
        seen.add(identity)
        hits.append(
            {
                "id": f"{prefix}-{len(hits) + 1}",
                "type": "web",
                "title": title,
                "text": text,
                "url": url,
                "version": version,
            }
        )
        if len(hits) == 5:
            break
    return {"status": "found" if hits else "empty", "hits": hits}


def model_hit(hit: dict) -> dict:
    return {key: hit[key] for key in ("id", "title", "text")} | {
        "host": urlsplit(hit["url"]).hostname
    }


def contains_model_link(text: str) -> bool:
    return bool(_MODEL_LINK.search(text))


def _valid_snapshot(hit):
    return (
        isinstance(hit, dict)
        and hit.get("type") == "web"
        and isinstance(hit.get("text"), str)
        and bool(hit["text"])
        and isinstance(hit.get("url"), str)
        and safe_url(hit["url"]) == hit["url"]
        and hashlib.sha256(hit["text"].encode()).hexdigest() == hit.get("version")
    )


def _hit_id(step, index, kind):
    number = step.split(".")[1]
    if kind == "page":
        return f"page-{number}"
    return f"web-{index}" if step == STEP else f"web-{number}-{index}"


def checked_hits(receipt, step, kind):
    """Project only receipts belonging to this slot and evidence level."""
    hits = receipt.get("hits", [])
    if not isinstance(hits, list) or any(
        not _valid_snapshot(hit)
        or hit.get("kind", "summary") != kind
        or hit.get("id") != _hit_id(step, index, kind)
        for index, hit in enumerate(hits, 1)
    ):
        return []
    return hits


def cited(citations: list[dict], hits: list[dict], *, typed=False) -> list[dict]:
    """Resolve quotes only against successful provider or page receipts."""
    if not citations:
        raise Failure("uncited_answer")
    refs = []
    by_id = {hit["id"]: hit for hit in hits}
    for citation in citations:
        hit = by_id.get(citation["web_id"])
        if not _valid_snapshot(hit):
            raise Failure("model_output_invalid")
        quote = original_quote(hit["text"], citation["quote"])
        if not quote:
            raise Failure("model_output_invalid")
        refs.append(
            {
                "provider": "web",
                **({"web_id": hit["id"], "kind": hit.get("kind", "summary")} if typed else {}),
                **(
                    {k: hit[k] for k in ("date", "truncated")}
                    if typed and hit.get("kind") == "page"
                    else {}
                ),
                "title": hit["title"],
                "url": hit["url"],
                "version": hit["version"],
                "quote": quote,
            }
        )
    return refs


def completed_hits(db: sqlite3.Connection, tid: str) -> list[dict]:
    hits = []
    rows = db.execute(
        """SELECT step,checkpoint FROM runtime_calls WHERE turn_id=?
        AND state='completed' AND checkpoint IS NOT NULL AND step GLOB 'external.*' ORDER BY rowid""",
        (tid,),
    )
    for step, raw in rows:
        receipt = json.loads(raw)
        if receipt.get("status") != "found":
            continue
        for i, hit in enumerate(receipt.get("hits", ()), 1):
            expected = _hit_id(step, i, hit.get("kind", "summary"))
            if hit.get("type") == "web" and hit.get("id") == expected:
                hits.append(hit)
    return hits


def observations(packet):
    """Only actual displayed results, never unread links or tool parameters."""
    if packet.get("web_evidence"):
        yield from packet["web_evidence"]
        return
    for item in packet.get("tool_results", ()):
        if not item["slot"].startswith("external.") or item["status"] != "found":
            continue
        data = item["data"]
        if data.get("kind") == "page":
            if data.get("text"):
                yield data
        else:
            yield from data.get("hits", ())


def _whole_snapshot(source, packet) -> bool:
    """A genuine quote may come from only a prefix of the original receipt."""
    if not packet or source.get("truncated"):
        return False
    hits = [hit for hit in observations(packet) if hit["id"] == source["web_id"]]
    return (
        len(hits) == 1
        and hits[0].get("kind", "summary") == source["kind"]
        and not hits[0].get("truncated")
        and hashlib.sha256(hits[0]["text"].encode()).hexdigest() == source["version"]
    )


def whole_page(source, packet, reviewed) -> bool:
    return (
        source["kind"] == "page"
        and _whole_snapshot(source, packet)
        and _whole_snapshot(source, reviewed)
    )


_FIGURE = r"[0-9]+(?:[:./-][0-9]+)*"
_MEASURED_FACT = re.compile(r"([^，；。0-9]+?)(?:为|是)\s*(" + _FIGURE + r")\s*的([^，；。]+)")


def _labelled_values(text: str, fact: str, prompt: str) -> bool:
    """Accept only the same subject, literal quantity and complete qualifier."""
    parts = _MEASURED_FACT.fullmatch(fact)
    if not parts:
        return False
    subject, number, qualifier = map(re.escape, parts.groups())
    label = r"([\u4e00-\u9fff]{1,8})"
    paired = re.fullmatch(
        subject
        + "的"
        + label
        + r"(?:为|是)\s*"
        + number
        + r"\s*[，,]"
        + label
        + r"(?:为|是)"
        + qualifier,
        text,
    )
    return bool(
        paired
        and paired[1] in prompt
        and paired[1] != paired[2]
        and not re.search(r"否|非|不|未|没|无|另|改|取消|禁止", paired[1] + paired[2])
    )


def _page_field_notice(prompt: str, claim: str, quote: str, *, allow_separate: bool) -> str | None:
    """Limit an explicit field gap to the complete page used for the supported fact."""

    def plain(text):
        # Quotation marks may enclose only part of the copied fact.
        return re.sub(r'[“「"]([^”」"]+)[”」"]', r"\1", text).rstrip("。.")

    fact = plain(quote)
    if not fact:
        return None
    before, found, after = plain(claim).partition(fact)
    # Some replies render a compact source value as labelled fields. Only
    # recover the source, never the paraphrase, and require every value intact.
    if not found:
        fact_part, sep, limitation = plain(claim).partition("；")
        fact_part = re.sub(r"^(?:原文|页面|正文)(?:记载|显示|写道)?[，：]", "", fact_part)
        if sep and _labelled_values(fact_part, fact, prompt):
            before, found, after = "", fact, limitation
    # A standalone gap needs a supported sibling citing this same page.
    if not found and not allow_separate:
        return None
    before = re.sub(
        r"(?:据|根据)?(?:原文|网页|页面|正文)(?:记载|写道|显示)?[，,：:]\s*$", "", before
    )
    # The gap may precede or follow the quote. Nothing else may be discarded.
    rest = [part.strip(" ，,；;") for part in (before, after) if part.strip(" ，,；;")]
    if len(rest) != 1:
        return None
    # The supported citation binds the page. Recover only the requested field
    # from the predicate, even when the subject is implicit.
    gap = re.search(
        r"(?:没有|未)(?:注明|给出|列出|提到|标明|说明|提供)([\u4e00-\u9fff]{2,16})$",
        rest[0],
    )
    if not gap:
        return None
    # An explicit subject must refer directly to this text. Never strip an
    # extra assertion, a negation or a switch to a different source.
    subject = rest[0][: gap.start()]
    if found:
        # A linking conjunction cannot itself introduce another source or claim.
        subject = re.sub(r"^(?:但是|然而|但|而|且|同时)\s*", "", subject)
    if subject and not re.fullmatch(
        r"(?:[该本这]|所(?:查阅?|读(?:取)?|见|引用|访问)的?)?"
        r"(?:(?:原文|网页|页面)(?:正文)?|正文|页)[中里]?",
        subject,
    ):
        return None
    field = gap[1]
    # A shorter form of the field label in the source may contain a value.
    body = re.sub(r"\s+", "", quote)
    if field not in prompt or any(field[i : i + 2] in body for i in range(len(field) - 1)):
        return None
    limitation = f"仅凭该页正文无法核实{field}。"
    return f"该页可读取的完整正文为「{quote}」\n{limitation}" if found else limitation


def requested_field_notice(source, packet, reviewed, claim: str) -> str | None:
    """Bind a separate limitation only to a field requested from this exact page."""
    if not re.search(r"原文|正文|本页|该页|网页", packet["current"]):
        return None
    if not claims_absence(claim) or not _complete_quote(source, packet, reviewed):
        return None
    # With no affirmative scope review, another clause or labelled value
    # could answer the question under a different name.
    if re.search(r"[，,；;。！？\n：]|(?<!\d):(?!\d)", source["quote"].rstrip("。")):
        return None
    return _page_field_notice(packet["current"], claim, source["quote"], allow_separate=True)


def _complete_quote(source, packet, reviewed) -> bool:
    return whole_page(source, packet, reviewed) and (
        hashlib.sha256(source["quote"].encode()).hexdigest() == source["version"]
    )


def single_lookup_page(sources, packet, prior) -> int | None:
    """Identify a complete, sole search result when the only output clause is attribution."""
    if [b.tool for b in prior] != ["search_web_summaries", "web_fetch"]:
        return None
    search, fetch = prior
    topic = search.arguments["query"]
    before, term, after = packet["current"].partition(topic)
    if not (
        term
        and _PUBLIC_LEAD.fullmatch(before)
        and single_request(topic)
        # Adjacent field names separated only by whitespace can still
        # request two independent facts. Allow a leading Latin name.
        and not re.search(r"[\u3400-\u9fff]\s", topic.strip())
        and re.fullmatch(rf"\s*[,，。；;]\s*{_CITE_OUTPUT}[。.!！]?\s*", after)
    ):
        return None
    hits = list(observations(packet))
    if len(hits) != 2 or hits[0]["id"] != fetch.plan_arguments.get("origin"):
        return None
    by_id = {s["web_id"]: s for s in sources}
    page = by_id.get(hits[1]["id"])
    if (
        not page
        or len(by_id) != len(sources)
        or page["kind"] != "page"
        or not _whole_snapshot(page, packet)
        or hashlib.sha256(page["quote"].encode()).hexdigest() != page["version"]
    ):
        return None
    if len(sources) > 1:
        summary = by_id.get(hits[0]["id"])
        if (
            not summary
            or summary["kind"] != "summary"
            or summary["url"] != page["url"]
            or len(sources) != 2
        ):
            return None
    return page["citation_index"]


def _scope_note(text, topic):
    """A missing-items qualifier can have a fronted object or a trailing consequence."""
    if not re.search(r"其余|其他|其它|更多", text) or re.search(_FIGURE, text):
        return False
    parts = re.split(r"[，,]", text)
    if len(parts) > 1 and parts[-1].startswith("因此无法提供完整"):
        parts.pop()
    if len(parts) == 2 and re.match(r"^(?:其余|其他|其它|更多)", parts[0]):
        # A fronted object must name a field in the actual query; do not
        # consume a separate assertion just because the next clause is negative.
        _, link, field = parts[0].rpartition("的")
        if not link or len(field) < 2 or field not in topic:
            return False
        parts = [parts[1]]
    if len(parts) != 1:
        return False
    note = re.sub(r"未在(?:所读|该|此|本)?(?:页(?:面)?|网页)(?:正文)?中?", "未", parts[0])
    return claims_absence(note)


def _lookup_narration(text, topic, summary):
    # An uncited introductory sentence may repeat the search and its summary.
    # Only discard it when both parts can be tied to this exact lookup.
    def normalized(value):
        return value.rstrip("。").replace("已有", "已")

    lead, found, result = text.partition(topic)
    # Keep the snippet bound to its own receipt. An appended observation
    # about missing detail is never a fact from the fetched page.
    main, comma, rest = result.rpartition("，")
    if comma and "摘要" in main and claims_absence(rest) and not re.search(_FIGURE, rest):
        result = main
    return bool(
        found
        and re.fullmatch(r"(?:按|根据)?(?:公开)?(?:搜索词|关键词)?[“「]?", lead)
        and re.fullmatch(
            r"[”」]?(?:检索|搜索)[，,](?:结果)?(?:页面|摘要)仅?(?:显示|写明)"
            + re.escape(normalized(summary)),
            normalized(result),
        )
    )


def lookup_quote(source, packet, prior, claims, *, levels) -> str | None:
    """Separate one page fact from search narration before asking for a verdict.

    Only consider the complete page selected by single_lookup_page. The
    reviewer still decides whether the actual quotation answers the request.
    """
    quote = source["quote"]
    fact = _MEASURED_FACT.fullmatch(quote.rstrip("。"))
    if not fact or "\n" in quote or contains_model_link(quote):
        return None
    subject, value, qualifier = fact.groups()
    hit = next(observations(packet))
    grounded = False
    topic = prior[0].arguments["query"]
    markers = {f"[{i + 1}]": kind for i, kind in levels.items()}
    for part in re.split(r"[;；\n]", "\n".join(claims)):
        # Resolve the original footnotes before discarding narration and
        # numbering the retained page. An ambiguous marker needs full review.
        text, bracket, suffix = part.strip().rstrip("。").partition("[")
        text = text.rstrip("。")
        narration = _lookup_narration(text, topic, hit["text"])
        if bracket and markers.get(bracket + suffix) != ("summary" if narration else "page"):
            return None
        if narration:
            continue
        # A sentence can begin with a search snippet and end with a page
        # statement. Do not bind the snippet's assertions to the page.
        lead, comma, rest = text.partition("，")
        if comma and hit["title"] in lead and hit["text"].rstrip("。") in lead:
            text = rest
        if _scope_note(text, topic):
            continue
        before, _, after = text.partition(value)
        # Locate the end of the grounded fact first. Only a scope note may
        # follow it, regardless of sentence segmentation by the writer.
        _, end, tail = after.partition(qualifier)
        if not end:
            return None
        tail = tail.lstrip("”」")
        if tail and (tail[0] not in "，," or not _scope_note(tail[1:], topic)):
            return None
        if (
            grounded
            or not re.search(r"只|仅|部分", before)
            or subject not in before
            or re.findall(_FIGURE, text) != [value]
            or re.search(r"取消|改为|否认|不是|并非|不再|禁止", text)
        ):
            return None
        grounded = True
    return quote if grounded else None


def scoped_page_claim(
    source, packet, reviewed, claim: str, *, allow_outline: bool
) -> tuple[str, bool] | None:
    """Return publishable page text and whether we dropped unverified wording."""
    quote = source["quote"]
    if not _complete_quote(source, packet, reviewed):
        return None
    if not claims_absence(claim):
        # A scope flag can apply to a direct quotation. It proves nothing about
        # the surrounding interpretation, even when a reviewer approved both.
        if quote not in claim:
            return None
        if claim == quote:
            return quote, False
        return f"网页正文写道「{quote}」", True
    if notice := _page_field_notice(packet["prompt"], claim, quote, allow_separate=allow_outline):
        return notice, False
    if (
        allow_outline
        and re.search(
            r"其余|其他|其它|别的|更多|另外|\b(?:other|additional|further)\b", claim, re.I
        )
        and not re.search(r"网站|全网|所有|其他页|[，,；;]|\d", claim)
    ):
        return "这段引文涵盖了该页可读取的全部正文。", False
    return None


_PENDING_FIELD = re.compile(
    r"(?P<field>[\w ]{2,40}?)(?:将|待|有待|尚待|尚未|暂未|仍未|另行)"
    r"(?:另行|稍后|正式|后续)?(?:通知|公布|发布|公示|确定|揭晓)"
)


def _pending_notice(prompt, source, prior):
    """An explicit publication status is positive evidence, not silence in a page."""
    topics = [bound.arguments["query"] for bound in prior if bound.tool == "search_web_summaries"]
    if len(topics) != 1:
        return False
    (topic,) = topics
    if topic not in prompt or not _output_only(prompt.partition(topic)[2]):
        return False
    quote = source["quote"]
    # Keep the entire statement including any date qualifier. A later update
    # or a second question prevents this narrow, deterministic resolution.
    notice = _PENDING_FIELD.fullmatch(re.split(r"[，,。；;]", quote.rstrip("。."))[-1].strip())
    if not notice or not topic.endswith(notice["field"]) or re.search(r"和|与|及|、", topic):
        return False
    subject = topic.removesuffix(notice["field"]).rstrip(" 的")
    return (
        (not subject or subject in source["title"] or subject in quote)
        and quote.count(notice["field"]) == 1
        and hashlib.sha256(quote.encode()).hexdigest() == source["version"]
    )


def only_public_lookup(packet, prior) -> bool:
    """Allow one initial public-terms confirmation, never another interaction or action."""
    results = packet["tool_results"]
    # A confirmed search phrase does not settle a separate file request.
    if len(results) != len(prior) or _FILE.search(packet["prompt"]):
        return False
    term = None
    for index, (row, bound) in enumerate(zip(results, prior, strict=True)):
        if row["slot"] != bound.slot or row["tool"] != bound.tool:
            return False
        if bound.tool == "ask_user" and index == 0:
            answers = row["data"].get("answers", ())
            if (
                row["status"] != "ok"
                or not row["complete"]
                or row["data"].get("questions") != [_PUBLIC_QUESTION]
                or len(answers) != 1
                or answers[0]["question_id"] != _PUBLIC_QUESTION["question_id"]
                or not (term := answers[0].get("text"))
            ):
                return False
        elif bound.tool == "search_web_summaries":
            if row["status"] == "found":
                if not row["complete"] or (term and bound.arguments["query"] != term):
                    return False
            elif row["status"] not in {"empty", "unavailable"}:
                return False
        elif bound.tool != "web_fetch" or row["status"] != "unavailable":
            return False
    return True


def failed_page_notice(packet, prior, *, web_id, quote) -> str | None:
    failed = any(
        bound.tool == "web_fetch"
        and bound.plan_arguments.get("origin") == web_id
        and any(
            item["slot"] == bound.slot and item["status"] == "unavailable"
            for item in packet["tool_results"]
        )
        for bound in prior
    )
    if failed and not contains_model_link(quote):
        return f"未能读取网页正文，无法核实所问信息。搜索摘要写道「{quote}」"
    return None


def summary_result(source, packet, reviewed, prior, review) -> tuple[str, str | None] | None:
    """Report only a verified announcement or a failure bound to this exact search hit."""
    if not (_whole_snapshot(source, packet) and _whole_snapshot(source, reviewed)):
        return None
    quote = source["quote"]
    if contains_model_link(quote):
        return None
    failed = failed_page_notice(packet, prior, web_id=source["web_id"], quote=quote)
    if all(
        check.verdict == "supported" and check.sources == [0] for check in review.checks
    ) and _pending_notice(packet["prompt"], source, prior):
        prefix = "未能读取网页正文。" if failed else "本次只核对了搜索摘要。"
        return prefix + f"搜索摘要写道「{quote}」", None
    if failed:
        # A failed fetch cannot contribute a number or time absent from the quote.
        figures = re.compile(r"\d+(?:[.:：/-]\d+)*")
        prose = re.sub(r"\[[\d，,、 ]+\]", "", " ".join(reviewed["claims"]))
        # A review cannot turn a failed fetch into evidence of silence on the page.
        if (
            not review.answers_question
            or any(
                check.requires_full_scope or claims_absence(reviewed["claims"][check.claim])
                for check in review.checks
            )
            or set(figures.findall(prose)) - set(figures.findall(quote))
        ):
            return failed, "missing_evidence"
    return None


def _binding(hit):
    # Include the final URL and the evidence level, not just a text hash.
    data = json.dumps(hit, sort_keys=True, separators=(",", ":")).encode()
    return "web:" + hashlib.sha256(data).hexdigest() + ":"


def input_refs(db, tid, packet, *, strict=False):
    shown = list(observations(packet))
    if not shown:
        return
    by_id = {hit["id"]: hit for hit in completed_hits(db, tid)}
    for item in shown:
        hit = by_id.get(item.get("id"))
        text = item.get("text")
        if (
            hit
            and isinstance(text, str)
            and text
            and hit["text"].startswith(text)
            and (
                not strict
                or (
                    item.get("title") == hit["title"]
                    and item.get("host") == urlsplit(hit["url"]).hostname
                    and item.get("kind", "summary") == hit.get("kind", "summary")
                )
            )
        ):
            yield _binding(hit) + str(len(text))
        elif strict:
            raise Failure("scope_changed")


def visible_hit(hit, refs):
    """Reopen at most the longest prefix actually present in a sent model packet."""
    key = _binding(hit)
    size = max((int(ref[len(key) :]) for ref in refs if ref.startswith(key)), default=0)
    if not size:
        raise Failure("model_output_invalid")
    return hit["text"][:size]


def verify_snapshot(hits, dependencies, citation):
    hit = hits.get(citation.web_id)
    if not hit or not original_quote(visible_hit(hit, dependencies), citation.quote):
        raise Failure("model_output_invalid")
    return cited([citation.model_dump()], [hit], typed=True)[0]


def matches_public(refs: list[dict], hits: list[dict]) -> bool:
    def matches(ref, hit):
        try:
            return cited([{"web_id": hit["id"], "quote": ref["quote"]}], [hit]) == [ref]
        except (Failure, KeyError):
            return False

    return all(any(matches(ref, hit) for hit in hits) for ref in refs)


def check_inputs(db, tid, refs):
    """A checkpoint is reusable only for the very same snapshot and visible prefix."""
    windows = {ref for ref in refs if ref.startswith("web:")}
    if not windows:
        return
    sizes = {_binding(hit): len(hit["text"]) for hit in completed_hits(db, tid)}
    for ref in windows:
        prefix, _, length = ref.rpartition(":")
        if not length.isdigit() or not 0 < int(length) <= sizes.get(prefix + ":", 0):
            raise Failure("scope_changed")
