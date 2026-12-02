"""Fetch the sitemap and its pages, and pull out what technical SEO cares about.

Standard library only (urllib + html.parser) so it runs anywhere, including inside
an n8n "Execute Command" node or a cron job on the web server.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

USER_AGENT = "seo-ops-agent/0.1 (+technical SEO audit)"


@dataclass
class Page:
    url: str
    status: int
    lang: Optional[str] = None
    title: Optional[str] = None
    meta_description: Optional[str] = None
    robots: Optional[str] = None
    canonical: Optional[str] = None
    h1: list[str] = field(default_factory=list)
    hreflang: dict[str, str] = field(default_factory=dict)
    jsonld: list[Any] = field(default_factory=list)
    jsonld_errors: list[str] = field(default_factory=list)
    images_without_alt: int = 0
    links: list[str] = field(default_factory=list)
    text: str = ""

    @property
    def noindex(self) -> bool:
        return bool(self.robots and "noindex" in self.robots.lower())


@dataclass
class Site:
    base: str
    sitemap_urls: list[str]
    pages: dict[str, Page]
    link_status: dict[str, int]
    robots_txt: Optional[str]
    has_llms_txt: bool


class _Parser(HTMLParser):
    def __init__(self, page: Page):
        super().__init__(convert_charrefs=True)
        self.p = page
        self._in: Optional[str] = None
        self._buf: list[str] = []
        self._text: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "html":
            self.p.lang = a.get("lang") or None
        elif tag == "meta":
            name = a.get("name", "").lower()
            if name == "description":
                self.p.meta_description = a.get("content", "").strip()
            elif name == "robots":
                self.p.robots = a.get("content", "")
        elif tag == "link":
            rel = a.get("rel", "").lower()
            if rel == "canonical":
                self.p.canonical = urljoin(self.p.url, a.get("href", ""))
            elif rel == "alternate" and a.get("hreflang"):
                self.p.hreflang[a["hreflang"].lower()] = urljoin(self.p.url, a.get("href", ""))
        elif tag == "img" and not a.get("alt", "").strip():
            self.p.images_without_alt += 1
        elif tag == "a" and a.get("href"):
            self.p.links.append(urljoin(self.p.url, a["href"]).split("#")[0])
        elif tag in {"title", "h1"} or (tag == "script" and a.get("type") == "application/ld+json"):
            self._in, self._buf = ("jsonld" if tag == "script" else tag), []
        if tag in {"script", "style"} and self._in != "jsonld":
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self._in != "jsonld":
            self._skip = max(0, self._skip - 1)
        if self._in and tag in {"title", "h1", "script"}:
            text = "".join(self._buf).strip()
            if self._in == "title":
                self.p.title = re.sub(r"\s+", " ", text)
            elif self._in == "h1":
                self.p.h1.append(re.sub(r"\s+", " ", text))
            else:
                try:
                    self.p.jsonld.append(json.loads(text))
                except json.JSONDecodeError as e:
                    self.p.jsonld_errors.append(f"invalid JSON-LD: {e.msg} at char {e.pos}")
            self._in = None

    def handle_data(self, data: str) -> None:
        if self._in:
            self._buf.append(data)
        if not self._skip and self._in != "jsonld" and self._in != "title":
            self._text.append(data)

    def close(self) -> None:
        super().close()
        self.p.text = re.sub(r"\s+", " ", " ".join(self._text)).strip()


def fetch(url: str, timeout: float = 10.0) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except (urllib.error.URLError, TimeoutError):
        return 0, ""


def parse_page(url: str, status: int, html: str) -> Page:
    page = Page(url=url, status=status)
    if html:
        parser = _Parser(page)
        parser.feed(html)
        parser.close()
    return page


def parse_sitemap(xml: str) -> list[str]:
    root = ET.fromstring(xml)
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    return [loc.text.strip() for loc in root.findall(".//s:loc", ns) if loc.text]


def crawl(base: str, max_pages: int = 500, check_links: int = 200) -> Site:
    base = base.rstrip("/") + "/"
    robots_status, robots_txt = fetch(urljoin(base, "/robots.txt"))
    rp = urllib.robotparser.RobotFileParser()
    rp.parse((robots_txt or "").splitlines())

    sitemap_url = next((l.split(":", 1)[1].strip() for l in (robots_txt or "").splitlines() if l.lower().startswith("sitemap:")),
                       urljoin(base, "/sitemap.xml"))
    status, xml = fetch(sitemap_url)
    urls = parse_sitemap(xml) if status == 200 and xml else [base]

    pages: dict[str, Page] = {}
    for url in urls[:max_pages]:
        if not rp.can_fetch(USER_AGENT, url):
            pages[url] = Page(url=url, status=-1)  # blocked by robots.txt
            continue
        code, html = fetch(url)
        pages[url] = parse_page(url, code, html)

    host = urlparse(base).netloc
    link_status: dict[str, int] = {u: p.status for u, p in pages.items()}
    internal = sorted({l for p in pages.values() for l in p.links if urlparse(l).netloc == host} - set(link_status))
    for link in internal[:check_links]:
        link_status[link] = fetch(link)[0]

    llms_status, _ = fetch(urljoin(base, "/llms.txt"))
    return Site(base, urls, pages, link_status, robots_txt if robots_status == 200 else None, llms_status == 200)
