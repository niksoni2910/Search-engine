"""One crawler run: discover -> dedupe -> fetch -> extract -> filter -> save."""
from __future__ import annotations

import datetime as dt
import logging
import time
from collections import Counter
from urllib.parse import urlsplit

from . import contacts, discover
from .config import TIERS, Config
from .fetch import Fetcher
from .relevance import Relevance
from .save import save_article
from .store import Store, clean_url

log = logging.getLogger("crawler")


def pick_queries(cfg: Config, store: Store, force_tiers: list[str] | None):
    """Return ([(query, tier, lang)], due_tiers) for the tiers that are due this run."""
    s = cfg.settings
    queries: list[tuple[str, str, str, str]] = []
    due: list[str] = []
    gn = s.get("google_news", {})
    budget = gn.get("max_queries_per_run") or 10**9
    for tier in TIERS:
        tcfg = s["tiers"].get(tier)
        if not tcfg:  # tier not configured in settings.yml -> skip
            continue
        edition = tcfg.get("edition", "en-IN")
        when = tcfg.get("when", gn.get("when", "1d"))
        if force_tiers is not None:
            if tier not in force_tiers:
                continue
        elif not store.tier_due(tier, tcfg["every_hours"]):
            continue
        tier_q = [(t.replace(" + ", " "), tier, edition, when)
                  for t in store.next_terms(tier, cfg.tier_terms(tier), tcfg["queries_per_run"])]
        if tier == "tier1":
            tier_q += [(q, "tier1", edition, when) for q in gn.get("extra_queries") or []]
        if tier == "global":
            tier_q += [(q, "global", edition, when) for q in gn.get("global_extra_queries") or []]
        # Search budget: tier1 always runs; a tier that doesn't fit waits
        # (stays due) for the next run, so busy hours spread out.
        if tier != "tier1" and force_tiers is None and len(queries) + len(tier_q) > budget:
            store._pending_cursor.pop(tier, None)
            log.info("%s postponed to the next run (search budget %d reached)", tier, budget)
            continue
        due.append(tier)
        queries += tier_q

    h = s.get("hindi", {})
    if h.get("enabled") and (
        (force_tiers is not None and "hindi" in force_tiers)
        or (force_tiers is None and store.tier_due("hindi", h.get("every_hours", 6)))
    ):
        due.append("hindi")
        queries += [(t, "hindi", "hi-IN", s.get("google_news", {}).get("when", "1d")) for t in cfg.hindi_terms]

    log.info("due this run: %s (%d queries)", ", ".join(due) or "nothing", len(queries))
    return queries, due


