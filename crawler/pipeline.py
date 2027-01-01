"""One crawler run: discover -> dedupe -> fetch -> extract -> filter -> save."""
from __future__ import annotations

import datetime as dt
import html
import logging
import math
import queue
import threading
import time
import difflib
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from itertools import chain
from pathlib import Path
from urllib.parse import urlsplit

from . import contacts, discover, taxonomy
from .config import TIERS, Config
from .fetch import HUMAN_CHECK, Fetcher
from .relevance import Relevance, age_limit
from .save import find_saved, save_article
from .store import Store, clean_url, norm_title, titles_similar, url_hash

log = logging.getLogger("crawler")


def pick_queries(cfg: Config, store: Store, force_tiers: list[str] | None, cut_short: dt.datetime | None = None):
    """Return all queries and the active pools, or only explicitly selected pools.

    cut_short: when an interrupted run started. Searches finished since then are
    left out if they are under an hour old: their links are in the queue."""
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

    if cut_short:
        recent = max(cut_short, dt.datetime.now(dt.timezone.utc) - RESUME_SKIP_SEARCHES)
        before = len(queries)
        queries = [q for q in queries if (store.last_searched(f"{q[2]}|{q[0]}") or recent) <= recent]
        log.info("skipping %d searches the interrupted run had just finished", before - len(queries))

    log.info("search pools this run: %s (%d queries)", ", ".join(due) or "none", len(queries))
    day_ago = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)
    catching_up = sum(q[4] < day_ago for q in queries)
    if catching_up:
        log.info("%d searches last worked over a day ago and look back further", catching_up)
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


def search_range(sx: dict, since: dt.datetime | None) -> str:
    """SearXNG's time_range for one search: a search that must look back over a day asks for the past week
    (there is nothing between "day" and "week"); what is older than `since` is dropped afterwards."""
    usual = sx.get("time_range", "day")
    over_a_day = since is not None and dt.datetime.now(dt.timezone.utc) - since > dt.timedelta(days=1)
    return "week" if usual == "day" and over_a_day else usual


RESUME_MAX_TRIES = 3         # runs that may start again on a leftover link before it is given up
RESUME_SKIP_SEARCHES = dt.timedelta(hours=1)    # after an interruption, searches this recent are not repeated
GOOGLE_MAX_FAILURES = 5      # in a row: Google is refusing, more requests only prolong it
RETRY_TRIAL = 50             # failed SearXNG searches retried before judging whether to retry the rest
RETRY_MIN_ANSWERED = 0.1     # the rest is retried only if at least this share of them was answered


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


def _keep_found(store: Store, got: list, key: str, dry_run: bool, max_attempts: int = 2) -> None:
    """Remember the links of one finished search, then that it finished, so an interrupted run loses neither.
    Fixed feeds have no key: they are read again on every run."""
    if dry_run:
        return
    store.queue_put(got, max_attempts)
    if key:
        store.note_search(key)


