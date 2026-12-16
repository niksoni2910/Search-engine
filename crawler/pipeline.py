"""One crawler run: discover -> dedupe -> fetch -> extract -> filter -> save."""
from __future__ import annotations

import datetime as dt
import html
import logging
import math
import threading
import time
import difflib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

from . import contacts, discover, taxonomy
from .config import TIERS, Config
from .fetch import Fetcher
from .relevance import Relevance, age_limit
from .save import save_article
from .store import Store, clean_url, norm_title, titles_similar

log = logging.getLogger("crawler")


def pick_queries(cfg: Config, store: Store, force_tiers: list[str] | None):
    """Return all queries and the active pools, or only explicitly selected pools."""
    s = cfg.settings
    queries: list[tuple[str, str, str, str, dt.datetime]] = []
    due: list[str] = []
    gn = s.get("google_news", {})
    window = look_back(cfg, store)
    for tier in TIERS:
        tcfg = s["tiers"].get(tier)
        if not tcfg:  # tier not configured in settings.yml -> skip
            continue
        edition = tcfg.get("edition", "en-IN")
        if force_tiers is not None:
            if tier not in force_tiers:
                continue
        terms = cfg.tier_terms(tier)
        tier_q = [window(t.replace(" + ", " "), tier, cfg.edition_for_term(t, edition)) for t in terms]
        if tier == "hot":  # official-site queries go with the NPCI core, every run
            tier_q += [window(q, "hot", edition) for q in gn.get("extra_queries") or []]
            tier_q += [window(q, "hot", "en-US") for q in gn.get("global_extra_queries") or []]
        due.append(tier)
        queries += tier_q

    h = s.get("hindi", {})
    if h.get("enabled") and (force_tiers is None or "hindi" in force_tiers):
        due.append("hindi")
        queries += [window(t, "hindi", "hi-IN") for t in cfg.hindi_terms]

    log.info("search pools this run: %s (%d queries)", ", ".join(due) or "none", len(queries))
    return queries, due


def _ist_end_of_day(day: str) -> dt.datetime | None:
    """A date without a time ('2026-12-08'): the end of that day in India,
    so a story from today is never dropped for lack of a time."""
    try:
        d = dt.date.fromisoformat(day[:10])
    except ValueError:
        return None
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    return dt.datetime(d.year, d.month, d.day, 23, 59, tzinfo=ist)


def look_back(cfg: Config, store: Store):
    """window(query, tier, edition) -> (query, tier, edition, when, since).

    Each search looks back to the last time the same search ran (minus a
    small overlap), and at least filter.window_hours. `when` is Google's
    when: operator for that span ("4h", or days beyond 100 hours)."""
    f = cfg.settings.get("filter", {})
    now = dt.datetime.now(dt.timezone.utc)
    window = dt.timedelta(hours=float(f.get("window_hours", 3)))
    overlap = dt.timedelta(minutes=float(f.get("overlap_minutes", 30)))
    cap = age_limit(f)

    def make(query: str, tier: str, edition: str):
        last = store.last_searched(f"{edition}|{query}")
        since = min((last - overlap) if last else now - window, now - window)
        since = max(since, now - cap)
        hours = math.ceil((now - since).total_seconds() / 3600)
        when = f"{hours}h" if hours <= 100 else f"{math.ceil(hours / 24)}d"
        return query, tier, edition, when, since
    return make


def run_since(cfg: Config, store: Store) -> dt.datetime:
    """Look-back for feeds and links without their own search: the previous crawl."""
    f = cfg.settings.get("filter", {})
    now = dt.datetime.now(dt.timezone.utc)
    last = store.last_searched("_crawl")
    since = (last - dt.timedelta(minutes=float(f.get("overlap_minutes", 30)))) if last else now
    since = min(since, now - dt.timedelta(hours=float(f.get("window_hours", 3))))
    return max(since, now - age_limit(f))


