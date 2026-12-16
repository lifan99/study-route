"""Read a bounded public document without proxies, credentials, cookies or scripts."""

import http.client
import ipaddress
import re
import socket
import ssl
import time
from collections.abc import Callable
from contextlib import ExitStack, closing, suppress
from dataclasses import dataclass
from html.parser import HTMLParser
from queue import Empty, Queue
from threading import BoundedSemaphore, Thread, Timer
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlsplit

from .chat_web import link_id, safe_url

TIMEOUT = 10.0
MAX_BYTES = 2 * 1024 * 1024
MAX_TEXT = 6000
MAX_LINKS = 12
_READERS = BoundedSemaphore(8)
_REDIRECTS = {301, 302, 303, 307, 308}
_SECRET = re.compile(
    r"(?:^|[/;?&=.#_-])(?:api[_-]?key|access[_-]?token|auth(?:orization)?|password|"
    r"token|secret|session(?:id)?|bearer|signature|sk[-_]\w{8,})(?:$|[/;?&=.#_-])",
    re.I,
)


@dataclass(frozen=True)
class Link:
    id: str
    title: str
    url: str


@dataclass(frozen=True)
class Page:
    status: str
    reason: str = ""
    url: str = ""
    title: str = ""
    date: str = ""
    text: str = ""
    links: tuple[Link, ...] = ()
    truncated: bool = False


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str]
    body: bytes


def _public_address(value: str) -> bool:
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address):
        # Exclude scoped, mapped and transition addresses even on Python builds
        # where a public-looking prefix masks a translated private destination.
        if (
            address.scope_id
            or address.ipv4_mapped
            or address.sixtofour
            or address.teredo
            or address not in ipaddress.ip_network("2000::/3")
            or address.is_site_local
        ):
            return False
    # Python's special-purpose ranges differ across supported releases.
    if address in ipaddress.ip_network("3fff::/20") or address in ipaddress.ip_network(
        "192.88.99.0/24"
    ):
        return False
    return address.is_global and not address.is_multicast and not address.is_reserved


def public_url(raw: str) -> str | None:
    """Allow a small set of document parameters. Never clean a secret by truncating its URL."""
    if not safe_url(raw) or not raw.isascii():
        return None
    parts = urlsplit(raw)
    host = parts.hostname
    if "%" in host or parts.port not in (None, 80, 443):
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not _public_address(host):
            return None
    # Prevent header/control injection, opaque credentials and nested URL parameters.
    decoded = unquote(raw)
    if (
        unquote(decoded) != decoded
        or _SECRET.search(decoded)
        or re.search(r"[\x00-\x1f\x7f\\@]", decoded)
        or re.search(r"(?:^|/)[A-Za-z0-9_-]{48,}(?:$|[/?#])", decoded)
    ):
        return None
    if parts.query:
        try:
            pairs = parse_qsl(
                parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=6
            )
        except ValueError:
            return None
        for key, value in pairs:
            if key not in {"id", "page", "lang", "locale", "version", "v"} or not re.fullmatch(
                r"[a-zA-Z0-9_.-]{1,40}", value
            ):
                return None
    return parts._replace(fragment="").geturl()


def _join(base: str, target: str) -> str | None:
    if not target or target.startswith("#") or any(c.isspace() or ord(c) < 32 for c in target):
        return None
    try:
        return public_url(urljoin(base, target))
    except ValueError:
        return None


def _remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


class _Revoked(Exception):
    pass


def _check(allowed, deadline):
    _remaining(deadline)
    if not allowed():
        raise _Revoked
    return _remaining(deadline)


def _interrupt(conn):
    # close() alone does not wake HTTPResponse's buffered socket.makefile().
    with suppress(OSError):
        conn.shutdown(socket.SHUT_RDWR)