def discover_all(cfg: Config, store: Store, queries, ua: str, sources: set[str] | None = None,
                 feeds_since: dt.datetime | None = None, dry_run: bool = False,
                 on_found=None, failed_feeds: list[str] | None = None) -> list[discover.Candidate]:
    """sources : None = use whatever settings.yml enables; otherwise a set of
    'google', 'searxng', 'feeds' that overrides the enabled flags.
    on_found: told about each keyword search's links as they arrive, from the
    searching threads, so that downloading can start before searching ends.
    failed_feeds: gets the names of the feeds that could not be read."""
    s = cfg.settings
    max_attempts = s["fetch"].get("max_attempts", 2)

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
        # Dealt out like cards, so the workers together go through the list in order (hot terms first)
        # and the first searches to need the Google News backup are the important ones.
        sx_batches = [sx_queries[i::sx_workers] for i in range(sx_workers)]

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

    def announce(got) -> None:
        for g in got if on_found else []:
            try:
                on_found(g)
            except Exception as e:  # an early download is only a head start: never fail the search over it
                log.debug("early download not started for %s: %s", g.url, e)

    def search_google() -> tuple[list[discover.Candidate], list[str]]:
        """The one place that talks to Google News, one search at a time: first its own list, then the
        searches SearXNG could not answer, as they come in while SearXNG is still running."""
        failures = 0
        found: list[discover.Candidate] = []
        searched: list[str] = []
        started = time.time()
        for i, (q, tier, lang, when, since) in enumerate(chain(google_queries, iter(backup.get, None)), 1):
            if i % 25 == 0:  # long runs are silent otherwise
                known = max(i, len(google_queries) + len(backed_up))
                left = (time.time() - started) / i * (known - i)
                log.info("google news: %d/%d searches%s, %d links so far, about %d min left", i, known,
                         " asked for so far" if sx_completed < len(sx_queries) else "", len(found), round(left / 60))
            try:
                got = discover.from_google_news(q, ua, when, lang, tier)
                for g in got:
                    g.extra["since"] = since
                announce(got)
                searched.append(f"{lang}|{q}")
                failures = 0
                found += got
                _keep_found(store, got, f"{lang}|{q}", dry_run, max_attempts)
                log.debug("google news %-40s -> %d", q, len(got))
            except Exception as e:
                log.warning("google news query failed [%s]: %s", q, e)
                failures += 1
                if failures >= GOOGLE_MAX_FAILURES:
                    log.warning("google news: %d failures in a row, stopping after %d of %d searches",
                                failures, i, len(google_queries) + len(backed_up))
                    google_stopped.set()
                    break
            time.sleep(gn.get("delay_sec", 2))
        log.info("google news found %d links", len(found))
        return found, searched

    sx_completed = 0
    sx_started = time.time()
    sx_progress_lock = threading.Lock()
    unanswered = 0               # searches no engine behind SearXNG answered
    backup: queue.Queue = queue.Queue()     # of those, the ones handed to Google News; None = no more
    backed_up: list = []
    google_stopped = threading.Event()
    google_own = {q[:3] for q in google_queries}
    backup_limit = int(gn.get("fallback_max_queries") or 0)
    left_over: list = []         # the unanswered searches Google News does not get: SearXNG is asked once more
    retried = recovered = 0
    retry_stopped = threading.Event()

    def back_up(query) -> None:
        """Hand a search no engine answered to Google News, within its groups and its limit."""
        nonlocal unanswered
        own = query[:3] in google_own
        allowed = google_enabled and not own and _google_allows(cfg, query[0])
        with sx_progress_lock:
            unanswered += 1
            if allowed and not google_stopped.is_set() and (backup_limit <= 0 or len(backed_up) < backup_limit):
                backed_up.append(query)
                backup.put(query)
            elif not own:
                left_over.append(query)

    def ask_searxng(query, found: list[discover.Candidate]) -> None:
        q, tier, lang, _, since = query
        got = discover.from_searxng(q, {**sx, "time_range": search_range(sx, since)}, ua, tier, lang)
        for g in got:
            g.extra["since"] = since
        announce(got)
        found += got
        _keep_found(store, got, f"{lang}|{q}", dry_run, max_attempts)
        log.debug("searxng %-40s -> %d", q, len(got))

    def retry_searxng(batch) -> list[discover.Candidate]:
        """Ask once more, after all other searches: Bing often fails for a moment only. If hardly any of
        the first RETRY_TRIAL is answered, stop: the engine is down or limiting us."""
        nonlocal retried, recovered
        found: list[discover.Candidate] = []
        for query in batch:
            if retry_stopped.is_set():
                break
            answered = True
            try:
                ask_searxng(query, found)
            except Exception as e:
                answered = False
                log.debug("searxng: still no answer [%s]: %s", query[0], e)
            with sx_progress_lock:
                retried += 1
                recovered += answered
                if retried == RETRY_TRIAL and recovered < RETRY_TRIAL * RETRY_MIN_ANSWERED:
                    retry_stopped.set()
                elif retried % 100 == 0:
                    log.info("searxng: %d/%d failed searches retried, %d answered", retried, len(left_over), recovered)
            time.sleep(sx.get("delay_sec", 4))
        return found

    def search_searxng(batch) -> list[discover.Candidate]:
        nonlocal sx_completed
        found: list[discover.Candidate] = []
        for query in batch:
            q = query[0]
            try:
                ask_searxng(query, found)
            except Exception as e:
                back_up(query)
                if isinstance(e, discover.NoEngineAnswered):
                    log.debug("searxng: no engine answered [%s]: %s", q, e)
                else:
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
    use_google = bool(google_queries) or (google_enabled and bool(sx_batches))
    max_workers = max(1, sx_workers + int(use_google))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        google_future = pool.submit(search_google) if use_google else None
        searxng_futures = [pool.submit(search_searxng, batch) for batch in sx_batches]
        google_candidates: list[discover.Candidate] = []
        searxng_candidates: list[discover.Candidate] = []
        try:
            for future in searxng_futures:
                searxng_candidates.extend(future.result())
        finally:
            backup.put(None)     # always, or the Google News worker would wait for ever
        if unanswered:
            log.info("searxng: %d of %d searches had no results and a failed engine; %d of them handed to Google News",
                     unanswered, len(sx_queries), len(backed_up))
        if left_over and sx.get("retry_failed", True):
            log.info("searxng: trying the other %d failed searches once more", len(left_over))
            links = 0
            for future in [pool.submit(retry_searxng, left_over[i::sx_workers]) for i in range(sx_workers)]:
                got = future.result()
                links += len(got)
                searxng_candidates.extend(got)
            log.info("searxng: retried %d failed searches, %d now answered (%d links)", retried, recovered, links)
            if retry_stopped.is_set():
                log.warning("searxng: hardly any retry was answered, so the last %d were not tried; "
                            "the search engine may be down or limiting us", len(left_over) - retried)
        if google_future:
            google_candidates, searched = google_future.result()
            for key in searched:
                store.searched(key)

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
            _keep_found(store, got, "", dry_run, max_attempts)
            cands += got
            log.debug("feed %-40s -> %d", feed["name"], len(got))
        except Exception as e:
            log.warning("feed failed [%s]: %s", feed["name"], e)
            if failed_feeds is not None:
                failed_feeds.append(feed["name"])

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
            existing.keep_all = existing.keep_all or c.keep_all     # a search found this official item first
            if c.extra.get("since") and existing.extra.get("since"):    # the search that looks back furthest decides
                existing.extra["since"] = min(existing.extra["since"], c.extra["since"])
            continue
        by_url[key] = c
        unique.append(c)
    log.info("discovered %d links (%d unique)", len(cands), len(unique))
    return unique