def _google_allows(cfg: Config, query: str) -> bool:
    """True when this search may go to Google News.

    With google_news.groups set, only those keyword groups are sent there.
    Official site: queries listed under google_news.extra_queries still run.
    An empty groups list keeps the old behaviour: every search.
    """
    gn = cfg.settings.get("google_news") or {}
    groups = set(gn.get("groups") or [])
    if not groups:
        return True
    if query in set(gn.get("extra_queries") or []):
        return True
    return any(group in groups for _, group in cfg.term_groups().get(query.lower(), ()))


def _keep_found(store: Store, got: list, key: str, dry_run: bool) -> None:
    """Remember that one search finished. Links are not kept for a later run."""
    if dry_run or not key:
        return
    store.note_search(key)


def discover_all(cfg: Config, store: Store, queries, ua: str, sources: set[str] | None = None,
                 feeds_since: dt.datetime | None = None, dry_run: bool = False) -> list[discover.Candidate]:
    """sources: None = use whatever settings.yml enables; otherwise a set of
    'google', 'searxng', 'feeds' that overrides the enabled flags."""
    s = cfg.settings

    def use(name: str, enabled: bool) -> bool:
        return enabled if sources is None else name in sources

    gn = s.get("google_news", {})
    google_enabled = use("google", gn.get("enabled", True))
    sx = dict(s.get("searxng", {}))
    sx_enabled = use("searxng", sx.get("enabled", False))
    sx_tiers = set(sx.get("tiers") or ["all", "hindi"])
    sx_queries = [query for query in queries if query[1] in sx_tiers]
    sx_limit = int(sx.get("max_queries_per_run") or 0)
    if sx_limit > 0:
        sx_queries = sx_queries[:sx_limit]

    if not sx_enabled and sources is None:
        log.info("searxng: off (set searxng.enabled: true in settings.yml to use it)")
    elif sx_enabled and sx_queries:
        ok, msg, _ = discover.searxng_check(sx, ua)
        if not ok:
            log.warning("SearXNG skipped this run: %s", msg)
            sx_enabled = False
            sx_queries = []

    sx_workers = min(max(1, int(sx.get("workers", 1))), len(sx_queries)) if sx_enabled and sx_queries else 0
    sx_batches = []
    if sx_workers:
        batch_size = math.ceil(len(sx_queries) / sx_workers)
        sx_batches = [sx_queries[i:i + batch_size] for i in range(0, len(sx_queries), batch_size)]

    google_queries = queries
    if google_enabled and sx_enabled and not gn.get("run_with_searxng", False):
        google_queries = [query for query in queries if query[1] not in sx_tiers]
    elif not google_enabled:
        google_queries = []
    gn_groups = set(gn.get("groups") or [])
    if google_queries and gn_groups:
        before = len(google_queries)
        google_queries = [q for q in google_queries if _google_allows(cfg, q[0])]
        log.info("google news: %d searches in %d groups (of %d keyword searches this run)",
                 len(google_queries), len(gn_groups), before)
    gn_limit = int(gn.get("max_queries_per_run") or 0)
    if gn_limit > 0:
        google_queries = google_queries[:gn_limit]

    if google_queries and sx_enabled and sx_queries:
        log.info("search routing: Google News %d queries and SearXNG %d queries (%d workers); running in parallel",
                 len(google_queries), len(sx_queries), sx_workers)
    elif sx_enabled and sx_queries:
        log.info("search routing: SearXNG handles all %d queries with %d workers; Google News is fallback",
                 len(sx_queries), sx_workers)

    def search_google() -> tuple[list[discover.Candidate], list[str]]:
        found: list[discover.Candidate] = []
        searched: list[str] = []
        started = time.time()
        for i, (q, tier, lang, when, since) in enumerate(google_queries, 1):
            if i % 25 == 0:  # long runs are silent otherwise
                left = (time.time() - started) / i * (len(google_queries) - i)
                log.info("google news: %d/%d searches, %d links so far, about %d min left",
                         i, len(google_queries), len(found), round(left / 60))
            try:
                got = discover.from_google_news(q, ua, when, lang, tier)
                for g in got:
                    g.extra["since"] = since
                searched.append(f"{lang}|{q}")
                found += got
                _keep_found(store, got, f"{lang}|{q}", dry_run)
                log.debug("google news %-40s -> %d", q, len(got))
            except Exception as e:
                log.warning("google news query failed [%s]: %s", q, e)
            time.sleep(gn.get("delay_sec", 2))
        log.info("google news found %d links", len(found))
        return found, searched

    sx_completed = 0
    sx_started = time.time()
    sx_progress_lock = threading.Lock()

    def search_searxng(batch) -> list[discover.Candidate]:
        nonlocal sx_completed
        found: list[discover.Candidate] = []
        for q, tier, lang, _, since in batch:
            try:
                got = discover.from_searxng(q, sx, ua, tier, lang)
                for g in got:
                    g.extra["since"] = since
                found += got
                _keep_found(store, got, f"{lang}|{q}", dry_run)
                log.debug("searxng %-40s -> %d", q, len(got))
            except Exception as e:
                log.warning("searxng query failed [%s]: %s", q, e)
            with sx_progress_lock:
                sx_completed += 1
                if sx_completed % 25 == 0 or sx_completed == len(sx_queries):
                    left = (time.time() - sx_started) / sx_completed * (len(sx_queries) - sx_completed)
                    log.info("searxng: %d/%d searches, about %d min left",
                             sx_completed, len(sx_queries), round(left / 60))
            time.sleep(sx.get("delay_sec", 4))
        return found

    cands: list[discover.Candidate] = []
    max_workers = max(1, sx_workers + int(bool(google_queries)))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        google_future = pool.submit(search_google) if google_queries else None
        searxng_futures = [pool.submit(search_searxng, batch) for batch in sx_batches]
        google_candidates: list[discover.Candidate] = []
        searxng_candidates: list[discover.Candidate] = []
        if google_future:
            google_candidates, searched = google_future.result()
            for key in searched:
                store.searched(key)
        for future in searxng_futures:
            searxng_candidates.extend(future.result())
    cands.extend(searxng_candidates)
    cands.extend(google_candidates)
    if sx_queries and sx_enabled:
        log.info("searxng found %d links", len(searxng_candidates))
        if discover.SEARXNG_ENGINE_HITS:
            log.info(
                "searxng engines that returned results: %s",
                ", ".join(f"{k} ({v})" for k, v in discover.SEARXNG_ENGINE_HITS.most_common()),
            )
            discover.SEARXNG_ENGINE_HITS.clear()
        if discover.SEARXNG_PROBLEMS:
            log.warning(
                "searxng engines not answering (times): %s. If one keeps failing, "
                "list only the engines that work in searxng.engines in settings.yml",
                ", ".join(f"{k} x{v}" for k, v in discover.SEARXNG_PROBLEMS.most_common()),
            )
            discover.SEARXNG_PROBLEMS.clear()

    for feed in (s.get("feeds") or []) if use("feeds", True) else []:
        try:
            got = discover.from_feed(feed["name"], feed["url"], ua, store, feed.get("keep_all", False),
                                     feed.get("tier", "feed"), feed.get("global", False))
            for g in got:
                g.extra["since"] = feeds_since
                if feed.get("needs_title_keyword"):
                    g.extra["needs_title_keyword"] = True
            cands += got
            log.debug("feed %-40s -> %d", feed["name"], len(got))
        except Exception as e:
            log.warning("feed failed [%s]: %s", feed["name"], e)

    # Same link found by several queries -> keep the first (higher tier comes first).
    unique, by_url = [], {}
    for c in cands:
        if not c.url:
            continue
        key = clean_url(c.url)
        existing = by_url.get(key)
        if existing:
            if c.extra.get("global"):
                existing.extra["global"] = True
            continue
        by_url[key] = c
        unique.append(c)
    log.info("discovered %d links (%d unique)", len(cands), len(unique))
    return unique


