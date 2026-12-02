"""Publish approved fixes to WordPress through the REST API.

- Auth: Application Passwords (WordPress 5.6+), sent as Basic auth over HTTPS. Never the admin password.
- Writes only post meta (SEO title, meta description, JSON-LD). Page content is never touched.
- Dry run by default: prints the exact requests. Pass apply=True to send them.

Yoast's title/description meta and the JSON-LD field are exposed to the REST API by the
small mu-plugin in wordpress/seo-ops-meta.php, which also prints the JSON-LD in <head>.
"""
from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlparse

from .fixes import Proposal

META_KEYS = {
    "title": "_yoast_wpseo_title",
    "meta_description": "_yoast_wpseo_metadesc",
    "product_jsonld": "_seo_ops_jsonld",
}
POST_TYPES = ("pages", "posts", "product")


@dataclass
class WpRequest:
    method: str
    url: str
    body: Optional[dict[str, Any]] = None
    proposal_ids: list[str] = field(default_factory=list)


class WordPress:
    def __init__(self, api_base: str, user: Optional[str] = None, app_password: Optional[str] = None, timeout: float = 15.0):
        self.api = api_base.rstrip("/")  # e.g. https://example.com/wp-json/wp/v2
        self.timeout = timeout
        self.auth = None
        if user and app_password:
            self.auth = "Basic " + base64.b64encode(f"{user}:{app_password.replace(' ', '')}".encode()).decode()
        if self.auth and urlparse(self.api).scheme != "https" and urlparse(self.api).hostname not in {"localhost", "127.0.0.1"}:
            raise ValueError("refusing to send credentials over plain HTTP")

    def _call(self, req: WpRequest) -> Any:
        data = json.dumps(req.body).encode() if req.body is not None else None
        r = urllib.request.Request(req.url, data=data, method=req.method, headers={"Content-Type": "application/json", "Accept": "application/json"})
        if self.auth:
            r.add_header("Authorization", self.auth)
        with urllib.request.urlopen(r, timeout=self.timeout) as resp:
            return json.loads(resp.read() or b"null")

    def find(self, page_url: str) -> Optional[tuple[str, int]]:
        """Map a public URL to (post_type, id) by slug, then confirm the permalink matches."""
        slug = [s for s in urlparse(page_url).path.split("/") if s][-1:] or ["home"]
        for pt in POST_TYPES:
            try:
                items = self._call(WpRequest("GET", f"{self.api}/{pt}?slug={slug[0]}&_fields=id,link&context=view"))
            except urllib.error.HTTPError:
                continue
            for it in items or []:
                if it.get("link", "").rstrip("/") == page_url.rstrip("/"):
                    return pt, int(it["id"])
        return None

    def plan(self, proposals: list[Proposal]) -> tuple[list[WpRequest], list[str]]:
        """Group approved proposals per page into one meta update each."""
        requests: list[WpRequest] = []
        problems: list[str] = []
        by_url: dict[str, list[Proposal]] = {}
        for p in proposals:
            if p.status == "approved":
                by_url.setdefault(p.url, []).append(p)
        for url, props in by_url.items():
            target = self.find(url)
            if target is None:
                problems.append(f"no WordPress object found for {url}")
                continue
            pt, pid = target
            meta = {META_KEYS[p.field]: p.proposed for p in props}
            requests.append(WpRequest("POST", f"{self.api}/{pt}/{pid}", {"meta": meta}, [p.id for p in props]))
        return requests, problems

    def apply(self, requests: list[WpRequest]) -> list[dict[str, Any]]:
        results = []
        for r in requests:
            try:
                self._call(r)
                results.append({"url": r.url, "ok": True, "proposal_ids": r.proposal_ids})
            except urllib.error.HTTPError as e:
                results.append({"url": r.url, "ok": False, "status": e.code, "proposal_ids": r.proposal_ids})
        return results