class PublicTransport:
    """The HTTP parser has no client state. Only the already checked IP reaches connect."""

    def resolve(self, host, port):
        rows = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        return tuple(dict.fromkeys(row[4][0] for row in rows))

    def send(self, url, address, *, deadline, allowed) -> Response:
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
        ip = ipaddress.ip_address(address)
        family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        with ExitStack() as stack:
            conn = stack.enter_context(closing(socket.socket(family, socket.SOCK_STREAM)))
            conn.settimeout(_check(allowed, deadline))
            conn.connect((str(ip), port))
            peer, peer_port = conn.getpeername()[:2]
            if ipaddress.ip_address(peer) != ip or peer_port != port:
                raise ValueError("peer")
            if parts.scheme == "https":
                tls = ssl.create_default_context()
                conn.settimeout(_check(allowed, deadline))
                conn = stack.enter_context(
                    closing(tls.wrap_socket(conn, server_hostname=parts.hostname))
                )
            path = quote(parts.path or "/", safe="/%:;!$&'()*+,=-._~")
            if parts.query:
                path += "?" + parts.query
            request = (
                f"GET {path} HTTP/1.1\r\nHost: {parts.netloc}\r\n"
                "Accept: text/html, text/plain\r\nAccept-Encoding: identity\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            conn.settimeout(_check(allowed, deadline))
            # HTTPResponse.begin() can consume arbitrarily slow headers even with
            # a per-read socket timeout. Interrupt this exact connection at expiry.
            timer = Timer(_remaining(deadline), _interrupt, args=(conn,))
            timer.daemon = True
            timer.start()
            stack.callback(timer.cancel)
            conn.sendall(request)
            response = stack.enter_context(closing(http.client.HTTPResponse(conn)))
            response.begin()
            headers = {key.lower(): value for key, value in response.getheaders()}
            body = bytearray()
            if response.status == 200:
                if response.length and response.length > MAX_BYTES:
                    raise ValueError("size")
                while len(body) <= MAX_BYTES:
                    conn.settimeout(_remaining(deadline))
                    data = response.read1(min(65536, MAX_BYTES + 1 - len(body)))
                    if not data:
                        if response.length:
                            raise ValueError("incomplete")
                        break
                    body.extend(data)
            return Response(response.status, headers, bytes(body))


def _plain(value):
    return " ".join(value.split())


class _Document(HTMLParser):
    """Ignore inert content, hidden nodes and actions. Extract only bounded text and links."""

    _skip = {"script", "style", "template", "noscript", "svg", "iframe", "object", "canvas"}
    _void = {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }

    def __init__(self, url):
        super().__init__()
        self.url = url
        self.title = self.text = self.date = ""
        self.in_title = False
        self.hidden = []
        self.links = {}
        self.href = None
        self.label = ""

    def handle_starttag(self, tag, attrs):
        info = dict(attrs)
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.append(tag)
            return
        if tag == "meta" and (info.get("name") or info.get("property")) in (
            "date",
            "article:published_time",
            "datePublished",
        ):
            self.date = (info.get("content") or "")[:80]
        if tag in self._void:
            return
        style = re.sub(r"\s", "", info.get("style") or "").lower()
        if (
            tag in self._skip
            or "hidden" in info
            or info.get("aria-hidden") == "true"
            or "display:none" in style
            or "visibility:hidden" in style
        ):
            self.hidden.append(tag)
        elif tag == "title":
            self.in_title = True
        elif tag == "a" and len(self.links) < MAX_LINKS:
            self.href = _join(self.url, info.get("href"))
            self.label = ""

    def handle_endtag(self, tag):
        if self.hidden:
            if self.hidden[-1] == tag:
                self.hidden.pop()
        elif tag == "title":
            self.in_title = False
        elif tag == "a" and self.href:
            token = link_id(self.href)
            self.links[token] = Link(
                token, self.label.strip() or urlsplit(self.href).hostname, self.href
            )
            self.href = None

    def handle_data(self, data):
        if self.hidden or not (part := _plain(data)):
            return
        if self.in_title:
            self.title = (self.title + " " + part).strip()[:240]
            return
        if len(self.text) <= MAX_TEXT:
            self.text = (self.text + " " + part).strip()[: MAX_TEXT + 1]
        if self.href:
            self.label = (self.label + " " + part).strip()[:100]


def _document(url, response):
    headers = response.headers
    if (
        len(response.body) > MAX_BYTES
        or headers.get("content-encoding", "identity").lower() != "identity"
    ):
        return Page("unavailable", "size_or_encoding")
    content = headers.get("content-type", "").partition(";")[0].strip().lower()
    if content not in {"text/html", "text/plain"}:
        return Page("unavailable", "unsupported_type")
    # Never produce quotations from undecodable data or execute arbitrary codecs.
    charset = re.search(r"charset\s*=\s*[\"']?([\w.-]+)", headers["content-type"], re.I)
    codec = charset.group(1).lower() if charset else "utf-8"
    if codec not in {
        "utf-8",
        "utf8",
        "us-ascii",
        "gbk",
        "gb2312",
        "gb18030",
        "iso-8859-1",
        "windows-1252",
    }:
        return Page("unavailable", "unsupported_charset")
    body = response.body.decode("utf-8-sig" if codec in ("utf-8", "utf8") else codec)
    if "\x00" in body:
        return Page("unavailable", "invalid_text")
    doc = _Document(url)
    if content == "text/html":
        try:
            doc.feed(body)
            doc.close()
        except AssertionError:  # HTMLParser rejects malformed declarations.
            return Page("unavailable", "invalid_html")
    else:
        doc.text = body.strip()
    if not doc.text:
        return Page("unavailable", "empty")
    return Page(
        "found",
        url=url,
        title=doc.title or urlsplit(url).hostname,
        date=doc.date or headers.get("last-modified", "")[:80],
        text=doc.text[:MAX_TEXT],
        links=tuple(doc.links.values()),
        truncated=len(doc.text) > MAX_TEXT,
    )


def _fetch(url, transport, allowed, deadline):
    target = public_url(url)
    for _ in range(4):
        if not target:
            return Page("unavailable", "blocked")
        parts = urlsplit(target)
        _check(allowed, deadline)
        addresses = transport.resolve(
            parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
        )
        if not addresses or not all(_public_address(ip) for ip in addresses):
            return Page("unavailable", "blocked")
        _check(allowed, deadline)
        response = transport.send(target, addresses[0], deadline=deadline, allowed=allowed)
        _check(allowed, deadline)
        if response.status in _REDIRECTS:
            target = _join(target, response.headers.get("location"))
            continue
        if response.status != 200:
            return Page("unavailable", "http_status")
        return _document(target, response)
    return Page("unavailable", "redirect_limit")


def fetch_public(url: str, *, transport: PublicTransport, allowed: Callable[[], bool]) -> Page:
    """Bound wall time including DNS, slow streams and all redirects under one deadline."""
    deadline = time.monotonic() + TIMEOUT
    result = Queue(maxsize=1)
    slots = _READERS
    if not slots.acquire(blocking=False):
        return Page("unavailable", "busy")

    def run():
        try:
            page = _fetch(url, transport, allowed, deadline)
        except _Revoked:
            page = Page("revoked")
        except TimeoutError:
            page = Page("unavailable", "timeout")
        except (OSError, ValueError, http.client.HTTPException):
            reason = "timeout" if time.monotonic() >= deadline else "network_or_response"
            page = Page("unavailable", reason)
        except Exception as exc:
            result.put(exc)
            return
        finally:
            slots.release()
        result.put(page)

    # getaddrinfo has no native timeout. Bound outstanding workers and recheck the
    # deadline before every send, even if a stalled resolver returns much later.
    try:
        Thread(target=run, daemon=True).start()
    except RuntimeError:
        slots.release()
        return Page("unavailable", "busy")
    try:
        page = result.get(timeout=_remaining(deadline))
    except (Empty, TimeoutError):
        return Page("unavailable", "timeout")
    if isinstance(page, Exception):
        raise page
    return page