def run(cfg: Config, force_tiers: list[str] | None = None, dry_run: bool = False,
        sources: set[str] | None = None) -> Counter:
    s = cfg.settings
    store = Store(cfg.path("data_dir") / "crawler.db")
    fetcher = Fetcher(s["fetch"])
    rel = Relevance(cfg)
    fcfg = s.get("filter", {})
    max_attempts = s["fetch"].get("max_attempts", 2)
    out_dir = cfg.path("output_dir")
    ua = s["fetch"]["user_agent"]
    counts: Counter = Counter()

    started_at = dt.datetime.now(dt.timezone.utc)
    queries, due = pick_queries(cfg, store, force_tiers)
    if sources is not None:
        log.info("sources this run: %s", ", ".join(sorted(sources)))
    feeds_since = run_since(cfg, store)
    log.info("looking back to %s for feeds; searches: since each one last ran (at least %s hours)",
             feeds_since.astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%d %b %H:%M IST"),
             fcfg.get("window_hours", 3))
    cands = discover_all(cfg, store, queries, ua, sources, feeds_since, dry_run)
    # Links found on an earlier run are not fetched later. Only this run's
    # results, and only those inside the age limit, are downloaded.
    discarded = store.queue_clear()
    if discarded and not dry_run:
        log.info("discarded %d links left from an earlier run", discarded)

    # ---------- cheap checks before fetching anything ----------
    todo = []
    vcfg = s.get("versions", {})
    rechecks = []   # known articles to download again, in case a new version came out
    for c in cands:
        if store.is_done(c.url, max_attempts):
            prev = None
            if vcfg.get("enabled", True) and len(rechecks) < int(vcfg.get("max_per_run", 100)):
                prev = store.recheck_due(c.url, float(vcfg.get("recheck_hours", 12)), float(vcfg.get("recheck_days", 3)))
            if prev:
                c.extra["recheck"] = prev
                rechecks.append(c)
            else:
                counts["already_seen"] += 1
                if not dry_run:
                    store.queue_drop(c.url)
            continue
        if rel.too_old(c.published, c.extra.get("since")):
            counts["old"] += 1
            if not dry_run:
                store.record(c.url, "old", c.title)
            continue
        c.title = html.unescape(c.title or "")
        neg = rel.negative_hit(c.title)
        if neg:
            counts["filtered"] += 1
            if not dry_run:
                store.record(c.url, "filtered", c.title, f"negative keyword: {neg}")
            continue
        junk = rel.junk_title(c.title)
        if junk:
            counts["junk_title"] += 1
            if not dry_run:
                store.record(c.url, "filtered", c.title, f"junk headline: {junk}")
            continue
        lang = rel.language_problem(c.title, c.summary or "")
        if lang:
            counts["not_english"] += 1
            if not dry_run:
                store.record(c.url, "filtered", c.title, lang)
            continue
        host = c.source_host or urlsplit(c.url).netloc
        if cfg.is_blocked(host):
            counts["blocked_site"] += 1
            if not dry_run:
                store.record(c.url, "filtered", c.title, f"blocked site: {host}")
            continue
        todo.append(c)

    # Catch-all section feeds: only headlines that already contain a keyword.
    kept = []
    for c in todo:
        c.extra["title_hit"] = bool(rel.matched(f"{c.title} {c.summary}")) or c.keep_all
        if c.extra.get("needs_title_keyword") and not c.extra["title_hit"]:
            counts["skipped_no_keyword"] += 1
            if not dry_run:
                store.record(c.url, "filtered", c.title, "section feed item without a keyword in the headline")
            continue
        kept.append(c)
    todo = kept

    # Fetch the most promising links first: official feeds, headline already
    # contains a keyword, direct URLs before Google News redirects, NPCI core
    # searches, then newest first.
    tier_rank = {"hot": 0, "all": 1, "feed": 2, "hindi": 3}
    todo.sort(key=lambda c: (not c.keep_all, not c.extra["title_hit"], "news.google.com" in c.url,
                             tier_rank.get(c.tier, 5), -(c.published.timestamp() if c.published else 0)))

    # Deduplicate near-identical headlines before downloading so duplicate URLs
    # from multiple searches or aggregators don't waste fetch/decode slots.
    title_sim = float(fcfg.get("title_similarity", 0.85))
    sim_window = int(fcfg.get("similarity_window_days", 3))
    deduped_todo = []
    batch_titles: list[tuple[str, str]] = []
    for c in todo:
        dup = store.similar_title(c.title, title_sim, sim_window) if c.title else None
        if not dup and c.title:
            nt = norm_title(c.title)
            if len(nt) >= 20:
                for other_url, other_nt in batch_titles:
                    if titles_similar(nt, other_nt, title_sim):
                        dup = other_url
                        break
                if not dup:
                    batch_titles.append((c.url, nt))
        if dup:
            counts["duplicate"] += 1
            if not dry_run:
                store.record(c.url, "duplicate", c.title, f"same story as {dup}")
            continue
        deduped_todo.append(c)
    todo = deduped_todo

    if dry_run:
        for c in todo:
            mark = "+" if c.extra.get("title_hit") else "?"
            log.info("[dry-run] %s %s  (%s)", mark, c.title, c.source_name or c.source_host or c.found_via)
        counts["would_fetch"] = len(todo)
        counts["would_recheck"] = len(rechecks)
        log.info("[dry-run] '+' = headline has a keyword; '?' = decided after reading the article")
        log.info("[dry-run] summary: %s", dict(counts))
        return counts

    todo += rechecks

    # ---------- fetch, extract, filter, save ----------
    # Downloads run in parallel threads (still polite per site); checking
    # and saving stay on this thread, in the order above.
    workers = max(1, int(s["fetch"].get("workers", 1)))
    decode_gate = threading.Semaphore(max(1, int(s["fetch"].get("google_decode_workers", 1))))
    started = time.time()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_download, c, cfg, fetcher, decode_gate) for c in todo]
        for i, (c, fut) in enumerate(zip(todo, futures), 1):
            if i % 50 == 0:
                left = (time.time() - started) / i * (len(todo) - i)
                log.info("articles: %d/%d done, about %d min left", i, len(todo), round(left / 60))
            try:
                if c.extra.get("recheck"):
                    _recheck(c, fut.result(), cfg, store, rel, fcfg, out_dir, counts)
                else:
                    _process(c, cfg, store, fetcher, rel, fcfg, out_dir, counts, fut.result())
            except Exception as e:  # never let one bad page stop the run
                log.exception("unexpected error on %s", c.url)
                if c.extra.get("recheck"):
                    counts["recheck_error"] += 1   # the saved article's record stays as it was
                else:
                    store.record(c.url, "failed", c.title, f"unexpected: {e.__class__.__name__}")
                    counts["failed"] += 1

    for tier in due:
        store.mark_tier_run(tier)
    if not sources or "google" in sources:
        store.searched("_crawl")
    store.commit_searched(started_at)
    store.commit_feed_cache()
    log.info("run finished: %s", dict(counts))
    return counts


