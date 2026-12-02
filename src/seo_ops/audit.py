"""Technical SEO checks. Pure functions over crawl results: fast, free, testable.
Each issue has a stable key so weekly reports can say what's new and what got fixed."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from typing import Any, Iterable, Optional

from .crawl import Page, Site

SEVERITY_WEIGHT = {"high": 10, "medium": 4, "low": 1, "info": 0}

TITLE_MIN, TITLE_MAX = 30, 60
DESC_MIN, DESC_MAX = 70, 160


@dataclass(frozen=True)
class Issue:
    code: str
    severity: str
    url: str
    detail: str
    fixable: bool = False  # can the agent propose a fix?

    @property
    def key(self) -> str:
        return f"{self.code}|{self.url}"

    def to_json(self) -> dict[str, Any]:
        return {**asdict(self), "key": self.key}


def _types(obj: Any) -> Iterable[dict[str, Any]]:
    """Walk JSON-LD (single object, list, or @graph) and yield typed nodes."""
    if isinstance(obj, list):
        for o in obj:
            yield from _types(o)
    elif isinstance(obj, dict):
        if "@type" in obj:
            yield obj
        for o in obj.get("@graph", []):
            yield from _types(o)


def is_product_page(p: Page) -> bool:
    return "/products/" in p.url or "/product/" in p.url


def product_schema_problems(p: Page) -> Optional[str]:
    products = [n for n in _types(p.jsonld) if n.get("@type") == "Product"]
    if not products:
        return "no Product structured data"
    prod = products[0]
    offers = prod.get("offers") or {}
    offers = offers[0] if isinstance(offers, list) and offers else offers
    missing = [k for k in ("name",) if not prod.get(k)] + [f"offers.{k}" for k in ("price", "priceCurrency") if not offers.get(k)]
    return f"Product structured data missing {', '.join(missing)}" if missing else None


def page_issues(p: Page, in_sitemap: bool) -> list[Issue]:
    u = p.url
    if p.status == -1:
        return [Issue("blocked_by_robots", "high", u, "listed in sitemap but disallowed in robots.txt")]
    if p.status != 200:
        return [Issue("http_error", "high", u, f"HTTP {p.status or 'unreachable'}")]

    out: list[Issue] = []
    if in_sitemap and p.noindex:
        out.append(Issue("noindex_in_sitemap", "high", u, f"robots meta '{p.robots}' but the page is in the sitemap"))

    if not p.title:
        out.append(Issue("title_missing", "high", u, "no <title>", fixable=True))
    elif len(p.title) > TITLE_MAX:
        out.append(Issue("title_too_long", "low", u, f"{len(p.title)} chars (max {TITLE_MAX})", fixable=True))
    elif len(p.title) < TITLE_MIN:
        out.append(Issue("title_too_short", "low", u, f"{len(p.title)} chars (min {TITLE_MIN})", fixable=True))

    if not p.meta_description:
        out.append(Issue("meta_description_missing", "medium", u, "no meta description", fixable=True))
    elif not DESC_MIN <= len(p.meta_description) <= DESC_MAX:
        out.append(Issue("meta_description_length", "low", u, f"{len(p.meta_description)} chars (want {DESC_MIN}-{DESC_MAX})", fixable=True))

    if not p.h1:
        out.append(Issue("h1_missing", "medium", u, "no <h1>"))
    elif len(p.h1) > 1:
        out.append(Issue("h1_multiple", "low", u, f"{len(p.h1)} <h1> tags"))

    if not p.canonical:
        out.append(Issue("canonical_missing", "medium", u, "no rel=canonical"))
    elif in_sitemap and p.canonical.rstrip("/") != u.rstrip("/"):
        out.append(Issue("canonical_mismatch", "medium", u, f"canonical points to {p.canonical}"))

    if not p.lang:
        out.append(Issue("html_lang_missing", "low", u, "no lang attribute on <html>"))

    for err in p.jsonld_errors:
        out.append(Issue("jsonld_invalid", "high", u, err, fixable=is_product_page(p)))
    if is_product_page(p) and not p.jsonld_errors and (problem := product_schema_problems(p)):
        out.append(Issue("product_schema", "medium", u, problem, fixable=True))

    if p.images_without_alt:
        out.append(Issue("img_alt_missing", "low", u, f"{p.images_without_alt} images without alt text"))
    return out


def site_issues(site: Site) -> list[Issue]:
    out: list[Issue] = []
    in_sitemap = set(site.sitemap_urls)
    pages = [p for p in site.pages.values() if p.status == 200]
    for p in site.pages.values():
        out += page_issues(p, p.url in in_sitemap)

    for field, code in (("title", "title_duplicate"), ("meta_description", "meta_description_duplicate")):
        counts = Counter(getattr(p, field) for p in pages if getattr(p, field))
        for p in pages:
            value = getattr(p, field)
            if value and counts[value] > 1:
                out.append(Issue(code, "medium", p.url, f"same {field.replace('_', ' ')} on {counts[value]} pages"))

    # hreflang: every alternate must link back, and a set should have x-default.
    by_url = {p.url: p for p in pages}
    for p in pages:
        if not p.hreflang:
            continue
        if "x-default" not in p.hreflang:
            out.append(Issue("hreflang_no_x_default", "low", p.url, "hreflang set without x-default"))
        for lang, alt in p.hreflang.items():
            if alt.rstrip("/") == p.url.rstrip("/") or lang == "x-default":
                continue
            target = by_url.get(alt)
            if target is None:
                continue
            if not any(back.rstrip("/") == p.url.rstrip("/") for back in target.hreflang.values()):
                out.append(Issue("hreflang_not_reciprocal", "medium", alt, f"{p.url} lists this page as '{lang}', but it doesn't link back"))

    linked_from: dict[str, str] = {}
    for p in pages:
        for l in p.links:
            linked_from.setdefault(l, p.url)
    for link, status in site.link_status.items():
        if status >= 400 and link in linked_from:
            out.append(Issue("broken_internal_link", "high", linked_from[link], f"links to {link} (HTTP {status})"))

    if site.robots_txt is None:
        out.append(Issue("robots_txt_missing", "medium", site.base, "no robots.txt"))
    elif "sitemap:" not in site.robots_txt.lower():
        out.append(Issue("robots_no_sitemap", "low", site.base, "robots.txt doesn't reference the sitemap"))
    if not site.has_llms_txt:
        out.append(Issue("llms_txt_missing", "info", site.base, "no /llms.txt (optional; helps AI assistants summarize the site)"))
    return out


def score(issues: list[Issue], pages: int) -> int:
    """0-100. Weighted issues per page; easy to explain to a client."""
    penalty = sum(SEVERITY_WEIGHT[i.severity] for i in issues)
    return max(0, round(100 - penalty * 5 / max(pages, 1)))
