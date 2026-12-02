"""Fix proposals: Claude writes titles, meta descriptions and product facts; code validates.

The model never writes JSON-LD directly. It returns product facts, the code builds the
schema.org markup, and every fact must be found on the page. That keeps the structured
data valid and stops invented prices or SKUs from reaching search engines.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional, Protocol

from .audit import DESC_MAX, DESC_MIN, TITLE_MAX, TITLE_MIN, Issue
from .crawl import Page

DEFAULT_MODEL = "claude-haiku-5-5"
CURRENCY_SYMBOLS = {"€": "EUR", "$": "USD", "£": "GBP"}

SYSTEM_PROMPT = f"""You are a technical SEO specialist for a B2B website.
For the page you're given, propose only the fixes requested.
- title: {TITLE_MIN}-{TITLE_MAX} characters, the page's main topic first, brand last after " | ".
- meta_description: {DESC_MIN}-{DESC_MAX} characters, plain and specific, one clear benefit, no keyword stuffing, no claims that aren't on the page.
- product: copy name, SKU, price and currency EXACTLY as they appear on the page. If a fact isn't on the page, leave it out.
Write in the page's language. Always call the propose_fixes tool."""

TOOL = {
    "name": "propose_fixes",
    "description": "Proposed SEO fixes for one page, for human review.",
    "input_schema": {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "meta_description": {"type": "string"},
            "product": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "sku": {"type": "string"},
                    "price": {"type": "string", "description": "number as on the page, e.g. 1,290.00"},
                    "currency": {"type": "string", "description": "ISO 4217, e.g. EUR"},
                    "in_stock": {"type": "boolean"},
                },
                "required": ["name", "price", "currency"],
            },
            "rationale": {"type": "string", "description": "one sentence on why"},
        },
        "required": ["rationale"],
    },
}


@dataclass
class Proposal:
    id: str
    url: str
    field: str  # title | meta_description | product_jsonld
    current: Optional[str]
    proposed: str
    rationale: str
    validation_errors: list[str] = field(default_factory=list)
    status: str = "pending"  # pending | blocked | approved | rejected | published
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
    reviewed_by: Optional[str] = None
    reviewed_at: Optional[str] = None
    published_at: Optional[str] = None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


class FixWriter(Protocol):
    def suggest(self, page: Page, wanted: set[str], brand: str) -> dict[str, Any]: ...


# ---------------- validation ----------------

def _norm_price(s: str) -> Optional[str]:
    digits = re.sub(r"[^\d.,]", "", s)
    if not digits:
        return None
    if re.search(r",\d{2}$", digits):  # 1.290,00
        digits = digits.replace(".", "").replace(",", ".")
    else:
        digits = digits.replace(",", "")
    try:
        return f"{float(digits):.2f}"
    except ValueError:
        return None


def prices_on_page(text: str) -> set[str]:
    return {p for raw in re.findall(r"\d[\d.,]*\d", text) if (p := _norm_price(raw))}


def currencies_on_page(text: str) -> set[str]:
    found = {code for sym, code in CURRENCY_SYMBOLS.items() if sym in text}
    found |= set(re.findall(r"\b(EUR|USD|GBP|CHF|MXN)\b", text))
    return found


def validate_text(field_name: str, value: str) -> list[str]:
    lo, hi = (TITLE_MIN, TITLE_MAX) if field_name == "title" else (DESC_MIN, DESC_MAX)
    errors = []
    if not lo <= len(value) <= hi:
        errors.append(f"{field_name} is {len(value)} chars, needs {lo}-{hi}")
    words = [w for w in re.findall(r"[a-záéíóúñü0-9]+", value.lower()) if len(w) > 3]
    stuffed = [w for w, c in Counter(words).items() if c > 2]
    if stuffed:
        errors.append(f"repeats {', '.join(stuffed)} (keyword stuffing)")
    if re.search(r"[\w.+-]+@[\w-]+\.[\w.]+|\+?\d[\d\s-]{7,}\d", value):
        errors.append("contains an email address or phone number")
    return errors


def validate_product(product: dict[str, Any], page: Page) -> list[str]:
    errors = []
    text = page.text
    if product.get("name", "").lower() not in text.lower():
        errors.append(f"product name '{product.get('name')}' not on page")
    if product.get("sku") and product["sku"] not in text:
        errors.append(f"SKU '{product['sku']}' not on page")
    price = _norm_price(str(product.get("price", "")))
    if price is None or price not in prices_on_page(text):
        errors.append(f"price '{product.get('price')}' not on page")
    if product.get("currency") not in currencies_on_page(text):
        errors.append(f"currency '{product.get('currency')}' not shown on page")
    return errors


def product_jsonld(product: dict[str, Any], url: str) -> str:
    offer = {
        "@type": "Offer",
        "url": url,
        "price": _norm_price(str(product["price"])),
        "priceCurrency": product["currency"],
    }
    if "in_stock" in product:
        offer["availability"] = "https://schema.org/" + ("InStock" if product["in_stock"] else "OutOfStock")
    node = {"@context": "https://schema.org", "@type": "Product", "name": product["name"], "offers": offer}
    if product.get("description"):
        node["description"] = product["description"]
    if product.get("sku"):
        node["sku"] = product["sku"]
    return json.dumps(node, ensure_ascii=False)