def _download(c, cfg, fetcher, decode_gate) -> dict:
    """Network part of one article (runs in a worker thread): decode the
    Google News link, check robots.txt, download and extract the page."""
    saved_url = ""
    if c.extra.get("recheck"):   # the saved file already knows the real address
        saved_url = str(_read_saved(c.extra["recheck"]["saved_path"])[0].get("url") or "")
    if saved_url and "news.google.com" not in saved_url:
        url = saved_url
    elif "news.google.com" in c.url:
        with decode_gate:
            url = fetcher.resolve_google_news(c.url)
    else:
        url = c.url
    net = {"url": url, "allowed": True, "page": None}
    if url and not cfg.is_blocked(urlsplit(url).netloc):
        net["allowed"] = fetcher.allowed(url)
        if net["allowed"]:
            net["page"] = fetcher.fetch(url)
    return net


def _process(c, cfg, store, fetcher, rel, fcfg, out_dir, counts, net=None):
    original = c.url
    if net is None:  # called without the parallel download step (re-fetch)
        net = _download(c, cfg, fetcher, threading.Semaphore(1))
    url = net["url"]
    if not url:
        # Keep the headline (with Google's link) rather than lose the story.
        log.debug("could not decode Google News link for: %s", c.title)
        c.summary = c.summary or "_Could not resolve the article link; open the Google News link above._"
        url = original
        page_override = {"ok": False, "error": "Google News link could not be decoded"}
    else:
        page_override = None

    if page_override is None and cfg.is_blocked(urlsplit(url).netloc):
        _rec(store, original, url, "filtered", c.title, f"blocked site: {urlsplit(url).netloc}")
        counts["blocked_site"] += 1
        return

    # The real article URL may already be known from another source.
    if url != original and store.is_done(url, 1):
        store.record(original, "duplicate", c.title, "same article already handled")
        counts["duplicate"] += 1
        return

    dup = store.similar_title(c.title, fcfg.get("title_similarity", 0.85), fcfg.get("similarity_window_days", 3))
    if dup:
        for u in {original, url}:
            store.record(u, "duplicate", c.title, f"same story as {dup}")
        counts["duplicate"] += 1
        return

    if page_override is None and not net["allowed"]:
        for u in {original, url}:
            store.record(u, "blocked", c.title, "robots.txt disallows")
        counts["blocked"] += 1
        return

    page = page_override or net["page"] or {"ok": False, "error": "not downloaded"}
    if not c.published:
        # Undated search results (often SearXNG): use the page's own date,
        # which usually has no time: count it as the end of that day.
        # No date anywhere means we can't tell it is new, so it is dropped.
        page_date = _ist_end_of_day(str(page.get("date") or ""))
        if page_date is None:
            _rec(store, original, url, "filtered", c.title, "no date on the article or its page")
            counts["no_date"] += 1
            return
        if rel.too_old(page_date, c.extra.get("since")):
            _rec(store, original, url, "old", c.title, f"page dated {page['date']}")
            counts["old"] += 1
            return
    text = page.get("text", "") if page.get("ok") else ""
    title = c.title or html.unescape(page.get("title") or "")
    lang = rel.language_problem(title, text)
    if lang:
        _rec(store, original, url, "filtered", title, lang)
        counts["not_english"] += 1
        return
    body_for_match = " ".join([title, c.summary, text])

    # Keyword relevance: one keyword, or general finance words from
    # enough different weak_terms lines.
    matched = rel.matched(body_for_match)
    problem = rel.context_problem(body_for_match, matched) if matched else None
    if problem:
        matched = []  # the only "match" was an ambiguous word without context
    weak = rel.weak_hits(body_for_match)
    weak_ok = len(weak) >= rel.weak_needed
    if not c.keep_all and not matched and not weak_ok:
        _rec(store, original, url, "filtered", title, problem or "no keyword match")
        counts["filtered"] += 1
        return
    neg = rel.negative_hit(body_for_match)
    if neg:
        _rec(store, original, url, "filtered", title, f"negative keyword: {neg}")
        counts["filtered"] += 1
        return

    # Full article or only headline/summary?
    words = rel.word_count(text)
    if page.get("ok") and words >= fcfg.get("min_words", 150):
        status, body = "full", text
    elif matched or weak_ok or c.keep_all:
        reason = page.get("error") or f"only {words} words extracted (paywall or video page?)"
        if not fcfg.get("save_partial", True):
            # Full text only: nothing is saved. "failed" lets a later run try this link again,
            # up to fetch.max_attempts times.
            _rec(store, original, url, "failed", title, f"no full text: {reason}")
            counts["no_full_text"] += 1
            return
        status = "partial"
        body = "\n\n".join(x for x in [c.summary, text] if x) or "_Only the headline was available._"
        body += f"\n\n_Note: full text not saved ({reason})._"
    else:
        _rec(store, original, url, "failed", title, page.get("error", "no text"))
        counts["failed"] += 1
        return

    final_url = page.get("final_url") or url
    host = urlsplit(final_url).netloc
    if host.endswith("news.google.com") and c.source_host:
        host = c.source_host  # undecoded Google link: report the real publisher
    source_type = cfg.domain_type(host)
    published = c.published.isoformat() if c.published else (page.get("date") or None)
    found = contacts.extract(body_for_match, host) if cfg.settings.get("contacts", {}).get("enabled", True) else []
    business_lines = rel.business_lines(body_for_match)
    impact_areas = rel.impact_areas(body_for_match)
    domain = taxonomy.primary_domain(
        title=title,
        business_lines=business_lines,
        impact_areas=impact_areas,
        is_global=bool(c.extra.get("global")),
        source_type=source_type,
        has_scam_contact=any(item.get("category") == "scam_reported" for item in found),
    )
    meta = {
        "title": title,
        "domain": domain,
        "source": c.source_name or page.get("sitename") or host,
        "source_domain": host,
        "source_type": source_type,
        "url": final_url,
        "published": published,
        "fetched": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "author": page.get("author") or None,
        "matched_keywords": matched[:10],
        "weak_matches": weak[:10] if not matched else None,
        "npci_mentioned": rel.npci_mentioned(body_for_match),
        "npci_entities": rel.npci_entities(body_for_match),
        "npci_business_lines": business_lines,
        "impact_areas": impact_areas,
        "tier": rel.best_tier(matched) or c.tier,
        "global": True if c.extra.get("global") else None,
        "contacts": found or None,
        "found_via": c.found_via,
        "query": c.query,
        "status": status,
        "words": words,
    }
    path = save_article(out_dir, meta, body)
    _rec(store, original, final_url, "saved" if status == "full" else "partial", title, "", str(path))
    counts["saved_full" if status == "full" else "saved_partial"] += 1
    log.info("saved [%s] %s", status, title[:90])


