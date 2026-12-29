"""Find candidate article links: Google News RSS, fixed RSS feeds, and SearXNG."""
from __future__ import annotations

import calendar
import datetime as dt
import logging
import re
import threading
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import quote_plus, urlsplit

import feedparser
import requests

log = logging.getLogger(__name__)

# Engines that failed during this run, e.g. {"google news (CAPTCHA)": 12}.
# Logged once at the end of discovery instead of once per query.
SEARXNG_PROBLEMS: Counter = Counter()
# Results per engine during this run, e.g. {"yahoo news": 40}.
SEARXNG_ENGINE_HITS: Counter = Counter()
SEARXNG_COUNTERS_LOCK = threading.Lock()


@dataclass
class Candidate:
    url: str
    title: str
    summary: str = ""
    published: dt.datetime | None = None
    source_name: str = ""
    source_host: str = ""
    found_via: str = ""      # google_news / rss / searxng
    query: str = ""          # search term or feed name that found it
    tier: str = ""
    keep_all: bool = False   # fixed feeds can skip the keyword check
    extra: dict = field(default_factory=dict)


def _to_dt(struct) -> dt.datetime | None:
    if not struct:
        return None
    return dt.datetime.fromtimestamp(calendar.timegm(struct), tz=dt.timezone.utc)


_MONTHS = {m: n for n, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}


def _day_only(text: str | None) -> dt.datetime | None:
    """A feed date feedparser cannot read, a day with no time such as "24 Dec, 2026 +0530" (SEBI): the end of
    that day in its own time zone (India when none is given), so today's items are never dropped as old."""
    m = re.match(r"\s*(?:[A-Za-z]{3,9},?\s+)?(\d{1,2})[ -]([A-Za-z]{3})[a-z]*\.?,?[ -](\d{4})\s*(?:([+-])(\d{2}):?(\d{2}))?\s*$",
                 text or "")
    if not m or m.group(2).lower() not in _MONTHS:
        return None
    offset = dt.timedelta(hours=5, minutes=30)
    if m.group(4):
        offset = dt.timedelta(hours=int(m.group(5)), minutes=int(m.group(6))) * (1 if m.group(4) == "+" else -1)
    try:
        return dt.datetime(int(m.group(3)), _MONTHS[m.group(2).lower()], int(m.group(1)), 23, 59, tzinfo=dt.timezone(offset))
    except ValueError:
        return None


# Google News editions: (hl, gl, ceid)
EDITIONS = {
    "en-IN": ("en-IN", "IN", "IN:en"),
    "hi-IN": ("hi", "IN", "IN:hi"),
    "en-US": ("en-US", "US", "US:en"),
    "en-GB": ("en-GB", "GB", "GB:en"),
}
_ALIASES = {"en": "en-IN", "hi": "hi-IN"}


def google_news_url(query: str, when: str = "1d", edition: str = "en-IN") -> str:
    q = f"{query} when:{when}" if when else query
    edition = _ALIASES.get(edition, edition)
    hl, gl, ceid = EDITIONS.get(edition, EDITIONS["en-IN"])
    return f"https://news.google.com/rss/search?q={quote_plus(q)}&hl={hl}&gl={gl}&ceid={ceid}"


