"""
Finance / NPCI news crawler.

  python crawl.py                 normal run (schedule every three hours)
  python crawl.py --dry-run       show what would be fetched, save nothing
  python crawl.py --tiers hot,all run all keyword queries now
  python crawl.py --sources searxng   use only these sources this run
                                  (google, searxng, feeds; comma-separated)
  python crawl.py --check-feeds   test every feed in settings.yml
  python crawl.py --check-searxng test the connection to SearXNG
  python crawl.py --stats         counts of saved / filtered / failed links
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from crawler import config as config_mod  # noqa: E402
from crawler import discover, logs, pipeline  # noqa: E402
from crawler.store import Store  # noqa: E402
from crawler.runlock import AlreadyRunning, run_lock  # noqa: E402


def setup_logging(log_dir: Path, verbose: bool) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(logs.run_file("crawler", log_dir), encoding="utf-8")
    fh.setFormatter(fmt)
    try:  # Windows consoles may not handle Hindi text
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.addHandler(fh)
    root.addHandler(sh)
    # httpx/httpcore: the Google News decoder logs every request at INFO.
    for noisy in ("urllib3", "trafilatura", "charset_normalizer", "htmldate", "courlan", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if not verbose:     # hundreds of "discarding data" lines a run, about pages that are not saved anyway
        logging.getLogger("trafilatura").setLevel(logging.ERROR)


def check_feeds(cfg) -> int:
    ua = cfg.settings["fetch"]["user_agent"]
    feeds = list(cfg.settings.get("feeds") or [])
    feeds.append({"name": "Google News India edition (NPCI)", "url": discover.google_news_url("NPCI")})
    feeds.append({"name": "Google News international edition (Federal Reserve)",
                  "url": discover.google_news_url("Federal Reserve", edition="en-US")})
    bad = 0
    for f in feeds:
        try:
            n = len(discover.read_feed(f["url"], ua))
            print(f"  OK    {n:4d} items  {f['name']}")
            if n == 0:
                bad += 1
        except Exception as e:
            bad += 1
            print(f"  FAIL             {f['name']}: {e}")
    print("\nAll feeds work." if not bad else f"\n{bad} feed(s) need attention: fix or remove them in config/settings.yml")
    return 1 if bad else 0


def check_searxng(cfg) -> int:
    sx = dict(cfg.settings.get("searxng") or {})
    if not sx.get("base_url"):
        print("  No searxng.base_url in config/settings.yml")
        return 1
    ok, msg, _ = discover.searxng_check(sx, cfg.settings["fetch"]["user_agent"])
    print(f"  {'OK  ' if ok else 'FAIL'}  {sx['base_url']}: {msg}")
    if ok and not sx.get("enabled"):
        print("\n  SearXNG works. Set searxng.enabled: true in config/settings.yml to use it.")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Finance / NPCI news crawler")
    ap.add_argument("--dry-run", action="store_true", help="discover and list links, save nothing")
    ap.add_argument("--tiers", help="comma list of pools to run now: hot,all,hindi")
    ap.add_argument("--sources", help="only these sources this run: google,searxng,feeds")
    ap.add_argument("--check-feeds", action="store_true", help="test the feeds in settings.yml")
    ap.add_argument("--check-searxng", action="store_true", help="test the connection to SearXNG")
    ap.add_argument("--refresh-contacts", action="store_true",
                    help="update the contacts: field of every saved article with the current rules")
    ap.add_argument("--stats", action="store_true", help="show counts from the database")
    ap.add_argument("--config", help="folder holding settings.yml and keywords.yml")
    ap.add_argument("-v", "--verbose", action="store_true", help="more detail in the log")
    args = ap.parse_args()

    cfg = config_mod.load(ROOT, Path(args.config) if args.config else None)
    setup_logging(cfg.path("log_dir"), args.verbose)
    logging.getLogger("crawler").info("started: %s", " ".join(sys.argv))

    if args.check_feeds:
        return check_feeds(cfg)
    if args.check_searxng:
        return check_searxng(cfg)
    if args.stats:
        for status, n in sorted(Store(cfg.path("data_dir") / "crawler.db").stats().items()):
            print(f"  {status:<10} {n}")
        return 0

    force = [t.strip() for t in args.tiers.split(",")] if args.tiers else None
    sources = None
    if args.sources:
        sources = {x.strip().lower() for x in args.sources.split(",") if x.strip()}
        bad = sources - {"google", "searxng", "feeds"}
        if bad:
            print(f"Unknown source(s): {', '.join(sorted(bad))}. Use google, searxng, feeds.")
            return 2
    # One crawler at a time: a manual run during a scheduled one would share
    # the database and the article folders.
    try:
        with run_lock(cfg.path("data_dir") / "crawler.lock"):
            if args.refresh_contacts:
                pipeline.refresh_contacts(cfg)
            else:
                pipeline.run(cfg, force_tiers=force, dry_run=args.dry_run, sources=sources)
    except AlreadyRunning as e:
        logging.getLogger("crawler").warning("not started: %s", e)
        return 3
    except KeyboardInterrupt:
        logging.getLogger("crawler").warning("crawler stopped by the user (Ctrl+C)")
        return 130
    except Exception:       # in a scheduled run nobody sees the screen: the reason belongs in the log
        logging.getLogger("crawler").exception("crawler stopped by an error")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
