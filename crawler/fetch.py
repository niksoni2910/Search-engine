"""Download article pages politely and extract the main text with trafilatura."""
from __future__ import annotations

import json
import logging
import time
from urllib import robotparser
from urllib.parse import urlsplit

import requests
import trafilatura

log = logging.getLogger(__name__)


class Fetcher:
    def __init__(self, cfg: dict):
        self.ua = cfg["user_agent"]
        self.timeout = cfg.get("timeout_sec", 20)
        self.delay = cfg.get("per_domain_delay_sec", 3)
        self.respect_robots = cfg.get("respect_robots_txt", True)
        self.session = requests.Session()
        self.session.headers.update(
            {"User-Agent": self.ua, "Accept-Language": "en-IN,en;q=0.9,hi;q=0.8"}
        )
        self._last_hit: dict[str, float] = {}
        self._robots: dict[str, robotparser.RobotFileParser | None] = {}

    # ---------- politeness ----------
    def _wait_for(self, host: str) -> None:
        last = self._last_hit.get(host)
        if last is not None:
            gap = time.monotonic() - last
            if gap < self.delay:
                time.sleep(self.delay - gap)
        self._last_hit[host] = time.monotonic()

    def allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        p = urlsplit(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self._robots:
            rp = robotparser.RobotFileParser()
            try:
                r = self.session.get(base + "/robots.txt", timeout=10)
                if r.status_code == 200:
                    rp.parse(r.text.splitlines())
                else:  # no robots.txt (404 etc.) -> everything allowed
                    rp = None
            except requests.RequestException:
                rp = None
            self._robots[base] = rp
        rp = self._robots[base]
        return True if rp is None else rp.can_fetch(self.ua, url)

    # ---------- Google News links ----------
    _decode_warnings = 0

    @classmethod
    def resolve_google_news(cls, url: str) -> str | None:
        """Google News RSS links point to a Google redirect page; decode to the real article URL."""
        if "news.google.com" not in url:
            return url
        try:
            from googlenewsdecoder import gnewsdecoder

            res = gnewsdecoder(url, interval=1)
            # googlenewsdecoder >= 0.2 reports "success"; older versions "status".
            if (res.get("success") or res.get("status")) and res.get("decoded_url"):
                return res["decoded_url"]
            reason = res.get("message", "no reason given")
        except Exception as e:  # network errors, format changes
            reason = f"{e.__class__.__name__}: {e}"
        # Show the first few reasons in the normal log so problems are visible.
        if cls._decode_warnings < 3:
            log.warning("could not decode Google News link: %s", reason)
        cls._decode_warnings += 1
        return None

    # ---------- fetch + extract ----------
    def fetch(self, url: str) -> dict:
        """Return {'ok', 'status', 'final_url', 'title', 'text', 'date', 'author', 'sitename', 'error'}."""
        host = urlsplit(url).netloc
        self._wait_for(host)
        try:
            r = self.session.get(url, timeout=self.timeout, allow_redirects=True)
        except requests.RequestException as e:
            return {"ok": False, "error": f"request failed: {e.__class__.__name__}"}
        if r.status_code != 200:
            return {"ok": False, "status": r.status_code, "error": f"HTTP {r.status_code}"}
        ctype = r.headers.get("Content-Type", "")
        if "html" not in ctype and "xml" not in ctype:
            return {"ok": False, "error": f"not a web page ({ctype or 'unknown type'})"}

        raw = trafilatura.extract(
            r.text,
            url=r.url,
            output_format="json",
            with_metadata=True,
            include_comments=False,
            include_tables=True,
            favor_precision=True,
        )
        data = json.loads(raw) if raw else {}
        return {
            "ok": True,
            "status": r.status_code,
            "final_url": r.url,
            "title": data.get("title") or "",
            "text": data.get("text") or "",
            "date": data.get("date") or "",
            "author": data.get("author") or "",
            "sitename": data.get("sitename") or "",
        }
