"""seo-ops: technical SEO audit → AI-proposed fixes → human approval → WordPress.

  seo-ops audit https://example.com            crawl + checks, saves a snapshot, writes the weekly report
  seo-ops propose [--offline]                  Claude proposes titles, descriptions, product schema
  seo-ops review                               list proposals
  seo-ops approve <id> --by "Name"             / reject <id> --by "Name"
  seo-ops publish --wp https://example.com/wp-json/wp/v2 [--apply]
  seo-ops demo                                 everything, offline, against the bundled sample site

Every command prints JSON or Markdown and keeps state in ./state, so it can run from
cron, CI or an n8n "Execute Command" node. WordPress credentials come from env vars
WP_USER and WP_APP_PASSWORD (an Application Password, never the real password).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import report
from .audit import score, site_issues
from .crawl import crawl
from .fixes import ClaudeWriter, OfflineWriter, Proposal, propose
from .wordpress import WordPress


class State:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def read(self, name: str, default: Any) -> Any:
        p = self.root / name
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

    def write(self, name: str, value: Any) -> None:
        (self.root / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")

    def proposals(self) -> list[Proposal]:
        return [Proposal(**p) for p in self.read("proposals.json", [])]

    def save_proposals(self, items: list[Proposal]) -> None:
        self.write("proposals.json", [p.to_json() for p in items])

    def audit_log(self, **entry: Any) -> None:
        with (self.root / "audit.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry}) + "\n")


def cmd_audit(state: State, site_url: str) -> str:
    site = crawl(site_url)
    issues = site_issues(site)
    snapshot = {
        "site": site.base,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "pages": len(site.pages),
        "score": score(issues, len(site.pages)),
        "issues": [i.to_json() for i in issues],
    }
    previous = state.read("snapshot.json", None)
    if previous:
        state.write("snapshot.prev.json", previous)
    state.write("snapshot.json", snapshot)
    state.write("pages.json", {u: asdict(p) for u, p in site.pages.items()})
    md = report.markdown(snapshot, previous, [p.to_json() for p in state.proposals()])
    (state.root / "report.md").write_text(md, encoding="utf-8")
    return md


def cmd_propose(state: State, offline: bool, brand: str) -> list[Proposal]:
    from .audit import Issue
    from .crawl import Page

    pages = {u: Page(**p) for u, p in state.read("pages.json", {}).items()}
    issues = [Issue(**{k: v for k, v in i.items() if k != "key"}) for i in state.read("snapshot.json", {"issues": []})["issues"]]
    if not offline and not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY is not set. Add --offline to use the rule-based writer.")
    writer = OfflineWriter() if offline else ClaudeWriter()
    existing = state.proposals()
    fresh = propose(writer, pages, issues, brand, existing)
    state.save_proposals(existing + fresh)
    return fresh


def cmd_review(state: State, pid: str, decision: str, by: str) -> Proposal:
    if not by.strip():
        sys.exit("--by is required: every approval has a named owner")
    items = state.proposals()
    for p in items:
        if p.id == pid:
            if p.status not in {"pending", "blocked"} or (p.status == "blocked" and decision == "approve"):
                sys.exit(f"{pid} is {p.status}; it can't be {decision}d")
            p.status = "approved" if decision == "approve" else "rejected"
            p.reviewed_by, p.reviewed_at = by, datetime.now(timezone.utc).isoformat(timespec="seconds")
            state.save_proposals(items)
            state.audit_log(action=decision, proposal=pid, url=p.url, field=p.field, by=by)
            return p
    sys.exit(f"no proposal {pid}")


def cmd_publish(state: State, wp_api: str, apply: bool) -> dict[str, Any]:
    wp = WordPress(wp_api, os.environ.get("WP_USER"), os.environ.get("WP_APP_PASSWORD"))
    items = state.proposals()
    requests, problems = wp.plan(items)
    result: dict[str, Any] = {"dry_run": not apply, "requests": [asdict(r) for r in requests], "problems": problems}
    if apply:
        result["results"] = wp.apply(requests)
        done = {pid for r in result["results"] if r["ok"] for pid in r["proposal_ids"]}
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for p in items:
            if p.id in done:
                p.status, p.published_at = "published", now
        state.save_proposals(items)
        state.audit_log(action="publish", results=result["results"], problems=problems)
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="seo-ops")
    ap.add_argument("--state", default="state")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("audit"); a.add_argument("site")
    p = sub.add_parser("propose"); p.add_argument("--offline", action="store_true"); p.add_argument("--brand", default=os.environ.get("BRAND", ""))
    sub.add_parser("review")
    for d in ("approve", "reject"):
        r = sub.add_parser(d); r.add_argument("id"); r.add_argument("--by", required=True)
    pb = sub.add_parser("publish"); pb.add_argument("--wp", required=True); pb.add_argument("--apply", action="store_true")
    sub.add_parser("demo")
    args = ap.parse_args(argv)
    state = State(Path(args.state))

    if args.cmd == "audit":
        print(cmd_audit(state, args.site))
    elif args.cmd == "propose":
        for p in cmd_propose(state, args.offline, args.brand):
            print(json.dumps({"id": p.id, "status": p.status, "url": p.url, "field": p.field, "proposed": p.proposed, "errors": p.validation_errors}, ensure_ascii=False))
    elif args.cmd == "review":
        for p in state.proposals():
            print(json.dumps(p.to_json(), ensure_ascii=False))
    elif args.cmd in ("approve", "reject"):
        p = cmd_review(state, args.id, args.cmd, args.by)
        print(f"{p.id} {p.status} by {p.reviewed_by}")
    elif args.cmd == "publish":
        print(json.dumps(cmd_publish(state, args.wp, args.apply), indent=2, ensure_ascii=False))
    elif args.cmd == "demo":
        from .demo import run_demo

        run_demo()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
