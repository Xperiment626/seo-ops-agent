"""Local sample site + fake WordPress REST API, for the offline demo and the tests.

The fake WordPress stores meta updates, and the sample site applies them when it
serves pages (like Yoast + the mu-plugin would), so a second audit shows the fixes.
"""
from __future__ import annotations

import json
import re
import shutil
import tempfile
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse

SAMPLE = Path(__file__).resolve().parents[2] / "sample_site"


def _apply_meta(html: str, meta: dict[str, str]) -> str:
    if t := meta.get("_yoast_wpseo_title"):
        html = re.sub(r"<title>.*?</title>", f"<title>{t}</title>", html, flags=re.S)
    if d := meta.get("_yoast_wpseo_metadesc"):
        if re.search(r'<meta name="description"', html):
            html = re.sub(r'<meta name="description" content="[^"]*">', f'<meta name="description" content="{d}">', html)
        else:
            html = html.replace("</head>", f'<meta name="description" content="{d}">\n</head>')
    if j := meta.get("_seo_ops_jsonld"):
        html = re.sub(r'<script type="application/ld\+json">.*?</script>', "", html, flags=re.S)
        html = html.replace("</head>", f'<script type="application/ld+json">{j}</script>\n</head>')
    return html


@contextmanager
def sample_servers() -> Iterator[dict[str, Any]]:
    meta_by_path: dict[str, dict[str, str]] = {}
    site_port = {"value": 0}

    class Site(BaseHTTPRequestHandler):
        def log_message(self, *_: Any) -> None:
            pass

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            f = SAMPLE / path.lstrip("/")
            if f.is_dir():
                f = f / "index.html"
            if not f.is_file():
                self.send_response(404)
                self.end_headers()
                return
            body = f.read_text(encoding="utf-8").replace("http://SITE", f"http://127.0.0.1:{site_port['value']}")
            if path in meta_by_path:
                body = _apply_meta(body, meta_by_path[path])
            data = body.encode()
            self.send_response(200)
            ctype = "text/html" if f.suffix == ".html" else "application/xml" if f.suffix == ".xml" else "text/plain"
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    # Fake WordPress: every sample page is a "page" whose slug is its last path segment.
    def wp_objects() -> list[dict[str, Any]]:
        objs = []
        for i, f in enumerate(sorted(SAMPLE.rglob("index.html")), start=10):
            path = "/" + str(f.parent.relative_to(SAMPLE)).replace("\\", "/") + "/"
            slug = [s for s in path.split("/") if s][-1]
            objs.append({"id": i, "slug": slug, "path": path,
                         "type": "product" if "/products/" in path else "pages",
                         "link": f"http://127.0.0.1:{site_port['value']}{path}"})
        return objs

    writes: list[dict[str, Any]] = []

    class Wp(BaseHTTPRequestHandler):
        def log_message(self, *_: Any) -> None:
            pass

        def _json(self, code: int, obj: Any) -> None:
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            u = urlparse(self.path)
            pt = u.path.rstrip("/").split("/")[-1]
            slug = parse_qs(u.query).get("slug", [""])[0]
            self._json(200, [{"id": o["id"], "link": o["link"]} for o in wp_objects() if o["type"] == pt and o["slug"] == slug])

        def do_POST(self) -> None:
            if not (self.headers.get("Authorization") or "").startswith("Basic "):
                return self._json(401, {"code": "rest_not_logged_in"})
            pt, pid = self.path.rstrip("/").split("/")[-2:]
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            obj = next((o for o in wp_objects() if o["type"] == pt and str(o["id"]) == pid), None)
            if obj is None:
                return self._json(404, {"code": "rest_post_invalid_id"})
            meta_by_path.setdefault(obj["path"], {}).update(body.get("meta", {}))
            writes.append({"path": obj["path"], "meta": body.get("meta", {})})
            self._json(200, {"id": obj["id"], "meta": meta_by_path[obj["path"]]})

    site = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    wp = ThreadingHTTPServer(("127.0.0.1", 0), Wp)
    site_port["value"] = site.server_address[1]
    for s in (site, wp):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        yield {
            "site": f"http://127.0.0.1:{site.server_address[1]}/en/",
            "base": f"http://127.0.0.1:{site.server_address[1]}",
            "wp_api": f"http://127.0.0.1:{wp.server_address[1]}/wp-json/wp/v2",
            "writes": writes,
        }
    finally:
        site.shutdown()
        wp.shutdown()


def run_demo() -> None:
    import os

    from .cli import State, cmd_audit, cmd_propose, cmd_publish, cmd_review

    tmp = Path(tempfile.mkdtemp(prefix="seo-ops-"))
    os.environ.setdefault("WP_USER", "demo")
    os.environ.setdefault("WP_APP_PASSWORD", "demo demo demo demo")
    try:
        with sample_servers() as s:
            state = State(tmp)
            print("## 1. Audit\n")
            md = cmd_audit(state, s["base"])
            print(md.split("## All open issues")[0])
            print("## 2. Propose fixes (offline rule-based writer; Claude in real use)\n")
            for p in cmd_propose(state, offline=True, brand="NetCore Systems"):
                flag = f"  ⚠ {p.validation_errors}" if p.validation_errors else ""
                print(f"- {p.id} [{p.status}] {p.field} {urlparse(p.url).path}: {p.proposed[:90]}{flag}")
            print("\n## 3. Approve (demo reviewer approves every valid proposal)\n")
            for p in state.proposals():
                if p.status == "pending":
                    cmd_review(state, p.id, "approve", "demo-reviewer")
            print("approved", sum(p.status == "approved" for p in state.proposals()))
            print("\n## 4. Publish to WordPress (fake local API)\n")
            res = cmd_publish(state, s["wp_api"], apply=True)
            for r in res["results"]:
                print(f"- POST {urlparse(r['url']).path} ok={r['ok']} ({len(r['proposal_ids'])} fixes)")
            print("\n## 5. Re-audit\n")
            print(cmd_audit(state, s["base"]).split("## All open issues")[0])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
