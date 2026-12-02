import json

import pytest

from seo_ops.audit import score, site_issues
from seo_ops.cli import State, cmd_audit, cmd_propose, cmd_publish, cmd_review
from seo_ops.crawl import crawl, parse_page
from seo_ops.demo import sample_servers
from seo_ops.fixes import OfflineWriter, product_jsonld, propose, validate_product, validate_text
from seo_ops.wordpress import WordPress


@pytest.fixture(scope="module")
def servers():
    with sample_servers() as s:
        yield s


@pytest.fixture(scope="module")
def site(servers):
    return crawl(servers["base"])


def codes(issues, path=None):
    return {i.code for i in issues if path is None or i.url.endswith(path)}


# ---------- crawl ----------

def test_crawl_reads_sitemap_and_page_signals(site):
    assert len(site.pages) == 6
    router = next(p for u, p in site.pages.items() if u.endswith("/router-x200/"))
    assert router.title == "Router X200" and router.meta_description is None
    assert router.images_without_alt == 2 and router.lang == "en"
    assert "€649.00" in router.text
    home = next(p for u, p in site.pages.items() if u.endswith("/en/"))
    assert set(home.hreflang) == {"en", "es", "x-default"}
    assert home.jsonld[0]["@type"] == "Organization"


def test_invalid_jsonld_is_reported_not_crashed():
    p = parse_page("http://x/p", 200, '<script type="application/ld+json">{"a": 1,}</script>')
    assert p.jsonld == [] and p.jsonld_errors and "invalid JSON-LD" in p.jsonld_errors[0]


def test_script_contents_are_not_page_text():
    p = parse_page("http://x/p", 200, "<p>Hello</p><script>var secret = 1;</script><style>p{}</style><p>World</p>")
    assert p.text == "Hello World"


# ---------- audit ----------

def test_audit_finds_the_seeded_problems(site):
    issues = site_issues(site)
    assert {"meta_description_missing", "title_too_short", "product_schema", "img_alt_missing"} <= codes(issues, "/router-x200/")
    assert "jsonld_invalid" in codes(issues, "/switch-s48/")
    assert {"title_too_long", "h1_multiple", "meta_description_length", "broken_internal_link"} <= codes(issues, "/about/")
    assert "noindex_in_sitemap" in codes(issues, "/contact/")
    assert "hreflang_not_reciprocal" in codes(issues, "/es/")
    assert "llms_txt_missing" in codes(issues)
    assert "hreflang_no_x_default" not in codes(issues, "/en/")


def test_issue_keys_are_stable_for_diffs(site):
    assert [i.key for i in site_issues(site)] == [i.key for i in site_issues(site)]


def test_score_is_bounded():
    assert score([], 10) == 100


# ---------- fixes ----------

def test_text_validation():
    assert validate_text("title", "Router X200 – dual-WAN business router | NetCore Systems") == []
    assert "chars" in validate_text("title", "Router")[0]
    assert any("stuffing" in e for e in validate_text("meta_description", "router router router best router for business networks in Europe and beyond, great value"))
    assert any("email" in e for e in validate_text("title", "Contact us at sales@netcore.example | NetCore"))


def test_product_facts_must_be_on_the_page(site):
    router = next(p for u, p in site.pages.items() if u.endswith("/router-x200/"))
    good = {"name": "Router X200", "sku": "NC-X200-EU", "price": "649.00", "currency": "EUR"}
    assert validate_product(good, router) == []
    assert validate_product({**good, "price": "599.00"}, router) == ["price '599.00' not on page"]
    assert validate_product({**good, "sku": "NC-X999"}, router) == ["SKU 'NC-X999' not on page"]
    assert validate_product({**good, "currency": "USD"}, router) == ["currency 'USD' not shown on page"]


def test_european_price_format_is_understood(site):
    switch = next(p for u, p in site.pages.items() if u.endswith("/switch-s48/"))
    assert validate_product({"name": "Switch S48", "price": "1.290,00", "currency": "EUR"}, switch) == []


