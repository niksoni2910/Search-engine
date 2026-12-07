"""Offline self-test: no internet needed.

Run from the project folder:   .venv\\Scripts\\python tests\\test_offline.py
It fakes the search results and web pages, runs the real pipeline on
them, and checks the keyword rules. Prints "ALL TESTS PASSED" at the end.
"""
from __future__ import annotations

import datetime as dt
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crawler import config, pipeline  # noqa: E402
from crawler.discover import Candidate  # noqa: E402
from crawler.fetch import Fetcher  # noqa: E402
from crawler.relevance import Relevance  # noqa: E402
from crawler.store import Store  # noqa: E402

FILLER = " The report gave more details about the change and its effect on users." * 30
NOW = dt.datetime.now(dt.timezone.utc)

PAGES = {
    "https://ex.com/upi-fraud": "NPCI issued new rules on UPI fraud after a spike in complaints." + FILLER,
    "https://ex.com/fastag": "NHAI said FASTag annual pass sales crossed a record this month." + FILLER,
    "https://ex.com/short": "SBI customers faced a UPI payments outage on Monday.",
    "https://ex.com/cricket": "India won the match. Playing XI announced." + FILLER,
    "https://ex.com/bhim-army": "Bhim Army held a protest in the city." + FILLER,
    "https://ex.com/press-upi": "United Press International reported on the weather." + FILLER,
    "https://ex.com/robots": "UPI payments news." + FILLER,
    "https://ex.com/fastag-copy": "NHAI said FASTag annual pass sales crossed a record this month." + FILLER,
}


def cand(url, title, published=NOW, tier="tier1"):
    return Candidate(url=url, title=title, summary="", published=published, source_name="Example",
                     source_host="ex.com", found_via="test", query="test", tier=tier, keep_all=False, extra={})


CANDS = [
    cand("https://ex.com/upi-fraud", "NPCI issues new rules on UPI fraud"),            # saved full
    cand("https://ex.com/fastag", "FASTag annual pass sales hit record"),              # saved full
    cand("https://ex.com/short", "SBI UPI payments outage"),                           # saved partial
    cand("https://ex.com/cricket", "Playing XI for the final"),                        # filtered (negative)
    cand("https://ex.com/bhim-army", "Bhim Army protest"),                             # filtered (negative)
    cand("https://ex.com/press-upi", "Weather update"),                                # filtered (UPI no context)
    cand("https://ex.com/old", "UPI payments story", published=NOW - dt.timedelta(days=30)),  # old
    cand("https://ex.com/fastag-copy", "FASTag annual pass sales hit a record"),       # duplicate
    cand("https://ex.com/robots", "UPI payments news"),                                # blocked by robots
]


def run_pipeline(cfg):
    pipeline.discover_all = lambda *a, **k: list(CANDS)
    Fetcher.resolve_google_news = classmethod(lambda cls, url: url)
    Fetcher.allowed = lambda self, url: not url.endswith("/robots")
    Fetcher.fetch = lambda self, url: {"ok": True, "text": PAGES.get(url, ""), "title": "", "final_url": url}
    return dict(pipeline.run(cfg, force_tiers=["tier1"], sources={"google"}))


def check(name, got, want):
    ok = got == want
    print(f"{'ok  ' if ok else 'FAIL'} {name}: {got}" + ("" if ok else f"  (expected {want})"))
    return ok


def main() -> int:
    tmp = Path(tempfile.mkdtemp())
    try:
        cfg = config.load(ROOT)
        cfg.settings["output_dir"] = str(tmp / "out")
        cfg.settings["data_dir"] = str(tmp / "data")
        ok = True

        counts = run_pipeline(cfg)
        ok &= check("pipeline", counts, {"filtered": 3, "old": 1, "saved_full": 2, "saved_partial": 1,
                                         "duplicate": 1, "blocked": 1})

        rel = Relevance(cfg)
        def kept(text):
            m = rel.matched(text)
            return bool(m) and not rel.context_problem(text, m)
        cases = [
            ("UPI fraud story", "UPI fraud cases rose, NPCI said.", True),
            ("bank + UPI", "Bank of Baroda launched a new UPI feature for merchants.", True),
            ("leadership", "Dilip Asbe spoke at the Global Fintech Fest.", True),
            ("NTSL", "Vishal Kanvaty will lead NPCI Tech Solutions.", True),
            ("bank alone (no UPI)", "Bank of Baroda reported quarterly profit.", False),
            ("Setu bridge noise", "The Setu bridge was closed for repairs.", False),
            ("UPI news agency", "UPI reported that the senator resigned.", False),
        ]
        for name, text, want in cases:
            ok &= check(f"match: {name}", kept(text), want)

        n = len(cfg.tier_terms("npci_matrix"))
        ok &= check("matrix built (>500 terms)", n > 500, True)
        others = {t.lower() for tier in config.TIERS if tier != "npci_matrix" for t in cfg.tier_terms(tier)}
        ok &= check("matrix has no duplicates of other tiers",
                    not any(t.lower() in others for t in cfg.tier_terms("npci_matrix")), True)

        # Search budget: the first (busiest) run stays under the cap.
        store = Store(tmp / "budget.db")
        cap = cfg.settings["google_news"]["max_queries_per_run"]
        q, _ = pipeline.pick_queries(cfg, store, None)
        ok &= check(f"first-run searches ({len(q)}) within cap {cap}", len(q) <= cap, True)

        print("ALL TESTS PASSED" if ok else "SOME TESTS FAILED")
        return 0 if ok else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