def _read_saved(path: str) -> tuple[dict, str]:
    """Front matter and body of a saved article ({} and "" if it can't be read)."""
    import yaml
    try:
        parts = Path(path).read_text(encoding="utf-8").split("---\n", 2)
        return (yaml.safe_load(parts[1]) or {}), (parts[2] if len(parts) == 3 else "")
    except (OSError, IndexError, yaml.YAMLError):
        return {}, ""


def _recheck(c, net, cfg, store, rel, fcfg, out_dir, counts, force=False):
    """A saved article was seen again. If its text has changed, save the new
    version as an extra file ("-v2"). The old file is never changed or deleted,
    and a failed or unreadable download never changes the article's record."""
    store.queue_drop(c.url)
    prev = c.extra["recheck"]
    old_path = prev["saved_path"]
    meta, old_body = _read_saved(old_path)
    page = net.get("page") or {}
    text = page.get("text", "") if page.get("ok") else ""
    words = rel.word_count(text)
    if not meta or words < fcfg.get("min_words", 150):
        store.mark_checked(old_path)
        counts["recheck_unreadable"] += 1
        return
    if not force:
        threshold = float(cfg.settings.get("versions", {}).get("similarity_below", 0.95))
        same = difflib.SequenceMatcher(None, old_body.split()[:3000], text.split()[:3000], autojunk=False).ratio()
        if same >= threshold:
            store.mark_checked(old_path)
            counts["recheck_unchanged"] += 1
            return
    published = meta.get("published") or page.get("date")
    if not published:   # an article without a date is never kept
        store.mark_checked(old_path)
        counts["no_date"] += 1
        return

    title = str(meta.get("title") or c.title)
    host = str(meta.get("source_domain") or "")
    body_for_match = " ".join([title, text])
    matched = rel.matched(body_for_match)
    if matched and rel.context_problem(body_for_match, matched):
        matched = []
    weak = rel.weak_hits(body_for_match)
    version = int(prev["version"]) + 1
    try:
        previous = Path(old_path).relative_to(out_dir).as_posix()
    except ValueError:
        previous = str(old_path)
    business_lines = rel.business_lines(body_for_match)
    impact_areas = rel.impact_areas(body_for_match)
    found_contacts = (contacts.extract(body_for_match, host)
                      if cfg.settings.get("contacts", {}).get("enabled", True) else None) or None
    domain = taxonomy.primary_domain(
        title=title,
        business_lines=business_lines,
        impact_areas=impact_areas,
        is_global=bool(meta.get("global")),
        source_type=str(meta.get("source_type") or ""),
        has_scam_contact=any(item.get("category") == "scam_reported" for item in (found_contacts or ())),
    )
    meta.update({
        "domain": domain,
        "published": published,
        "fetched": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "matched_keywords": matched[:10],
        "weak_matches": weak[:10] if not matched else None,
        "npci_mentioned": rel.npci_mentioned(body_for_match),
        "npci_entities": rel.npci_entities(body_for_match),
        "npci_business_lines": business_lines,
        "impact_areas": impact_areas,
        "contacts": found_contacts,
        "status": "full",
        "words": words,
        "version": version,
        "previous_version": previous,
    })
    path = save_article(out_dir, meta, text, version=version)
    store.new_version(old_path, str(path), version)
    counts["new_versions"] += 1
    log.info("new version %d saved: %s", version, title[:90])