def read_feed(url: str, user_agent: str, store=None, retries: int = 1) -> list[dict]:
    """Download one RSS/Atom feed and return its entries.

    - Uses ETag / Last-Modified so an unchanged feed costs nothing (HTTP 304).
    - If the reply is not a valid feed (often a web page Google sends when it
      sees many requests) or the server says "too many requests", waits and
      tries again once, then raises with a message saying what came back.
    """
    import time

    headers = {"User-Agent": user_agent, "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.5"}
    etag, modified = store.feed_cache(url) if store else (None, None)
    if etag:
        headers["If-None-Match"] = etag
    if modified:
        headers["If-Modified-Since"] = modified

    problem = "unknown error"
    for attempt in range(retries + 1):
        if attempt:
            time.sleep(10 if "rate limited" in problem else 4)
        try:
            r = requests.get(url, headers=headers, timeout=30)
        except requests.RequestException as e:
            problem = f"request failed ({e.__class__.__name__})"
            continue
        if r.status_code == 304:
            log.debug("feed unchanged: %s", url)
            return []
        if r.status_code in (429, 503):
            problem = f"rate limited by the site (HTTP {r.status_code})"
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}")
        parsed = feedparser.parse(r.content)
        if parsed.entries or not parsed.bozo:
            if store:
                store.set_feed_cache(url, r.headers.get("ETag"), r.headers.get("Last-Modified"))
            return parsed.entries
        ctype = r.headers.get("Content-Type", "unknown type")
        what = "a web page instead of a feed" if "html" in ctype.lower() else f"an invalid feed ({ctype})"
        problem = f"got {what}: {parsed.get('bozo_exception')}"
    raise RuntimeError(problem + (" - retried once" if retries else ""))


def from_google_news(query: str, user_agent: str, when: str, edition: str, tier: str) -> list[Candidate]:
    entries = read_feed(google_news_url(query, when, edition), user_agent)  # search feeds change every time
    out = []
    for e in entries:
        src = e.get("source") or {}
        src_name = src.get("title", "")
        title = e.get("title", "")
        # Google News titles end in " - Publisher"; strip it.
        if src_name and title.endswith(" - " + src_name):
            title = title[: -len(" - " + src_name)]
        out.append(
            Candidate(
                url=e.get("link", ""),
                title=title.strip(),
                summary="",  # Google's summary is just the title again plus links
                published=_to_dt(e.get("published_parsed")),
                source_name=src_name,
                source_host=urlsplit(src.get("href", "")).netloc,
                found_via="google_news",
                query=query,
                tier=tier,
                extra={"global": edition == "en-US"},
            )
        )
    return out


def from_feed(name: str, url: str, user_agent: str, store, keep_all: bool, tier: str = "feed",
              is_global: bool = False) -> list[Candidate]:
    out = []
    for e in read_feed(url, user_agent, store):
        link = e.get("link", "")
        title = (e.get("title") or "").strip()
        src = e.get("source") or {}
        src_name, src_host = name, urlsplit(link).netloc
        summary = _strip_html(e.get("summary", ""))
        if "news.google.com" in link:
            # Google News section feeds: real publisher is in <source>;
            # the summary only repeats headlines, so drop it.
            src_name = src.get("title") or name
            src_host = urlsplit(src.get("href", "")).netloc or src_host
            if src.get("title") and title.endswith(" - " + src["title"]):
                title = title[: -len(" - " + src["title"])]
            summary = ""
        out.append(
            Candidate(
                url=link,
                title=title,
                summary=summary,
                published=_to_dt(e.get("published_parsed") or e.get("updated_parsed")) or _day_only(e.get("published")),
                source_name=src_name,
                source_host=src_host,
                found_via="rss",
                query=name,
                tier=tier,
                keep_all=keep_all,
                extra={"global": is_global},
            )
        )
    return out


