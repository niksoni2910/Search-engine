"""Download article pages politely and extract the main text with trafilatura."""
from __future__ import annotations

import json
import logging
import threading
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
        self._local = threading.local()   # one HTTP session per download thread
        self._lock = threading.Lock()
        self._next_slot: dict[str, float] = {}
        self._robots: dict[str, robotparser.RobotFileParser | None] = {}
        self._robots_locks: dict[str, threading.Lock] = {}
        # Seconds to wait before trying a Google News link again when Google
        # answers "429 Too Many Requests" (one wait per extra attempt).
        self.google_retry_waits = [float(w) for w in cfg.get("google_retry_waits_sec", [20, 60])]

    @property
    def session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            s.headers.update({"User-Agent": self.ua, "Accept-Language": "en-IN,en;q=0.9,hi;q=0.8"})
            self._local.session = s
        return s

    # ---------- politeness ----------
    def _wait_for(self, host: str) -> None:
        """Keep `delay` seconds between requests to one site, across all threads."""
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next_slot.get(host, now))
            self._next_slot[host] = slot + self.delay
        if slot > now:
            time.sleep(slot - now)

    def allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        p = urlsplit(url)
        base = f"{p.scheme}://{p.netloc}"
        with self._lock:
            site_lock = self._robots_locks.setdefault(base, threading.Lock())
        with site_lock:  # one robots.txt download per site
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
    google_retry_waits: list[float] = []

    @staticmethod
    def _decode_once(url: str) -> tuple[str | None, str]:
        try:
            from googlenewsdecoder import gnewsdecoder

            res = gnewsdecoder(url, interval=1)
            # googlenewsdecoder >= 0.2 reports "success"; older versions "status".
            if (res.get("success") or res.get("status")) and res.get("decoded_url"):
                return res["decoded_url"], ""
            return None, str(res.get("message", "no reason given"))
        except Exception as e:  # network errors, format changes
            return None, f"{e.__class__.__name__}: {e}"

    def resolve_google_news(self, url: str) -> str | None:
        """Google News RSS links point to a Google redirect page; decode to the
        real article URL. When Google is rate-limiting ("429 Too Many Requests",
        which the decoder reports as "Failed to fetch data attributes"), wait
        and try again. The caller holds the decode lock, so the other Google
        links wait too, which is what makes Google ease off."""
        if "news.google.com" not in url:
            return url
        waits = list(self.google_retry_waits)
        while True:
            decoded, reason = self._decode_once(url)
            if decoded:
                return decoded
            limited = any(w in reason for w in ("429", "Too Many", "Failed to fetch"))
            if not (limited and waits):
                break
            wait = waits.pop(0)
            log.info("Google News is rate-limiting; waiting %.0f s before trying the link again", wait)
            time.sleep(wait)
        # Show the first few reasons in the normal log so problems are visible.
        if Fetcher._decode_warnings < 3:
            log.warning("could not decode Google News link: %s", reason)
        Fetcher._decode_warnings += 1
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