def _rec(store, original, url, status, title, reason, saved_path=""):
    for u in {original, url}:
        store.record(u, status, title, reason, saved_path)


def refetch_partial(cfg: Config, only_undecoded: bool = True) -> Counter:
    """Try again for articles saved as headline-only ("partial").

    By default only those whose Google News link could not be decoded
    (the bug fixed in Dec 2026). If the article can now be read in full, the
    full text is saved as a new version; the headline-only file is kept.
    """
    import yaml
    from pathlib import Path

    s = cfg.settings
    store = Store(cfg.path("data_dir") / "crawler.db")
    fetcher = Fetcher(s["fetch"])
    rel = Relevance(cfg)
    fcfg = s.get("filter", {})
    out_dir = cfg.path("output_dir")
    counts: Counter = Counter()

    rows = store.db.execute(
        "SELECT url_hash, url, title, saved_path FROM links WHERE status='partial' AND saved_path != ''"
    ).fetchall()
    seen_paths = set()
    for h, url, title, saved_path in rows:
        if saved_path in seen_paths:  # same article recorded under two links
            store.db.execute("DELETE FROM links WHERE url_hash=?", (h,))
            continue
        seen_paths.add(saved_path)
        path = Path(saved_path)
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        if only_undecoded and "Google News link could not be decoded" not in text:
            continue
        try:
            meta = yaml.safe_load(text.split("---", 2)[1]) or {}
        except Exception:
            meta = {}
        published = None
        if meta.get("published"):
            try:
                published = dt.datetime.fromisoformat(str(meta["published"]))
            except ValueError:
                pass
        c = discover.Candidate(
            url=meta.get("url") or url,
            title=meta.get("title") or title,
            published=published,
            source_name=meta.get("source", ""),
            source_host=meta.get("source_domain", ""),
            found_via=meta.get("found_via", ""),
            query=meta.get("query", ""),
            tier=meta.get("tier", ""),
        )
        c.extra["recheck"] = {"saved_path": saved_path, "version": int(meta.get("version") or 1)}
        try:
            net = _download(c, cfg, fetcher, threading.Semaphore(1))
            _recheck(c, net, cfg, store, rel, fcfg, out_dir, counts, force=True)
        except Exception:
            log.exception("unexpected error re-fetching %s", c.url)
            counts["recheck_error"] += 1
    store.db.commit()
    log.info("re-fetch finished: %s", dict(counts))
    return counts


def refresh_contacts(cfg: Config) -> Counter:
    """Re-read every saved article and update its `contacts:` field with the
    current rules. Only that field changes; the article text is untouched."""
    import yaml
    counts: Counter = Counter()
    raw = cfg.path("output_dir") / "raw"
    for path in sorted(raw.rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        parts = text.split("---\n", 2) if text.startswith("---\n") else None
        if not parts or len(parts) < 3:
            counts["skipped"] += 1
            continue
        meta = yaml.safe_load(parts[1]) or {}
        found = contacts.extract(parts[2], str(meta.get("source_domain") or ""))
        if (meta.get("contacts") or []) == found:
            counts["unchanged"] += 1
            continue
        if found:
            meta["contacts"] = found
        else:
            meta.pop("contacts", None)
        front = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False, width=1000).strip()
        path.write_text(f"---\n{front}\n---\n{parts[2]}", encoding="utf-8")
        counts["updated"] += 1
    log.info("contacts refreshed: %s", dict(counts))
    return counts