def searxng_check(cfg: dict, user_agent: str, query: str = "NPCI") -> tuple[bool, str, int]:
    """Ask SearXNG one test question. Returns (ok, message, number_of_results)."""
    url = cfg["base_url"].rstrip("/") + "/search"
    params = {"q": query, "categories": cfg.get("categories", "news"), "format": "json"}
    if cfg.get("engines"):
        params["engines"] = cfg["engines"]
    try:
        r = requests.get(
            url,
            params=params,
            headers={"User-Agent": user_agent},
            timeout=30,
        )
    except requests.ConnectionError:
        return False, f"cannot connect to {cfg['base_url']} (is SearXNG running? try start_searxng.bat)", 0
    except requests.RequestException as e:
        return False, f"request failed: {e.__class__.__name__}", 0
    if r.status_code == 403:
        return False, "403 Forbidden: add 'json' under search.formats in SearXNG's settings.yml, then restart it", 0
    if r.status_code == 429:
        return False, "429 Too Many Requests: set server.limiter: false in SearXNG's settings.yml, then restart it", 0
    if r.status_code != 200:
        return False, f"HTTP {r.status_code}", 0
    try:
        data = r.json()
    except ValueError:
        return False, "reply was not JSON (is base_url pointing at SearXNG?)", 0
    n = len(data.get("results", []))
    dead = _unresponsive(data)
    hits = Counter(e for item in data.get("results", []) for e in (item.get("engines") or [item.get("engine")]))
    msg = f"{n} results for '{query}'"
    if hits:
        msg += "; engines with results: " + ", ".join(f"{k} ({v})" for k, v in hits.most_common())
    if dead:
        msg += f"; engines not answering: {dead}"
    return n > 0, msg, n


class NoEngineAnswered(Exception):
    """SearXNG replied, but every search engine behind it failed: the search has not really been done."""


def _all_failed(data: dict, engines: str | None) -> bool:
    """No results, and no engine that could have said "nothing found": each one asked is on the failed list."""
    dead = {str(i[0] if isinstance(i, (list, tuple)) and i else i).strip().lower()
            for i in data.get("unresponsive_engines") or []}
    asked = {e.strip().lower() for e in str(engines or "").split(",") if e.strip()}
    return not data.get("results") and bool(dead) and asked <= dead


def _unresponsive(data: dict) -> str:
    """SearXNG lists engines that failed (CAPTCHA, timeout, blocked) as [name, reason] pairs."""
    items = data.get("unresponsive_engines") or []
    return ", ".join(f"{i[0]} ({i[1]})" if isinstance(i, (list, tuple)) and len(i) > 1 else str(i) for i in items)


def from_searxng(term: str, cfg: dict, user_agent: str, tier: str, lang: str = "en") -> list[Candidate]:
    params = {
        "q": term,
        "categories": cfg.get("categories", "news"),
        "time_range": cfg.get("time_range", "day"),
        "language": lang.split("-")[0],   # SearXNG wants "en" / "hi"
        "format": "json",
    }
    if cfg.get("engines"):
        params["engines"] = cfg["engines"]
    r = requests.get(
        cfg["base_url"].rstrip("/") + "/search",
        params=params,
        headers={"User-Agent": user_agent},
        timeout=30,
    )
    r.raise_for_status()
    data = r.json()
    for item in data.get("unresponsive_engines") or []:
        if isinstance(item, (list, tuple)) and len(item) > 1:
            with SEARXNG_COUNTERS_LOCK:
                SEARXNG_PROBLEMS[f"{item[0]} ({item[1]})"] += 1
    if _all_failed(data, cfg.get("engines")):
        raise NoEngineAnswered(_unresponsive(data))
    out = []
    for item in data.get("results", []):
        for eng in item.get("engines") or [item.get("engine") or "unknown"]:
            with SEARXNG_COUNTERS_LOCK:
                SEARXNG_ENGINE_HITS[eng] += 1
        published = None
        if item.get("publishedDate"):
            try:
                published = dt.datetime.fromisoformat(item["publishedDate"].replace("Z", "+00:00"))
                if published.tzinfo is None:
                    published = published.replace(tzinfo=dt.timezone.utc)
            except ValueError:
                pass
        out.append(
            Candidate(
                url=item.get("url", ""),
                title=(item.get("title") or "").strip(),
                summary=(item.get("content") or "").strip(),
                published=published,
                source_host=urlsplit(item.get("url", "")).netloc,
                found_via="searxng",
                query=term,
                tier=tier,
                extra={"global": lang == "en-US"},
            )
        )
    return out


def _strip_html(text: str) -> str:
    import re
    import html

    return html.unescape(re.sub(r"<[^>]+>", " ", text or "")).strip()
