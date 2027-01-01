"""Download article pages politely and extract the main text with trafilatura."""
from __future__ import annotations

import datetime as dt
import html
import io
import json
import logging
import re
import threading
import time
from urllib import robotparser
from urllib.parse import parse_qsl, urljoin, urlsplit

import requests
import trafilatura

log = logging.getLogger(__name__)

PAGE_TEXT_WORDS = 150        # a page with fewer words that shows a PDF: the PDF is the article
HUMAN_CHECK = "site asked for a human check (CAPTCHA)"
PDF_MAX_BYTES = 15_000_000
PDF_MAX_PAGES = 60


def embedded_pdf(page: str, base: str) -> str | None:
    """Address of the PDF a page shows in a frame, directly or through a viewer (viewer.html?file=....pdf)."""
    for tag in re.findall(r"<(?:iframe|embed|object)\b[^>]*>", page, re.I):
        m = re.search(r"""\b(?:src|data)\s*=\s*(["'])(.*?)\1""", tag, re.I | re.S)
        if not m:
            continue
        link = urljoin(base, html.unescape(m.group(2)).strip())
        inner = [v for _k, v in parse_qsl(urlsplit(link).query) if urlsplit(v).path.lower().endswith(".pdf")]
        found = urljoin(base, inner[0]) if inner else link
        parts = urlsplit(found)
        if parts.scheme in ("http", "https") and parts.path.lower().endswith(".pdf"):
            return found
    return None


# What a site says instead of the article when it suspects a robot. The crawler does not answer; it only says so in the log.
_HUMAN_CHECK = re.compile(r"testing whether you are a human|prevent automated spam submission|what code is in the image|"
                          r"verify(?:ing)? (?:that )?you are (?:a )?human|confirm (?:that )?you are not a robot|"
                          r"enable javascript and cookies to continue", re.I)


def _without_number(page: str, n: int) -> str:
    """A PDF page without its own number in the first or last line ("5", "- 5 -", "Page 5 of 8"). Any other number stays."""
    lines = page.strip().split("\n")
    own = re.compile(rf"\s*(?:page\s*)?[-\u2013]?\s*{n}\s*[-\u2013]?(?:\s*(?:of|/)\s*\d+)?\s*", re.I)
    for at in (0, -1):
        if lines and own.fullmatch(lines[at]):
            lines.pop(at)
    return "\n".join(lines)


def pdf_text(data: bytes) -> str:
    """The text of a PDF ("" for a scan, a locked or a broken file)."""
    try:
        from pypdf import PdfReader
    except ImportError:
        log.warning("cannot read PDF documents: run  pip install -r requirements.txt")
        return ""
    try:
        # one line break between pages: a sentence that runs on to the next page is joined below like any other
        text = "\n".join(_without_number(p.extract_text() or "", n)
                         for n, p in enumerate(PdfReader(io.BytesIO(data)).pages[:PDF_MAX_PAGES], 1))
    except Exception as e:       # pypdf raises many kinds of errors on damaged files
        log.info("unreadable PDF: %s", e.__class__.__name__)
        return ""
    text = re.sub(r" ?\n ?", "\n", re.sub(r"[ \t\xa0]+", " ", text))
    # lines are cut at the page width: join them, and start a new paragraph where a sentence ended
    text = re.sub(r"(?<![.:;!?\n])\n(?!\n)", " ", text)
    return re.sub(r"\s*\n\s*", "\n\n", text).strip()


def pdf_date(data: bytes) -> str:
    """The day a PDF was made, in India ("2026-12-31"), or "" when it does not say or says a day still to come.
    Usually the day it was published, but an old document exported again carries the new day."""
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    try:
        from pypdf import PdfReader
        made = (PdfReader(io.BytesIO(data)).metadata or {}).creation_date
        day = (made.astimezone(ist) if made.tzinfo else made).date()
    except Exception:       # no PDF reader, no date, a date in no known form, a damaged file
        return ""
    return "" if day > dt.datetime.now(ist).date() else day.isoformat()