class Prefetcher:
    """Starts downloading links while the searches are still running. It only
    fetches: run() still decides, in its own order, what is checked and saved,
    and downloads there whatever was not started here."""

    def __init__(self, cfg, store, rel, fetcher, pool, decode_gate, max_attempts):
        self.cfg, self.store, self.rel, self.fetcher = cfg, store, rel, fetcher
        self.pool, self.decode_gate = pool, decode_gate
        f = cfg.settings.get("filter", {})
        self.title_sim = float(f.get("title_similarity", 0.85))
        self.sim_window = int(f.get("similarity_window_days", 3))
        self.done = store.done_hashes(max_attempts)
        self.futures: dict = {}
        self.titles: list[str] = []
        self.lock = threading.Lock()

    def offer(self, c) -> None:
        """Start on a link that passes the checks run() makes before downloading. Google News links wait:
        decoding them while Google News is still being searched invites a refusal."""
        if not c.url or "news.google.com" in c.url or url_hash(c.url) in self.done:
            return
        title = html.unescape(c.title or "")
        rel = self.rel
        if (rel.too_old(c.published, c.extra.get("since")) or rel.negative_hit(title, keep_all=c.keep_all) or rel.junk_title(title)
                or rel.language_problem(title, c.summary or "")
                or self.cfg.is_blocked(c.source_host or urlsplit(c.url).netloc)):
            return
        key, nt = clean_url(c.url), norm_title(title)
        with self.lock:
            if key in self.futures:
                return
            if len(nt) >= 20:
                if self.store.similar_title(title, self.title_sim, self.sim_window) or any(
                        titles_similar(nt, other, self.title_sim) for other in self.titles):
                    return
                self.titles.append(nt)
            self.futures[key] = self.pool.submit(self._fetch, c)

    def _fetch(self, c) -> dict:
        if c.extra.get("resumed"):
            self.store.queue_try(c.url)
        return _download(c, self.cfg, self.fetcher, self.decode_gate)

    def take(self, c):
        """The download of this link: the one already started, or a new one."""
        early = None if c.extra.get("recheck") else self.futures.get(clean_url(c.url))
        return early or self.pool.submit(self._fetch, c)


