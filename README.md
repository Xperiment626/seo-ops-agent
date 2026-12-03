# seo-ops-agent

[![ci](https://github.com/Xperiment626/seo-ops-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/Xperiment626/seo-ops-agent/actions/workflows/ci.yml)

**Interactive demo (runs in the browser, no API calls):** https://xperiment626.github.io/ai-demos/seo.html

**Weekly technical SEO for a WordPress site: audit, AI-proposed fixes, human approval, publish through the REST API, and a report that shows what changed.**

```
 crawl sitemap ─▶ technical checks ─▶ Claude proposes fixes ─▶ validation ─▶ approval ─▶ WordPress REST ─▶ re-audit + weekly report
 (robots-aware)    (titles, meta,      (titles, descriptions,   (lengths,     (named      (meta only,       (score, new vs fixed,
                    canonical,          product facts)           facts on      reviewer,   dry-run first,    pending approvals)
                    hreflang, JSON-LD,                           the page)     audit log)  app passwords)
                    links, noindex)
```

Built for the usual B2B case: a WordPress/WooCommerce catalogue in more than one language, where nobody has time to fix hundreds of small SEO problems by hand, and nobody wants an AI changing the live site on its own.

## What it checks

| Area | Checks |
|---|---|
| Indexing | HTTP errors, pages in the sitemap that are `noindex` or blocked by robots.txt, robots.txt without a sitemap |
| Metadata | Missing / too long / too short titles and meta descriptions, duplicates across pages, missing `<html lang>` |
| Structure | Missing or multiple `<h1>`, missing or mismatched canonical |
| Multilingual | hreflang pairs that don't link back, sets without `x-default` |
| Structured data | Invalid JSON-LD, product pages without `Product` schema or without name / price / currency |
| Links & media | Broken internal links (with the page that links to them), images without alt text |
| AI search | Missing `/llms.txt` (informational) |

Each issue has a severity and a stable key, so the weekly report can say what's **new** and what got **fixed** since last run.

## How fixes work

- **Claude writes, code decides.** For titles, meta descriptions and product schema, Claude gets the page text and proposes values through a forced tool call. Code then validates:
  - titles 30–60 chars, descriptions 70–160, no keyword stuffing, no emails or phone numbers;
  - **product facts must be on the page**: name, SKU, price (understands `€1,290.00` and `1.290,00 €`) and currency.
- **The model never writes JSON-LD.** It returns facts; the code builds the schema.org markup, so it's always valid JSON and never has an invented price.
- **Nothing ships without a person.** Proposals are `pending` (or `blocked` with the reason). `approve <id> --by "Name"` is required, and every approval and publish goes to an append-only audit log.
- **Publishing is conservative.** It only writes SEO meta (Yoast title/description and a JSON-LD field), never page content. It's a dry run by default and shows the exact REST requests. It uses WordPress Application Passwords and refuses to send credentials over plain HTTP.

The [`wordpress/seo-ops-meta.php`](wordpress/seo-ops-meta.php) mu-plugin exposes those meta fields to the REST API for users who can edit the post, validates the JSON-LD, and prints it in `<head>`.

## Run it

```bash
pip install -e ".[dev]"

seo-ops demo      # offline: sample site + fake WordPress, no API key, no cost
pytest -q         # 16 tests
```

The demo crawls a bundled 6-page bilingual site with seeded problems, proposes fixes with a rule-based stand-in for Claude, approves them, publishes to a local fake WordPress API and re-audits:

```
Health score: 51/100
- [pending] meta_description /en/products/router-x200/: The X200 is a dual-WAN business router with 8 Gigabit ports...
- [pending] product_jsonld   /en/products/router-x200/: {"@type": "Product", "name": "Router X200", "offers": {"price": "649.00", "priceCurrency": "EUR"...
- [blocked] title            /en/contact/: Contact us – Email sales@... ⚠ contains an email address or phone number
- POST /wp-json/wp/v2/product/13 ok=True (3 fixes)
Health score: 68/100 (+17 vs last run)
```

What's left after that (broken link, `noindex` page in the sitemap, hreflang, alt text) is listed in the report for a person to fix. Those need judgment or content.

Against a real site:

```bash
export ANTHROPIC_API_KEY=... BRAND="Your Company" WP_USER=seo-bot WP_APP_PASSWORD="xxxx xxxx xxxx xxxx"
seo-ops audit https://example.com              # writes state/report.md
seo-ops propose
seo-ops review
seo-ops approve fix-1a2b3c4d --by "Iñaki"
seo-ops publish --wp https://example.com/wp-json/wp/v2           # dry run
seo-ops publish --wp https://example.com/wp-json/wp/v2 --apply
```

Every command prints JSON or Markdown and keeps state in `./state`, so the weekly run can be a cron job, a CI schedule or an n8n *Execute Command* node, with the report sent by email or Slack from there.

## Layout

```
src/seo_ops/
  crawl.py      sitemap + robots.txt aware crawler (standard library only)
  audit.py      checks, severities, score
  fixes.py      Claude proposals, offline writer, validation, JSON-LD builder
  wordpress.py  REST client: find by permalink, grouped meta updates, dry run
  report.py     weekly Markdown report with diff
  demo.py       sample site + fake WordPress for demo and tests
  cli.py        commands
wordpress/seo-ops-meta.php   mu-plugin
sample_site/                 demo site with seeded problems
```

## License

MIT