def test_jsonld_is_built_by_code_and_valid():
    data = json.loads(product_jsonld({"name": "Switch S48", "price": "1,290.00", "currency": "EUR", "sku": "NC-S48-POE", "in_stock": True}, "http://x/p"))
    assert data["@type"] == "Product" and data["offers"]["price"] == "1290.00"
    assert data["offers"]["availability"] == "https://schema.org/InStock"


def test_model_suggestions_that_fail_validation_are_blocked(site):
    class Liar:
        def suggest(self, page, wanted, brand):
            return {"rationale": "x", "title": "Best Router Best Router Best Router Cheap",
                    "product": {"name": "Router X200", "price": "99.00", "currency": "EUR"}}

    router_url = next(u for u in site.pages if u.endswith("/router-x200/"))
    issues = [i for i in site_issues(site) if i.url == router_url]
    out = propose(Liar(), site.pages, issues, "NetCore Systems", [])
    assert {p.field: p.status for p in out} == {"title": "blocked", "product_jsonld": "blocked"}


def test_open_proposals_are_not_duplicated(site):
    issues = site_issues(site)
    first = propose(OfflineWriter(), site.pages, issues, "NetCore Systems", [])
    assert propose(OfflineWriter(), site.pages, issues, "NetCore Systems", first) == []


# ---------- wordpress ----------

def test_refuses_credentials_over_plain_http():
    with pytest.raises(ValueError):
        WordPress("http://example.com/wp-json/wp/v2", "u", "app pass")


# ---------- end to end ----------

def test_full_loop_needs_approval_and_improves_the_score(servers, tmp_path, monkeypatch):
    monkeypatch.setenv("WP_USER", "seo-bot")
    monkeypatch.setenv("WP_APP_PASSWORD", "abcd efgh ijkl mnop")
    state = State(tmp_path)

    cmd_audit(state, servers["base"])
    before = state.read("snapshot.json", None)["score"]
    proposals = cmd_propose(state, offline=True, brand="NetCore Systems")
    assert proposals and all(p.status in {"pending", "blocked"} for p in proposals)

    # Nothing is published without approval.
    dry = cmd_publish(state, servers["wp_api"], apply=False)
    assert dry["requests"] == [] and servers["writes"] == []

    for p in state.proposals():
        if p.status == "pending":
            cmd_review(state, p.id, "approve", "Iñaki")
    dry = cmd_publish(state, servers["wp_api"], apply=False)
    assert dry["dry_run"] and dry["requests"] and servers["writes"] == []

    res = cmd_publish(state, servers["wp_api"], apply=True)
    assert all(r["ok"] for r in res["results"])
    assert all(set(w["meta"]) <= {"_yoast_wpseo_title", "_yoast_wpseo_metadesc", "_seo_ops_jsonld"} for w in servers["writes"])
    assert all(p.status in {"published", "blocked"} for p in state.proposals())

    md = cmd_audit(state, servers["base"])
    after = state.read("snapshot.json", None)["score"]
    assert after > before
    assert "Fixed since last run" in md and "~~product_schema~~" in md

    log = [json.loads(l) for l in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert {e["action"] for e in log} == {"approve", "publish"}
    assert all(e["by"] == "Iñaki" for e in log if e["action"] == "approve")


def test_review_requires_a_name(tmp_path):
    with pytest.raises(SystemExit):
        cmd_review(State(tmp_path), "fix-1", "approve", "  ")


def test_blocked_proposals_cannot_be_approved_only_rejected(servers, tmp_path):
    state = State(tmp_path)
    cmd_audit(state, servers["base"])
    cmd_propose(state, offline=True, brand="NetCore Systems")
    blocked = next(p for p in state.proposals() if p.status == "blocked")
    with pytest.raises(SystemExit):
        cmd_review(state, blocked.id, "approve", "Iñaki")
    assert cmd_review(state, blocked.id, "reject", "Iñaki").status == "rejected"