def _handle(cands, cfg: Config, store: Store, rel: Relevance, fetcher: Fetcher, early: Prefetcher,
            counts: Counter, dry_run: bool = False) -> None:
    """Everything that happens to found links: the checks before downloading, then fetch, extract, filter, save."""
    s = cfg.settings
    fcfg = s.get("filter", {})
    max_attempts = s["fetch"].get("max_attempts", 2)
    out_dir = cfg.path("output_dir")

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
                if rel.too_old(c.published):
                    store.record(c.url, "old", c.title)
                else:   # old for this search only: one that failed until now may still need it in a later run
                    store.queue_drop(c.url)
            continue
        c.title = html.unescape(c.title or "")
        neg = rel.negative_hit(c.title, keep_all=c.keep_all)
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
    # Other publishers of a story found in this run are its spares: they are
    # tried only if the first cannot be read, and keep their place in the queue until then.
    title_sim = float(fcfg.get("title_similarity", 0.85))
    sim_window = int(fcfg.get("similarity_window_days", 3))
    deduped_todo = []
    batch_titles: list[tuple[str, str]] = []
    max_spares = 0 if dry_run else int(fcfg.get("spares_per_story", 3))
    spares: dict[str, list] = {}

    def duplicate(c, of: str) -> None:
        counts["duplicate"] += 1
        if not dry_run:
            store.record(c.url, "duplicate", c.title, f"same story as {of}")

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
                elif max_spares:
                    spares.setdefault(dup, []).append(c)
                    continue
        if dup:
            duplicate(c, dup)
            continue
        deduped_todo.append(c)
    todo = deduped_todo
    for url, others in spares.items():
        others.sort(key=lambda c: "news.google.com" in c.url)      # those need an extra, slow step
        for c in others[max_spares:]:
            duplicate(c, url)
        del others[max_spares:]

    if dry_run:
        for c in todo:
            mark = "+" if c.extra.get("title_hit") else "?"
            log.info("[dry-run] %s %s  (%s)", mark, c.title, c.source_name or c.source_host or c.found_via)
        counts["would_fetch"] = len(todo)
        counts["would_recheck"] = len(rechecks)
        log.info("[dry-run] '+' = headline has a keyword; '?' = decided after reading the article")
        log.info("[dry-run] summary: %s", dict(counts))
        return

    todo += rechecks

    # ---------- fetch, extract, filter, save ----------
    # Downloads run in parallel threads (still polite per site); checking
    # and saving stay on this thread, in the order above.
    started = time.time()
    work = deque((c, early.take(c), spares.get(c.url, []), False) for c in todo)
    i = 0
    while work:
        c, fut, others, is_spare = work.popleft()
        i += 1
        if i % 50 == 0:
            left = (time.time() - started) / i * len(work)
            log.info("articles: %d/%d done, about %d min left", i, i + len(work), round(left / 60))
        unread, saved = False, counts["saved_full"]
        try:
            if c.extra.get("recheck"):
                _recheck(c, fut.result(), cfg, store, rel, fcfg, out_dir, counts)
            else:
                unread = _process(c, cfg, store, fetcher, rel, fcfg, out_dir, counts, fut.result())
        except Exception as e:  # never let one bad page stop the run
            log.exception("unexpected error on %s", c.url)
            if c.extra.get("recheck"):
                counts["recheck_error"] += 1   # the saved article's record stays as it was
            else:
                store.record(c.url, "failed", c.title, f"unexpected: {e.__class__.__name__}")
                counts["failed"] += 1
                unread = True
        if is_spare and counts["saved_full"] > saved:
            counts["saved_from_spare"] += 1
            log.info("story saved from another publisher: %s  (%s)", c.title, c.url)
        if unread and others:
            spare = others[0]
            log.info("could not read %s (%s); trying another publisher: %s", c.url, store.outcome(c.url)[1], spare.url)
            counts["spares_tried"] += 1
            work.append((spare, early.take(spare), others[1:], True))
        else:
            status, reason = ("", "") if c.extra.get("recheck") else store.outcome(c.url)
            if status not in ("", "saved", "duplicate"):
                log.info("dropped (%s): %s  (%s)", reason or status, c.title, c.url)
            for other in others:
                duplicate(other, c.url)


