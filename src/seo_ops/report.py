"""Weekly report: score, what's new, what got fixed, and what's waiting for approval."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from typing import Any, Optional

from .audit import SEVERITY_WEIGHT


def diff(previous: Optional[dict[str, Any]], current: dict[str, Any]) -> tuple[list[dict], list[dict]]:
    prev = {i["key"]: i for i in (previous or {}).get("issues", [])}
    cur = {i["key"]: i for i in current["issues"]}
    new = [cur[k] for k in cur.keys() - prev.keys()]
    fixed = [prev[k] for k in prev.keys() - cur.keys()]
    order = lambda i: (-SEVERITY_WEIGHT[i["severity"]], i["url"], i["code"])  # noqa: E731
    return sorted(new, key=order), sorted(fixed, key=order)


def markdown(current: dict[str, Any], previous: Optional[dict[str, Any]], proposals: list[dict[str, Any]]) -> str:
    new, fixed = diff(previous, current)
    sev = Counter(i["severity"] for i in current["issues"])
    trend = ""
    if previous:
        delta = current["score"] - previous["score"]
        trend = f" ({'+' if delta >= 0 else ''}{delta} vs last run)"
    status = Counter(p["status"] for p in proposals)
    lines = [
        f"# Technical SEO report: {current['site']}",
        "",
        f"_{datetime.now(timezone.utc).strftime('%Y-%m-%d')} · {current['pages']} pages crawled_",
        "",
        f"**Health score: {current['score']}/100**{trend}",
        "",
        f"Issues: {sev.get('high', 0)} high · {sev.get('medium', 0)} medium · {sev.get('low', 0)} low · {sev.get('info', 0)} info",
        "",
        f"Fixes: {status.get('pending', 0)} waiting for approval · {status.get('approved', 0)} approved · "
        f"{status.get('published', 0)} published · {status.get('blocked', 0)} blocked by validation",
        "",
    ]
    if previous:
        lines += ["## Fixed since last run", ""] + ([f"- ~~{i['code']}~~ {i['url']}" for i in fixed] or ["- nothing"]) + [""]
        lines += ["## New since last run", ""] + ([f"- **{i['severity']}** {i['code']}: {i['url']} ({i['detail']})" for i in new] or ["- nothing"]) + [""]
    lines += ["## All open issues", "", "| Severity | Issue | Page | Detail |", "|---|---|---|---|"]
    for i in sorted(current["issues"], key=lambda i: (-SEVERITY_WEIGHT[i["severity"]], i["url"])):
        lines.append(f"| {i['severity']} | {i['code']} | {i['url']} | {i['detail']} |")
    pending = [p for p in proposals if p["status"] in {"pending", "blocked"}]
    if pending:
        lines += ["", "## Proposed fixes", "", "| Id | Status | Page | Field | Proposed |", "|---|---|---|---|---|"]
        for p in pending:
            shown = p["proposed"] if len(p["proposed"]) < 120 else p["proposed"][:117] + "..."
            note = f" ⚠ {'; '.join(p['validation_errors'])}" if p["validation_errors"] else ""
            lines.append(f"| {p['id']} | {p['status']} | {p['url']} | {p['field']} | {shown}{note} |")
    return "\n".join(lines) + "\n"