# ---------------- proposal building ----------------

FIELD_FOR_ISSUE = {
    "title_missing": "title", "title_too_long": "title", "title_too_short": "title",
    "meta_description_missing": "meta_description", "meta_description_length": "meta_description",
    "product_schema": "product_jsonld", "jsonld_invalid": "product_jsonld",
}


def propose(writer: FixWriter, pages: dict[str, Page], issues: list[Issue], brand: str, existing: list[Proposal]) -> list[Proposal]:
    # One open proposal per page and field. Reject a blocked one to get a fresh attempt.
    open_keys = {(p.url, p.field) for p in existing if p.status in {"pending", "approved", "blocked"}}
    wanted: dict[str, set[str]] = {}
    for i in issues:
        f = FIELD_FOR_ISSUE.get(i.code)
        if i.fixable and f and (i.url, f) not in open_keys:
            wanted.setdefault(i.url, set()).add(f)

    out: list[Proposal] = []
    for url, fields in wanted.items():
        page = pages[url]
        s = writer.suggest(page, fields, brand)
        rationale = s.get("rationale", "")
        for f in sorted(fields):
            if f == "product_jsonld":
                prod = s.get("product")
                if not prod:
                    continue
                errors = validate_product(prod, page)
                proposed = product_jsonld(prod, url) if not errors else json.dumps(prod, ensure_ascii=False)
                current = json.dumps(page.jsonld, ensure_ascii=False) if page.jsonld else (page.jsonld_errors[0] if page.jsonld_errors else None)
            else:
                proposed = (s.get(f) or "").strip()
                if not proposed:
                    continue
                errors = validate_text(f, proposed)
                current = getattr(page, f)
            pid = "fix-" + hashlib.sha1(f"{url}|{f}|{proposed}".encode()).hexdigest()[:8]
            out.append(Proposal(pid, url, f, current, proposed, rationale, errors, "blocked" if errors else "pending"))
    return out


# ---------------- writers ----------------

class ClaudeWriter:
    def __init__(self, client: Any = None, model: Optional[str] = None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic(max_retries=3)
        self.client = client
        self.model = model or os.environ.get("ANTHROPIC_MODEL", DEFAULT_MODEL)

    def suggest(self, page: Page, wanted: set[str], brand: str) -> dict[str, Any]:
        asks = {"title": "a new title", "meta_description": "a new meta description", "product_jsonld": "the product facts"}
        user = (
            f"Brand: {brand}\nURL: {page.url}\nLanguage: {page.lang or 'unknown'}\n"
            f"Current title: {page.title!r}\nCurrent meta description: {page.meta_description!r}\nH1: {page.h1}\n"
            f"<page_text>\n{page.text[:4000]}\n</page_text>\n\nPropose: {', '.join(asks[w] for w in sorted(wanted))}."
        )
        res = self.client.messages.create(
            model=self.model,
            max_tokens=800,
            system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
            tools=[TOOL],
            tool_choice={"type": "tool", "name": "propose_fixes"},
            messages=[{"role": "user", "content": user}],
        )
        block = next(b for b in res.content if b.type == "tool_use")
        return dict(block.input)


class OfflineWriter:
    """Deterministic rules instead of a model, for tests, CI and demos."""

    def suggest(self, page: Page, wanted: set[str], brand: str) -> dict[str, Any]:
        out: dict[str, Any] = {"rationale": "offline rule-based suggestion"}
        topic = page.h1[0] if page.h1 else (page.title or brand)
        body = page.text
        for h in page.h1:
            body = body.replace(h, " ", 1)
        body = " ".join(body.split())
        if "title" in wanted:
            title = f"{topic} | {brand}"
            if len(title) < TITLE_MIN:
                room = TITLE_MAX - len(title) - 3
                words, extra = _first_sentence(body, 200).split(), ""
                for w in words:
                    if len(extra) + len(w) + 1 > room:
                        break
                    extra = f"{extra} {w}".strip()
                title = f"{topic} – {extra.rstrip(',.;:')} | {brand}"
            out["title"] = title
        if "meta_description" in wanted:
            out["meta_description"] = _first_sentence(body, DESC_MAX)
        if "product_jsonld" in wanted:
            sku = re.search(r"SKU:\s*([A-Z0-9-]+)", page.text)
            price = re.search(r"([€$£])\s?(\d[\d.,]*\d)", page.text)
            if price:
                out["product"] = {
                    "name": topic,
                    "price": price.group(2),
                    "currency": CURRENCY_SYMBOLS[price.group(1)],
                    **({"sku": sku.group(1)} if sku else {}),
                    "in_stock": "in stock" in page.text.lower(),
                }
        return out


def _first_sentence(text: str, limit: int) -> str:
    sentences = re.split(r"(?<=[.!?])\s+", text)
    out = ""
    for s in sentences:
        if len(out) + len(s) + 1 > limit:
            break
        out = f"{out} {s}".strip()
    return out or text[:limit].rsplit(" ", 1)[0]