def run(cfg: Config, force_tiers: list[str] | None = None, dry_run: bool = False,
        sources: set[str] | None = None) -> Counter:
    s = cfg.settings
    store = Store(cfg.path("data_dir") / "crawler.db")
    fetcher = Fetcher(s["fetch"])
    rel = Relevance(cfg)
    fcfg = s.get("filter", {})
    max_attempts = s["fetch"].get("max_attempts", 2)
    ua = s["fetch"]["user_agent"]
    counts: Counter = Counter()

    started_at = dt.datetime.now(dt.timezone.utc)
    cut_short = None if dry_run else store.run_started(started_at)
    if cut_short:       # a killed run cannot log its own end, so the next one does
        log.warning("the run started %s did not finish; %d links left",
                    cut_short.astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%d %b %H:%M IST"),
                    store.queue_count())
    # A run told which sources to use repeats every search: the other run may have used different ones.
    queries, due = pick_queries(cfg, store, force_tiers, cut_short if sources is None else None)
    if sources is not None:
        log.info("sources this run: %s", ", ".join(sorted(sources)))
    feeds_since = run_since(cfg, store)
    log.info("looking back to %s for feeds; searches: since each one last ran (at least %s hours)",
             feeds_since.astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%d %b %H:%M IST"),
             fcfg.get("window_hours", 3))
    # One pool for the whole run: downloads start while the searches are still going.
    workers = max(1, int(s["fetch"].get("workers", 1)))
    decode_gate = threading.Semaphore(max(1, int(s["fetch"].get("google_decode_workers", 1))))
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        # What an interrupted run had found but not finished comes first.
        if dry_run:
            if store.queue_count():
                log.info("[dry-run] %d links of an interrupted run are waiting", store.queue_count())
        else:
            hours = float(fcfg.get("queue_hours", 24))
            dropped = store.queue_expire(hours, RESUME_MAX_TRIES)
            if dropped:
                old = sum(too_old for _, _, too_old in dropped)
                log.warning("dropped %d leftover links: %d over %g hours old, %d after %d tries",
                            len(dropped), old, hours, len(dropped) - old, RESUME_MAX_TRIES)
                for title, url, _ in dropped:
                    log.info("dropped: %s  (%s)", title, url)
                counts["dropped"] = len(dropped)
            left = [discover.Candidate(**d) for d in store.queue_waiting()]
            if left:
                log.info("finishing %d links of an interrupted run first", len(left))
                for c in left:
                    c.extra["resumed"] = True
                counts["resumed"] = len(left)
                _handle(left, cfg, store, rel, fetcher,
                        Prefetcher(cfg, store, rel, fetcher, pool, decode_gate, max_attempts), counts)

        early = Prefetcher(cfg, store, rel, fetcher, pool, decode_gate, max_attempts)
        head_start = not dry_run and s["fetch"].get("download_while_searching", True)
        failed_feeds: list[str] = []
        cands = discover_all(cfg, store, queries, ua, sources, feeds_since, dry_run,
                             on_found=early.offer if head_start else None, failed_feeds=failed_feeds)
        _handle(cands, cfg, store, rel, fetcher, early, counts, dry_run)
        if dry_run:
            return counts
    finally:
        pool.shutdown(cancel_futures=True)

    for tier in due:
        store.mark_tier_run(tier)
    if not sources or "google" in sources:
        store.searched("_crawl")
    store.commit_searched(started_at)
    store.commit_feed_cache()
    store.run_finished()
    if failed_feeds:    # said again here, where it is seen: a dead feed otherwise goes unnoticed for weeks
        log.warning("%d of %d feeds could not be read: %s", len(failed_feeds), len(s["feeds"]), ", ".join(failed_feeds))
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