def discover_all(cfg: Config, store: Store, queries, ua: str, sources: set[str] | None = None) -> list[discover.Candidate]:
    """sources: None = use whatever settings.yml enables; otherwise a set of
    'google', 'searxng', 'feeds' that overrides the enabled flags."""
    s = cfg.settings
    cands: list[discover.Candidate] = []

    def use(name: str, enabled: bool) -> bool:
        return enabled if sources is None else name in sources

    gn = s.get("google_news", {})
    if use("google", gn.get("enabled", True)):
        n_before = len(cands)
        started = time.time()
        for i, (q, tier, lang, when) in enumerate(queries, 1):
            if i % 25 == 0:  # long runs are silent otherwise
                left = (time.time() - started) / i * (len(queries) - i)
                log.info("google news: %d/%d searches, %d links so far, about %d min left",
                         i, len(queries), len(cands) - n_before, round(left / 60))
            try:
                got = discover.from_google_news(q, ua, when, lang, tier)
                cands += got
                log.debug("google news %-40s -> %d", q, len(got))
            except Exception as e:
                log.warning("google news query failed [%s]: %s", q, e)
            time.sleep(gn.get("delay_sec", 2))
        log.info("google news found %d links", len(cands) - n_before)

    sx = dict(s.get("searxng", {}))
    sx["enabled"] = use("searxng", sx.get("enabled", False))
    if not sx["enabled"]:
        if sources is None:
            log.info("searxng: off (set searxng.enabled: true in settings.yml to use it)")
    elif queries:
        ok, msg, _ = discover.searxng_check(sx, ua)
        if not ok:
            log.warning("SearXNG skipped this run: %s", msg)
            sx = {}
    if sx.get("enabled"):
        n_before = len(cands)
        sx_tiers = set(sx.get("tiers") or ["tier1", "tier2", "tier3", "global", "hindi"])
        for q, tier, lang, _when in queries:
            if q.startswith("site:") or tier not in sx_tiers:
                continue
            try:
                got = discover.from_searxng(q, sx, ua, tier, lang)
                cands += got
                log.debug("searxng %-40s -> %d", q, len(got))
            except Exception as e:
                log.warning("searxng query failed [%s]: %s", q, e)
            time.sleep(sx.get("delay_sec", 4))
        log.info("searxng found %d links", len(cands) - n_before)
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
                                     feed.get("tier", "feed"))
            cands += got
            log.debug("feed %-40s -> %d", feed["name"], len(got))
        except Exception as e:
            log.warning("feed failed [%s]: %s", feed["name"], e)

    # Same link found by several queries -> keep the first (higher tier comes first).
    unique, seen = [], set()
    for c in cands:
        if not c.url:
            continue
        key = clean_url(c.url)
        if key not in seen:
            seen.add(key)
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

    queries, due = pick_queries(cfg, store, force_tiers)
    if sources is not None:
        log.info("sources this run: %s", ", ".join(sorted(sources)))
    cands = discover_all(cfg, store, queries, ua, sources)

    # ---------- cheap checks before fetching anything ----------
    todo = []
    for c in cands:
        if store.is_done(c.url, max_attempts):
            counts["already_seen"] += 1
            continue
        if rel.too_old(c.published):
            counts["old"] += 1
            if not dry_run:
                store.record(c.url, "old", c.title)
            continue
        neg = rel.negative_hit(c.title)
        if neg:
            counts["filtered"] += 1
            if not dry_run:
                store.record(c.url, "filtered", c.title, f"negative keyword: {neg}")
            continue
        host = c.source_host or urlsplit(c.url).netloc
        if cfg.is_blocked(host):
            counts["blocked_site"] += 1
            if not dry_run:
                store.record(c.url, "filtered", c.title, f"blocked site: {host}")
            continue
        todo.append(c)

    # Fetch the most promising links first: headline already contains a
    # keyword, then by tier. Matters when there are more than the cap.
    tier_rank = {"tier1": 0, "feed": 1, "tier2": 2, "npci_matrix": 3, "impact": 4, "impact_global": 5, "global": 6, "hindi": 7, "tier3": 8}
    for c in todo:
        c.extra["title_hit"] = bool(rel.matched(c.title)) or c.keep_all
    todo.sort(key=lambda c: (not c.extra["title_hit"], tier_rank.get(c.tier, 5)))

    limit = s["fetch"].get("max_articles_per_run", 60)
    if len(todo) > limit:
        log.info("%d new links; fetching the first %d this run, the rest next run", len(todo), limit)
        counts["deferred"] = len(todo) - limit
        todo = todo[:limit]

    if dry_run:
        for c in todo:
            mark = "+" if c.extra.get("title_hit") else "?"
            log.info("[dry-run] %s %s  (%s)", mark, c.title, c.source_name or c.source_host or c.found_via)
        counts["would_fetch"] = len(todo)
        log.info("[dry-run] '+' = headline has a keyword; '?' = decided after reading the article")
        log.info("[dry-run] summary: %s", dict(counts))
        return counts

    # ---------- fetch, extract, filter, save ----------
    for c in todo:
        try:
            _process(c, cfg, store, fetcher, rel, fcfg, out_dir, counts)
        except Exception as e:  # never let one bad page stop the run
            log.exception("unexpected error on %s", c.url)
            store.record(c.url, "failed", c.title, f"unexpected: {e.__class__.__name__}")
            counts["failed"] += 1

    for tier in due:
        store.mark_tier_run(tier)
    if not counts.get("deferred"):
        store.commit_feed_cache()  # otherwise re-read the feeds next run to pick up the rest
    log.info("run finished: %s", dict(counts))
    return counts


def _process(c, cfg, store, fetcher, rel, fcfg, out_dir, counts):
    original = c.url
    url = fetcher.resolve_google_news(c.url)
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

    if page_override is None and not fetcher.allowed(url):
        for u in {original, url}:
            store.record(u, "blocked", c.title, "robots.txt disallows")
        counts["blocked"] += 1
        return

    page = page_override or fetcher.fetch(url)
    text = page.get("text", "") if page.get("ok") else ""
    title = c.title or page.get("title", "")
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
        status = "partial"
        reason = page.get("error") or f"only {words} words extracted (paywall or video page?)"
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
    published = c.published.isoformat() if c.published else (page.get("date") or None)
    found = contacts.extract(body_for_match, host) if cfg.settings.get("contacts", {}).get("enabled", True) else []
    meta = {
        "title": title,
        "source": c.source_name or page.get("sitename") or host,
        "source_domain": host,
        "source_type": cfg.domain_type(host),
        "url": final_url,
        "published": published,
        "fetched": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "author": page.get("author") or None,
        "matched_keywords": matched[:10],
        "weak_matches": weak[:10] if not matched else None,
        "npci_mentioned": rel.npci_mentioned(body_for_match),
        "npci_entities": rel.npci_entities(body_for_match),
        "npci_business_lines": rel.business_lines(body_for_match),
        "impact_areas": rel.impact_areas(body_for_match),
        "tier": rel.best_tier(matched) or c.tier,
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


def _rec(store, original, url, status, title, reason, saved_path=""):
    for u in {original, url}:
        store.record(u, status, title, reason, saved_path)


def refetch_partial(cfg: Config, only_undecoded: bool = True) -> Counter:
    """Try again for articles saved as headline-only ("partial").

    By default only those whose Google News link could not be decoded
    (the bug fixed in Dec 2026). The old file is replaced if the article
    can now be read in full.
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
        # Forget the old attempt (both link forms) and the old file, then retry.
        store.db.execute("DELETE FROM links WHERE saved_path=?", (saved_path,))
        store.db.commit()
        path.unlink()
        before = counts.copy()
        try:
            _process(c, cfg, store, fetcher, rel, fcfg, out_dir, counts)
        except Exception:
            log.exception("unexpected error re-fetching %s", c.url)
            counts["failed"] += 1
        if counts == before:
            counts["unchanged"] += 1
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
