"""Freeze only provider results and HTTP bytes. StudyRoute validates and parses them."""

from html import escape
from urllib.parse import urlsplit

from study_route.activities import web_fetch

from .cases import Case, Page

# A synthetic address accepted by the product's public-IP check. Never opened.
_ADDRESS = "93.184.216.34"


class _Snapshot(web_fetch.PublicTransport):
    def __init__(self, pages: tuple[Page, ...]):
        self.pages = {}
        for page in pages:
            url = web_fetch.public_url(page.url)
            if not url or url in self.pages:
                raise ValueError("invalid or duplicate web snapshot")
            self.pages[url] = page

    def resolve(self, host, port):
        return (_ADDRESS,) if any(urlsplit(u).hostname == host for u in self.pages) else ()

    def send(self, url, address, *, deadline, allowed):
        web_fetch._check(allowed, deadline)
        page = self.pages.get(url)
        if address != _ADDRESS or not page:
            return web_fetch.Response(404, {}, b"")
        headers = {"content-type": "text/html; charset=utf-8"}
        if page.redirect:
            headers["location"] = page.redirect
        html = f"<title>{escape(page.title)}</title>{page.body}"
        return web_fetch.Response(page.status, headers, html.encode())


def sources(case: Case) -> tuple[dict, web_fetch.PublicTransport]:
    pages = case.scene.pages if case.scene.web_enabled else ()
    transport = _Snapshot(pages)

    def lookup(query: str):
        return [
            dict(title=p.title, url=p.url, text=p.summary)
            for p in sorted(pages, key=lambda p: p.url)
            if query in p.queries
        ]

    return ({"web": lookup} if case.scene.web_enabled else {}), transport