def _looks_like_pdf(data: bytes) -> bool:
    return data[:1024].lstrip().startswith(b"%PDF")


def _read_pdf(r) -> tuple[bytes, str]:
    """(the PDF in a streamed reply, "") or (b"", why not). Anything that is not a PDF is left after its first bytes."""
    data = b""
    for chunk in r.iter_content(65536):
        data += chunk
        if len(data) >= 1024 and not _looks_like_pdf(data):
            break
        if len(data) > PDF_MAX_BYTES:
            return b"", "PDF too large"
    return (data, "") if _looks_like_pdf(data) else (b"", "not a PDF")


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
    def _pdf(self, url: str) -> str:
        """Text of a PDF shown inside a page, with the same manners as a page: robots.txt, pause, size limit."""
        if not self.allowed(url):
            return ""
        self._wait_for(urlsplit(url).netloc)
        try:
            with self.session.get(url, timeout=self.timeout, stream=True) as r:
                if r.status_code != 200:
                    return ""
                data, problem = _read_pdf(r)
        except requests.RequestException:
            return ""
        if problem:
            log.info("%s, skipped: %s", problem, url)
        return pdf_text(data) if data else ""

    @staticmethod
    def _pdf_page(r, data: bytes) -> dict:
        """What fetch() returns for a link that is itself a PDF. Its own title is often "Microsoft Word - x", so none is given."""
        text, day = pdf_text(data), pdf_date(data)
        found = {"date": day, "date_from": "pdf_file" if day else ""}
        if not text:
            return {"ok": False, "error": "PDF has no readable text (a scan?)", **found}
        return {"ok": True, "status": r.status_code, "final_url": r.url, "title": "", "text": text,
                "author": "", "sitename": "", **found}

    def fetch(self, url: str) -> dict:
        """Return {'ok', 'status', 'final_url', 'title', 'text', 'date', 'author', 'sitename', 'error'}.
        The link may be a web page or a PDF. A PDF's date is the day the file was made ('date_from': 'pdf_file')."""
        host = urlsplit(url).netloc
        self._wait_for(host)
        try:
            with self.session.get(url, timeout=self.timeout, allow_redirects=True, stream=True) as r:
                if r.status_code != 200:
                    return {"ok": False, "status": r.status_code, "error": f"HTTP {r.status_code}"}
                ctype = r.headers.get("Content-Type", "")
                if "html" not in ctype and "xml" not in ctype:      # a PDF is often sent as a plain download
                    data, problem = _read_pdf(r)
                    if problem == "not a PDF":
                        problem = f"not a web page or PDF ({ctype or 'unknown type'})"
                    return {"ok": False, "error": problem} if problem else self._pdf_page(r, data)
                page_html = r.text
        except requests.RequestException as e:
            return {"ok": False, "error": f"request failed: {e.__class__.__name__}"}

        raw = trafilatura.extract(
            page_html,
            url=r.url,
            output_format="json",
            with_metadata=True,
            include_comments=False,
            include_tables=True,
            favor_precision=True,
        )
        data = json.loads(raw) if raw else {}
        if not raw:         # no article text, but the page may still say what it is and when it appeared
            found = trafilatura.extract_metadata(page_html, default_url=r.url)
            if found:
                data = {"title": found.title, "date": found.date, "author": found.author, "sitename": found.sitename}
        if len((data.get("text") or "").split()) < PAGE_TEXT_WORDS:
            link = embedded_pdf(page_html, r.url)
            text = self._pdf(link) if link else ""
            if text:
                data["text"] = "\n\n".join(t for t in (data.get("text"), text) if t)
        text = data.get("text") or ""
        if len(text.split()) < PAGE_TEXT_WORDS and _HUMAN_CHECK.search(f"{data.get('title') or ''} {text}"):
            return {"ok": False, "error": HUMAN_CHECK}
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