def _process(c, cfg, store, fetcher, rel, fcfg, out_dir, counts, net=None) -> bool:
    """Check one downloaded article and save it or record why not. True when the article could not be read
    (paywall, blocked, failed, no date), so another publisher's copy is worth trying. False when it is settled."""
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
        return True

    # The real article URL may already be known from another source.
    if url != original and store.is_done(url, 1):
        store.record(original, "duplicate", c.title, "same article already handled")
        counts["duplicate"] += 1
        return store.outcome(url)[0] in ("failed", "blocked")

    dup = store.similar_title(c.title, fcfg.get("title_similarity", 0.85), fcfg.get("similarity_window_days", 3))
    if dup:
        for u in {original, url}:
            store.record(u, "duplicate", c.title, f"same story as {dup}")
        counts["duplicate"] += 1
        return False

    if page_override is None and not net["allowed"]:
        for u in {original, url}:
            store.record(u, "blocked", c.title, "robots.txt disallows")
        counts["blocked"] += 1
        return True

    page = page_override or net["page"] or {"ok": False, "error": "not downloaded"}
    if page.get("error") == HUMAN_CHECK:      # before the date check: a later run may be let in
        _rec(store, original, url, "failed", c.title, HUMAN_CHECK)
        counts["human_check"] += 1
        return True
    if not c.published:
        # Undated search results (often SearXNG): use the page's own date,
        # which usually has no time: count it as the end of that day.
        # No date anywhere means we can't tell it is new, so it is dropped.
        page_date = _ist_end_of_day(str(page.get("date") or ""))
        if page_date is None:
            _rec(store, original, url, "filtered", c.title, "no date on the article or its page")
            counts["no_date"] += 1
            return True
        if rel.too_old(page_date, c.extra.get("since")):
            _rec(store, original, url, "old", c.title, f"page dated {page['date']}")
            counts["old"] += 1
            return False
    text = page.get("text", "") if page.get("ok") else ""
    title = c.title or html.unescape(page.get("title") or "")
    lang = rel.language_problem(title, text)
    if lang:
        _rec(store, original, url, "filtered", title, lang)
        counts["not_english"] += 1
        return False
    body_for_match = " ".join([title, c.summary, text])
    words = rel.word_count(text)
    site = cfg.domain_type(urlsplit(page.get("final_url") or url).netloc)
    full = bool(page.get("ok")) and words >= rel.words_needed(site, c.keep_all)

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
        return not full         # without the text, "no keyword" says nothing about the story
    neg = rel.negative_hit(title, f"{c.summary} {text}", c.keep_all)
    if neg:
        _rec(store, original, url, "filtered", title, f"negative keyword: {neg}")
        counts["filtered"] += 1
        return False

    # Only full articles are kept. "failed" lets a later run try this link again,
    # up to fetch.max_attempts times.
    if not full:
        if matched or weak_ok or c.keep_all:
            reason = page.get("error") or f"only {words} words extracted (paywall or video page?)"
            _rec(store, original, url, "failed", title, f"no full text: {reason}")
            counts["no_full_text"] += 1
        else:
            _rec(store, original, url, "failed", title, page.get("error", "no text"))
            counts["failed"] += 1
        return True
    status, body = "full", text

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
        "date_from": None if c.published else page.get("date_from") or None,    # pdf_file: an estimate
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
    path = find_saved(out_dir, title, final_url) if c.extra.get("resumed") else None
    if path:        # the interrupted run saved it, but stopped before recording that
        _rec(store, original, final_url, "saved", title, "", str(path))
        counts["already_saved"] += 1
        return False
    path = save_article(out_dir, meta, body)
    _rec(store, original, final_url, "saved", title, "", str(path))
    counts["saved_full"] += 1
    log.info("saved [%s] %s", status, title[:90])
    # Articles that only the exceptions to the rules let in, so that their worth can be judged.
    if words < rel.min_words:
        counts["kept_short_official"] += 1
        log.info("kept as a short official notice (%d words): %s", words, title)
    off_topic = rel.off_topic_word(body_for_match)
    if off_topic:
        counts["kept_despite_word"] += 1
        log.info('kept although it contains "%s": %s', off_topic, title)
    return False


def _read_saved(path: str) -> tuple[dict, str]:
    """Front matter and body of a saved article ({} and "" if it can't be read)."""
    import yaml
    try:
        parts = Path(path).read_text(encoding="utf-8").split("---\n", 2)
        return (yaml.safe_load(parts[1]) or {}), (parts[2] if len(parts) == 3 else "")
    except (OSError, IndexError, yaml.YAMLError):
        return {}, ""


def _recheck(c, net, cfg, store, rel, fcfg, out_dir, counts):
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
    if not meta or words < rel.words_needed(str(meta.get("source_type") or "")):
        store.mark_checked(old_path)
        counts["recheck_unreadable"] += 1
        return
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
