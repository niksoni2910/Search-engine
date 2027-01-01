"""Offline self-test: no internet needed.

Run from the project folder:   .venv\\Scripts\\python tests\\test_offline.py
It fakes the search results and web pages, runs the real pipeline on
them, and checks the keyword rules. Prints "ALL TESTS PASSED" at the end.
"""
from __future__ import annotations

import datetime as dt
import shutil
import sqlite3
import subprocess
import sys
import threading
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from crawler import config, contacts, pipeline  # noqa: E402
from crawler.discover import Candidate  # noqa: E402
from crawler.fetch import Fetcher  # noqa: E402

REAL_RESOLVE = Fetcher.resolve_google_news
REAL_DISCOVER_ALL = pipeline.discover_all
from crawler.relevance import Relevance  # noqa: E402
from crawler.store import Store  # noqa: E402

FILLER = " The report gave more details about the change and its effect on users." * 30
NOW = dt.datetime.now(dt.timezone.utc)

PAGES = {
    "https://ex.com/upi-fraud": ("NPCI issued new rules on UPI fraud after a spike in complaints. "
                                 "Users can call the UPI helpline 1800-120-1740. Police said fraudsters "
                                 "posing as bank staff called from 9876543210. The victim, Asha (98111 22233), "
                                 "lost Rs 40,000.") + FILLER,
    "https://ex.com/fastag": "NHAI said FASTag annual pass sales crossed a record this month." + FILLER,
    "https://ex.com/short": "SBI customers faced a UPI payments outage on Monday.",
    "https://ex.com/cricket": "India won the match. Playing XI announced." + FILLER,
    "https://ex.com/bhim-army": "Bhim Army held a protest in the city." + FILLER,
    "https://ex.com/press-upi": "United Press International reported on the weather." + FILLER,
    "https://ex.com/robots": "UPI payments news." + FILLER,
    "https://ex.com/fastag-copy": "NHAI said FASTag annual pass sales crossed a record this month." + FILLER,
}


def cand(url, title, published=NOW, tier="all"):
    return Candidate(url=url, title=title, summary="", published=published, source_name="Example",
                     source_host="ex.com", found_via="test", query="test", tier=tier, keep_all=False, extra={})


CANDS = [
    cand("https://ex.com/upi-fraud", "NPCI issues new rules on UPI fraud"),            # saved full
    cand("https://ex.com/fastag", "FASTag annual pass sales hit record"),              # saved full
    cand("https://ex.com/short", "SBI UPI payments outage"),                           # no full text
    cand("https://ex.com/cricket", "Playing XI for the final"),                        # filtered (negative)
    cand("https://ex.com/bhim-army", "Bhim Army protest"),                             # filtered (negative)
    cand("https://ex.com/press-upi", "Weather update"),                                # filtered (UPI no context)
    cand("https://ex.com/old", "UPI payments story", published=NOW - dt.timedelta(days=30)),  # old
    cand("https://ex.com/fastag-copy", "FASTag annual pass sales hit a record"),       # duplicate
    cand("https://ex.com/robots", "UPI payments news"),                                # blocked by robots
]


def run_pipeline(cfg):
    pipeline.discover_all = lambda *a, **k: list(CANDS)
    Fetcher.resolve_google_news = lambda self, url: url
    Fetcher.allowed = lambda self, url: not url.endswith("/robots")
    Fetcher.fetch = lambda self, url: {"ok": True, "text": PAGES.get(url, ""), "title": "", "final_url": url}
    return dict(pipeline.run(cfg, force_tiers=["all"], sources={"google"}))


# A crawl of three feed items that dies without any clean-up (os._exit), as in a power cut.
CRASH = """
import os, sys
from pathlib import Path
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/tests"]
import test_offline as t
from crawler import pipeline
when, real_save, real_rec = sys.argv[3], pipeline.save_article, pipeline._rec
def save(*a, **k):
    real_save(*a, **k)
    os._exit(9)
def rec(*a, **k):
    real_rec(*a, **k)
    os._exit(9)
if when == "saved":
    pipeline.save_article = save
elif when == "recorded":
    pipeline._rec = rec
t.crawl_feed(Path(sys.argv[2]), t.STORIES, crash_in_search=when == "searching")
"""
STORIES = [("https://ex.com/r1", "UPI payments record high"), ("https://ex.com/r2", "NPCI board names new members"),
           ("https://ex.com/r3", "RuPay cards launched in Nepal")]


def crawl_feed(folder, stories, crash_in_search=False, text="UPI payments news." + FILLER, broken=""):
    """One run over a fake feed with the real discover_all. The page address is part of the text."""
    import os
    cfg = config.load(ROOT)
    cfg.settings.update(output_dir=str(folder / "out"), data_dir=str(folder / "data"),
                        feeds=[{"name": "one", "url": "x"}, {"name": "two", "url": "x"}])

    def feed(name, *a):
        if name == "two" and crash_in_search:
            os._exit(9)
        if name == broken:
            raise RuntimeError("HTTP 404")
        return [cand(u, t) for u, t in stories] if name == "one" else []
    before = pipeline.discover_all, pipeline.discover.from_feed, Fetcher.fetch, Fetcher.allowed
    pipeline.discover_all, pipeline.discover.from_feed = REAL_DISCOVER_ALL, feed
    Fetcher.allowed = lambda self, url: True
    Fetcher.fetch = lambda self, url: {"ok": True, "final_url": url, "title": "", "text": text}
    try:
        return dict(pipeline.run(cfg, sources={"feeds"}))
    finally:
        pipeline.discover_all, pipeline.discover.from_feed, Fetcher.fetch, Fetcher.allowed = before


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

        fetched_urls = []

        def tracked_fetch(self, url):
            fetched_urls.append(url)
            return {"ok": True, "text": PAGES.get(url, ""), "title": "", "final_url": url}

        def run_tracked(c):
            pipeline.discover_all = lambda *a, **k: list(CANDS)
            Fetcher.resolve_google_news = lambda self, url: url
            Fetcher.allowed = lambda self, url: not url.endswith("/robots")
            Fetcher.fetch = tracked_fetch
            return dict(pipeline.run(c, force_tiers=["all"], sources={"google"}))

        counts = run_tracked(cfg)
        ok &= check("pipeline", counts, {"filtered": 3, "old": 1, "saved_full": 2, "no_full_text": 1,
                                         "duplicate": 1, "blocked": 1})
        ok &= check("only full articles on disk",
                    sorted({yaml.safe_load(p.read_text(encoding="utf-8").split("---")[1])["status"]
                            for p in (tmp / "out").rglob("*.md")}), ["full"])
        fetched_urls.clear()
        ok &= check("duplicate title skipped before downloading",
                    "https://ex.com/fastag-copy" not in fetched_urls, True)

        # Duplicate against an already-saved story in DB is also skipped before downloading.
        fetched_urls.clear()
        pipeline.discover_all = lambda *a, **k: [cand("https://ex.com/fastag-repost", "FASTag annual pass sales hit a record")]
        repost = dict(pipeline.run(cfg, force_tiers=["all"], sources={"google"}))
        ok &= check("already-saved title duplicate skipped before download",
                    (repost, fetched_urls), ({"duplicate": 1}, []))

        # Downloading while searching: same outcome, each page fetched once.
        def arriving(*a, on_found=None, **k):
            for c in CANDS:
                if on_found:
                    on_found(c)
            return list(CANDS)

        outcomes = {}
        for head_start in (False, True):
            c = config.load(ROOT)
            c.settings["output_dir"] = str(tmp / f"early{head_start}" / "out")
            c.settings["data_dir"] = str(tmp / f"early{head_start}" / "data")
            c.settings["fetch"]["download_while_searching"] = head_start
            fetched_urls.clear()
            pipeline.discover_all = arriving
            Fetcher.fetch = tracked_fetch
            outcomes[head_start] = (dict(pipeline.run(c, force_tiers=["all"], sources={"google"})),
                                    sorted(fetched_urls))
        ok &= check("downloading while searching: same result, nothing fetched twice",
                    outcomes[True], outcomes[False])

        saved = [p for p in (tmp / "out").rglob("*.md") if "npci-issues" in p.name]
        meta = yaml.safe_load(saved[0].read_text(encoding="utf-8").split("---")[1]) if saved else {}
        got = {(c["category"], c["value"]) for c in meta.get("contacts") or []}
        ok &= check("contacts in front matter", got, {("official", "1800-120-1740"),
                                                       ("scam_reported", "9876543210"),
                                                       ("private", "98111 22233")})

        contact_cases = [
            ("helpline", "Report it on the cyber crime helpline 1930.", {("official", "phone", "1930")}),
            ("press email", "For media queries write to media@npci.org.in.", {("official", "email", "media@npci.org.in")}),
            ("obfuscated email", "Write to cgm [at] rbi [dot] org [dot] in.", {("official", "email", "cgm@rbi.org.in")}),
            ("scam UPI ID and site", "The fraudsters asked victims to pay refund.sbi@ybl and sent a link to sbi-kyc.xyz.",
             {("scam_reported", "upi_id", "refund.sbi@ybl"), ("scam_reported", "website", "sbi-kyc.xyz")}),
            ("private unmasked", "Ravi (ravi.k@gmail.com, 9123456789) spoke to us.",
             {("private", "email", "ravi.k@gmail.com"), ("private", "phone", "9123456789")}),
            ("amounts and IDs ignored", "Rs 24,77,221 crore; 20,345 million; order 202612345678; card 4111 1111 1111 1111.", set()),
            ("publisher address dropped", "Subscribe at newsletter@livemint.com.", set()),
            ("company contact block", "Company Contact Details\nAcme Tapes Ltd\nPhone: 9435107382\n"
             "Email: compliances@acmetapes.com\n",
             {("official", "phone", "9435107382"), ("official", "email", "compliances@acmetapes.com")}),
            ("regulator site in a fraud story", "Fraud reimbursement rules are set by the regulator (https://www.psr.org).", set()),
            ("example IDs ignored", "Your UPI ID looks like username@oksbi or yourname@ybl, e.g. mobilenumber@upi.", set()),
            ("citation links ignored", "Cyber fraud rose (https://www.business-standard.com/industry/banking/"
             "rbi-cyber-fraud-report-2026-12345.html) and fraudsters used fake sites like sbi-rewards.top/claim.",
             {("scam_reported", "website", "sbi-rewards.top/claim")}),
        ]
        for name, text, want in contact_cases:
            got = {(c["category"], c["type"], c["value"]) for c in contacts.extract(text, "www.livemint.com")}
            ok &= check(f"contacts: {name}", got, want)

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
        # Off-topic words do not drop a story whose headline is about payments; mistaken names always do.
        for name, args, want in [
            ("NPCI headline, 'recipe' in the text", ("NPCI warns on new UPI fraud", "A recipe for disaster, banks say."), None),
            ("the word and a keyword in the headline", ("A recipe for UPI fraud",), None),
            ("bank holiday", ("Bank holiday on Ambedkar Jayanti: UPI to work", "NPCI said payments continue."), None),
            ("official feed", ("Governor's speech", "There is no single recipe for stability.", True), None),
            ("plain recipe page", ("Paneer recipe in ten minutes", "Pay with UPI at the store."), "recipe"),
            ("sport, sponsor in the text", ("India win the final", "The playing XI wore RuPay shirts."), "playing XI"),
            ("ambiguous name without context", ("BHIM Rao remembered on Ambedkar Jayanti", "People gathered in the city."), "Ambedkar Jayanti"),
            ("news agency, payments headline", ("UPI payments poll", "United Press International asked readers."), "United Press International"),
            ("news agency in an official feed", ("Notice", "United Press International", True), "United Press International"),
        ]:
            ok &= check(f"negative: {name}", rel.negative_hit(*args), want)

        # Short notices are kept from official feeds and sites only, and pages with next to no text never are.
        def short_page(url, words, keep_all=False, title="Meeting of the Payments Regulatory Board"):
            c = config.load(ROOT)
            folder = tmp / f"short-{url[-1]}-{words}-{keep_all}"
            c.settings.update(output_dir=str(folder / "out"), data_dir=str(folder / "data"))
            item = cand(url, title)
            item.keep_all = keep_all
            pipeline.discover_all = lambda *a, **k: [item]
            Fetcher.fetch = lambda self, u: {"ok": True, "final_url": u, "title": "", "text": "payments " * words}
            return dict(pipeline.run(c, force_tiers=["all"], sources={"google"}))
        kept_, dropped_, short_ = {"saved_full": 1}, {"no_full_text": 1}, {"saved_full": 1, "kept_short_official": 1}
        ok &= check("short notices: RBI site, kept feed, news site, RBI page with almost no text, long enough news",
                    [short_page("https://www.rbi.org.in/a", 142), short_page("https://ex.com/b", 142, True),
                     short_page("https://ex.com/c", 142), short_page("https://www.rbi.org.in/d", 31, True),
                     short_page("https://ex.com/e", 150)], [short_, short_, dropped_, dropped_, kept_])

        # The log names what was dropped after download, and what only the exceptions let in.
        import logging
        c = config.load(ROOT)
        c.settings.update(output_dir=str(tmp / "why" / "out"), data_dir=str(tmp / "why" / "data"))
        texts = {"https://www.rbi.org.in/n": "payments " * 142, "https://ex.com/r": "A recipe for disaster." + FILLER,
                 "https://ex.com/k": "Nothing of note. " * 100, "https://ex.com/w": "UPI payments " * 10,
                 "https://ex.com/o": "He scored in the playing XI with a RuPay shirt." + FILLER}
        items = [cand(u, t) for u, t in zip(texts, ("Meeting of the Regulatory Board", "NPCI warns on UPI fraud",
                                                    "A quiet day in the hills", "RuPay cards reach Bhutan", "India win the final again"))]
        pipeline.discover_all = lambda *a, **k: items
        Fetcher.fetch = lambda self, u: {"ok": True, "final_url": u, "title": "", "text": texts[u]}
        lines, ear, crawl_log = [], logging.Handler(), logging.getLogger("crawler")
        ear.emit = lambda r: lines.append(r.getMessage()) if r.getMessage().startswith(("kept", "dropped")) else None
        level = crawl_log.level
        crawl_log.addHandler(ear)
        crawl_log.setLevel(logging.INFO)
        try:
            got = dict(pipeline.run(c, force_tiers=["all"], sources={"google"}))
        finally:
            crawl_log.removeHandler(ear)
            crawl_log.setLevel(level)
        ok &= check("log: kept by an exception, dropped with the reason", sorted(lines), [
            "dropped (negative keyword: playing XI): India win the final again  (https://ex.com/o)",
            "dropped (no full text: only 20 words extracted (paywall or video page?)): RuPay cards reach Bhutan  (https://ex.com/w)",
            "dropped (no keyword match): A quiet day in the hills  (https://ex.com/k)",
            "kept although it contains \"recipe\": NPCI warns on UPI fraud",
            "kept as a short official notice (142 words): Meeting of the Regulatory Board"])
        ok &= check("log: both kinds are counted", (got["kept_short_official"], got["kept_despite_word"], got["saved_full"]), (1, 1, 2))

        # PDF links: the file's date is used, and marked, only when the search gave none.
        c = config.load(ROOT)
        c.settings.update(output_dir=str(tmp / "pdf" / "out"), data_dir=str(tmp / "pdf" / "data"))
        made = {"https://ex.com/1.pdf": dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).date().isoformat(),
                "https://ex.com/2.pdf": "2019-05-02", "https://ex.com/3.pdf": "", "https://ex.com/4.pdf": "2019-05-02"}
        names = ("UPI circular on limits", "RuPay circular on fees", "NPCI circular on apps", "FASTag circular on tolls")
        items = [cand(u, t, published=NOW if u.endswith("4.pdf") else None) for u, t in zip(made, names)]
        pipeline.discover_all = lambda *a, **k: items
        Fetcher.fetch = lambda self, u: {"ok": True, "final_url": u, "title": "", "text": "NPCI and UPI rules." + FILLER,
                                         "date": made[u], "date_from": "pdf_file" if made[u] else ""}
        got = dict(pipeline.run(c, force_tiers=["all"], sources={"google"}))
        heads = [yaml.safe_load(p.read_text(encoding="utf-8").split("---")[1]) for p in (tmp / "pdf" / "out").rglob("*.md")]
        ok &= check("pdf made today kept, old and undated dropped, a search's own date wins", got, {"saved_full": 2, "old": 1, "no_date": 1})
        ok &= check("only the estimated date is marked", sorted((h["url"][-5], h.get("date_from")) for h in heads), [("1", "pdf_file"), ("4", None)])

        # Several publishers, one story: another copy is tried only when the chosen one cannot be read.
        same = "NPCI tightens UPI fraud rules"
        good = {"ok": True, "text": "NPCI and UPI news." + FILLER}
        bad = {"ok": False, "error": "HTTP 403"}

        def one_story(name, pages, title=same, robots=(), before=None):
            """pages: address -> page, first the one that is chosen (newest). Returns counts, fetched, saved urls."""
            folder, asked = tmp / f"story-{name}", []
            c = config.load(ROOT)
            c.settings.update(output_dir=str(folder / "out"), data_dir=str(folder / "data"))
            items = [cand(u, title, published=NOW - dt.timedelta(minutes=n)) for n, u in enumerate(pages)]

            def fetch(self, url):
                asked.append(url[-1])
                if pages[url] is KeyboardInterrupt:
                    raise KeyboardInterrupt
                return {"final_url": url, "title": "", **pages[url]}
            Fetcher.fetch, Fetcher.allowed = fetch, lambda self, url: url not in robots
            Fetcher.resolve_google_news = lambda self, url: url
            pipeline.discover_all = lambda *a, **k: list(items)
            if before:
                before(Store(folder / "data" / "crawler.db"), items)
            got = dict(pipeline.run(c, force_tiers=["all"], sources={"google"}))
            return got, "".join(asked), sorted(p.read_text(encoding="utf-8").split("\nurl: ")[1].split("\n")[0][-1]
                                               for p in (folder / "out").rglob("*.md"))
        a, b, d, e, f_ = (f"https://ex{n}.com/{n}" for n in "abdef")
        ok &= check("spares: chosen article fine, others not fetched", one_story("fine", {a: good, b: good, d: good}),
                    ({"saved_full": 1, "duplicate": 2}, "a", ["a"]))
        ok &= check("spares: paywall, then a dead page, then saved",
                    one_story("paywall", {a: {"ok": True, "text": "Subscribe to read."}, b: bad, d: good, e: good}),
                    ({"no_full_text": 2, "spares_tried": 2, "saved_full": 1, "saved_from_spare": 1, "duplicate": 1}, "abd", ["d"]))
        from crawler.fetch import HUMAN_CHECK
        ok &= check("spares: the site asks for a human check", one_story("human", {a: {"ok": False, "error": HUMAN_CHECK}, b: good}),
                    ({"human_check": 1, "spares_tried": 1, "saved_full": 1, "saved_from_spare": 1}, "ab", ["b"]))
        c = config.load(ROOT)
        c.settings.update(output_dir=str(tmp / "ask" / "out"), data_dir=str(tmp / "ask" / "data"))
        Fetcher.fetch, Fetcher.allowed = (lambda self, u: {"ok": False, "error": HUMAN_CHECK}), (lambda self, u: True)
        pipeline.discover_all = lambda *_, **k: [cand(a, same, published=None)]
        runs = [dict(pipeline.run(c, force_tiers=["all"], sources={"google"})) for _ in range(3)]
        ok &= check("human check: an undated link is tried once more, then left", runs,
                    [{"human_check": 1}, {"human_check": 1}, {"already_seen": 1}])
        # A Google News link that cannot be opened is not judged by its headline, which here has no keyword context.
        def google_link(name, opens):
            """One run per entry in `opens`: whether the link can be opened in that run."""
            g = config.load(ROOT)
            g.settings.update(output_dir=str(tmp / name / "out"), data_dir=str(tmp / name / "data"))
            Fetcher.fetch = lambda self, u: {"ok": True, "text": "UPI payments news." + FILLER, "title": "", "final_url": u}
            pipeline.discover_all = lambda *_, **k: [cand("https://news.google.com/rss/articles/x",
                                                          "8 rules to change starting today")]
            got = []
            for works in opens:
                Fetcher.resolve_google_news = lambda self, url: "https://ex.com/rules" if works else None
                got.append(dict(pipeline.run(g, force_tiers=["all"], sources={"google"})))
            Fetcher.resolve_google_news = lambda self, url: url
            return got
        ok &= check("a Google link that cannot be opened is tried again, then saved", google_link("glink", [False, True]),
                    [{"link_not_opened": 1}, {"saved_full": 1}])
        ok &= check("a Google link that never opens is given up after two tries", google_link("gdead", [False] * 3),
                    [{"link_not_opened": 1}, {"link_not_opened": 1}, {"already_seen": 1}])
        ok &= check("spares: chosen one blocked by robots.txt", one_story("robots", {a: good, b: good}, robots=[a]),
                    ({"blocked": 1, "spares_tried": 1, "saved_full": 1, "saved_from_spare": 1}, "b", ["b"]))
        ok &= check("spares: headline without a keyword, page unreadable",
                    one_story("plain", {a: bad, b: good}, title="New limits announced for everyone from Monday"),
                    ({"filtered": 1, "spares_tried": 1, "saved_full": 1, "saved_from_spare": 1}, "ab", ["b"]))
        ok &= check("spares: read but rejected, others not fetched",
                    one_story("rejected", {a: {"ok": True, "text": "United Press International reports." + FILLER}, b: good}),
                    ({"filtered": 1, "duplicate": 1}, "a", []))
        ok &= check("spares: never more than three", one_story("limit", {u: bad for u in (a, b, d, e, f_)}),
                    ({"no_full_text": 4, "spares_tried": 3, "duplicate": 1}, "abde", []))
        google = "https://news.google.com/g"
        ok &= check("spares: a Google News link is tried last", one_story("google", {a: bad, google: good, b: good}),
                    ({"no_full_text": 1, "spares_tried": 1, "saved_full": 1, "saved_from_spare": 1, "duplicate": 1}, "ab", ["b"]))
        try:
            one_story("stopped", {a: bad, b: KeyboardInterrupt, d: good}, before=lambda st, items: st.queue_put(items))
            stopped = False
        except KeyboardInterrupt:
            stopped = True
        ok &= check("spares: stopped before the spare was read, the next run reads it",
                    (stopped, one_story("stopped", {b: good, d: good})),
                    (True, ({"resumed": 2, "saved_full": 1, "duplicate": 1, "already_seen": 2}, "b", ["b"])))

        impact_term = cfg.keywords["all"]["regulation_and_policy"][0].replace(" + ", " ")
        ok &= check("impact groups survive tier consolidation",
                    "regulation_and_policy" in rel.impact_areas(impact_term), True)

        n = len(cfg.matrix_terms())
        ok &= check("matrix built (>500 terms)", n > 500, True)
        others = set()
        for group in cfg.keywords["all"].values():
            if isinstance(group, dict):
                group = group.get("terms") or []
            others.update(str(term).lower() for term in group or [])
        ok &= check("matrix has no duplicates of other tiers",
                    not any(t.lower() in others for t in cfg.matrix_terms()), True)
        ok &= check("two search pools", config.TIERS, ("hot", "all"))
        hot = cfg.tier_terms("hot")
        ok &= check("hot list has NPCI core, not in the rotating pool",
                    ("Dilip Asbe" in hot, "Dilip Asbe" in cfg.tier_terms("all")), (True, False))
        ok &= check("international group uses US edition",
                    cfg.edition_for_term("Visa + payments", "en-IN"), "en-US")
        ok &= check("domestic matrix query uses India edition",
                    cfg.edition_for_term("UPI fraud", "en-IN"), "en-IN")

        # Every active query in both pools runs on every invocation.
        store = Store(tmp / "budget.db")
        q, due = pipeline.pick_queries(cfg, store, None)
        expected = len(cfg.tier_terms("hot")) + len(cfg.tier_terms("all")) + 8
        ok &= check("all keywords and official searches run", len(q), expected)
        ok &= check("hot list searched every run", {t for _, t, _, _, _ in q}, {"hot", "all"})
        ok &= check("first run: every search looks back 4 hours", {w for _, _, _, w, _ in q}, {"4h"})
        for tier in due:
            store.mark_tier_run(tier)
        q_again, _ = pipeline.pick_queries(cfg, store, None)
        ok &= check("complete query pool repeats on the next run", len(q_again), expected)
        # A search that last ran 10 hours ago looks back since then (plus the overlap).
        store.db.execute("INSERT INTO term_state VALUES (?, ?)",
                         (f"{q[0][2]}|{q[0][0]}", (NOW - dt.timedelta(hours=10)).isoformat()))
        again, _ = pipeline.pick_queries(cfg, store, None)
        ok &= check("a search looks back to the last time it worked", again[0][3], "11h")
        store.db.execute("UPDATE term_state SET last_searched = ?", ((NOW - dt.timedelta(days=5)).isoformat(),))
        again, _ = pipeline.pick_queries(cfg, store, None)
        ok &= check("a search never looks back further than 48 hours", again[0][3], "48h")
        ago = lambda hours: dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
        ok &= check("SearXNG is asked for the week only when looking back over a day; another setting is kept",
                    [pipeline.search_range({"time_range": r}, ago(h)) for r, h in
                     (("day", 4), ("day", 23), ("day", 25), ("month", 25))], ["day", "day", "week", "month"])

        # Two searches find the same article, 10 hours old: one worked 4 hours ago, the other failed since yesterday.
        gap_cfg = config.load(ROOT)
        gap_cfg.settings.update(output_dir=str(tmp / "gap" / "out"), data_dir=str(tmp / "gap" / "data"), feeds=[])
        gap_cfg.settings["searxng"]["delay_sec"] = 0
        gap_story = "https://ex.com/gap"
        ranges = {}

        def gap_search(q, cfg_, ua, tier, lang):
            ranges[q] = cfg_["time_range"]
            return [cand(gap_story, "UPI payments record high", published=ago(10))]
        kept = (pipeline.discover.searxng_check, pipeline.discover.from_searxng, pipeline.discover_all,
                Fetcher.fetch, Fetcher.allowed)
        pipeline.discover.searxng_check = lambda *a: (True, "OK", 1)
        pipeline.discover.from_searxng = gap_search
        Fetcher.allowed = lambda self, url: True
        Fetcher.fetch = lambda self, url: {"ok": True, "final_url": url, "title": "", "text": "UPI payments news." + FILLER}
        try:
            found = REAL_DISCOVER_ALL(gap_cfg, Store(tmp / "gap.db"), [
                ("recent", "hot", "en-IN", "4h", ago(4)), ("failed", "all", "en-IN", "30h", ago(30))], "test")
            ok &= check("each search asks for its own range", ranges, {"recent": "day", "failed": "week"})
            ok &= check("the longest look-back decides for an article found twice",
                        (len(found), round((NOW - found[0].extra["since"]).total_seconds() / 3600)), (1, 30))

            def gap_run(since_hours, published_hours=10):
                item = cand(gap_story, "UPI payments record high", published=ago(published_hours))
                item.extra["since"] = ago(since_hours)
                pipeline.discover_all = lambda *a, **k: [item]
                counts = dict(pipeline.run(gap_cfg, sources={"searxng"}))
                return {k: counts[k] for k in ("old", "saved_full", "already_seen") if k in counts}
            ok &= check("too old for one search, then saved by a later one that looks back further",
                        (gap_run(4), gap_run(30)), ({"old": 1}, {"saved_full": 1}))
            gap_story = "https://ex.com/ancient"
            ok &= check("an article past the 48-hour limit is remembered as old",
                        (gap_run(48, 60), gap_run(48, 60)), ({"old": 1}, {"already_seen": 1}))
        finally:
            (pipeline.discover.searxng_check, pipeline.discover.from_searxng, pipeline.discover_all,
             Fetcher.fetch, Fetcher.allowed) = kept

        route_cfg = config.load(ROOT)
        route_cfg.settings["google_news"]["delay_sec"] = 0
        route_cfg.settings["google_news"]["run_with_searxng"] = False
        route_cfg.settings["google_news"]["groups"] = []
        route_cfg.settings["searxng"]["delay_sec"] = 0
        route_cfg.settings["searxng"]["workers"] = 2
        route_cfg.settings["searxng"]["tiers"] = ["hot", "all"]
        route_cfg.settings["feeds"] = []
        route_store = Store(tmp / "route.db")
        route_queries = [("primary", "hot", "en-IN", "3h", NOW),
                         ("other", "all", "en-IN", "3h", NOW)]
        barrier = threading.Barrier(2)
        route_lock = threading.Lock()
        routed = []
        crossed = []

        def meet_source(source, query, tier):
            with route_lock:
                routed.append((source, query, tier))
            try:
                barrier.wait(timeout=3)
            except threading.BrokenBarrierError:
                pass
            else:
                crossed.append(query)
            return [cand("https://ex.com/shared", "UPI payments story", tier=tier)]

        original_google = pipeline.discover.from_google_news
        original_searxng_check = pipeline.discover.searxng_check
        original_searxng = pipeline.discover.from_searxng
        google_queries_seen = []
        pipeline.discover.from_google_news = lambda q, ua, when, edition, tier: google_queries_seen.append(q) or []
        pipeline.discover.searxng_check = lambda *a: (True, "OK", 1)
        pipeline.discover.from_searxng = lambda q, cfg, ua, tier, lang: meet_source("searxng", q, tier)
        try:
            route_result = REAL_DISCOVER_ALL(route_cfg, route_store, route_queries, "test")
        finally:
            pipeline.discover.from_google_news = original_google
            pipeline.discover.searxng_check = original_searxng_check
            pipeline.discover.from_searxng = original_searxng
        got_routes = {
            source: sorted((query, tier) for found_source, query, tier in routed if found_source == source)
            for source in ("google", "searxng")
        }
        ok &= check("all keywords use SearXNG; Google stays idle while it is healthy",
                    (got_routes, google_queries_seen),
                    ({"google": [], "searxng": [("other", "all"), ("primary", "hot")]}, []))
        ok &= check("two SearXNG query workers run concurrently", set(crossed), {"primary", "other"})
        ok &= check("primary-tier SearXNG result wins a duplicate",
                    [item.tier for item in route_result], ["hot"])

        fallback_queries = []
        pipeline.discover.from_google_news = lambda q, ua, when, edition, tier: fallback_queries.append(
            (q, tier)) or []
        pipeline.discover.searxng_check = lambda *a: (False, "unavailable", 0)
        try:
            REAL_DISCOVER_ALL(route_cfg, route_store, route_queries, "test")
        finally:
            pipeline.discover.from_google_news = original_google
            pipeline.discover.searxng_check = original_searxng_check
        ok &= check("Google handles all pools when SearXNG is unavailable",
                    fallback_queries, [("primary", "hot"), ("other", "all")])

        # SearXNG is up, but no engine behind it answered some searches: only those go to Google News.
        mixed = [("dead", "hot", "en-IN", "3h", NOW), ("fine", "hot", "en-IN", "3h", NOW),
                 ("empty", "all", "en-IN", "3h", NOW), ("broken", "all", "en-IN", "3h", NOW)]

        def engines(q, cfg_, ua, tier, lang):
            if q == "dead":
                raise pipeline.discover.NoEngineAnswered("bing news (blocked)")
            if q == "broken":
                raise RuntimeError("HTTP 500")
            return [cand("https://ex.com/" + q, "UPI story " + q, tier=tier)] if q == "fine" else []

        def rescue(cap=0, google=None, sources=None, queries=mixed):
            route_cfg.settings["google_news"]["fallback_max_queries"] = cap
            store_, asked = Store(tmp / f"rescue{cap}{bool(google)}{bool(sources)}{len(queries)}.db"), []

            def ask(q, ua, when, edition, tier):
                asked.append(q)
                if google:
                    raise google
                return [cand("https://ex.com/g-" + q, "NPCI story " + q, tier=tier)]
            pipeline.discover.from_google_news = ask
            pipeline.discover.searxng_check = lambda *a: (True, "OK", 1)
            pipeline.discover.from_searxng = engines
            try:
                links = REAL_DISCOVER_ALL(route_cfg, store_, queries, "test", sources=sources)
            finally:
                pipeline.discover.from_google_news = original_google
                pipeline.discover.searxng_check = original_searxng_check
                pipeline.discover.from_searxng = original_searxng
            store_.commit_searched(NOW)
            return asked, sorted(c.url[15:] for c in links), [q[0] for q in queries if store_.last_searched("en-IN|" + q[0])]

        ok &= check("unanswered searches go to Google News, others do not", rescue(),
                    (["dead", "broken"], ["fine", "g-broken", "g-dead"], ["dead", "fine", "empty", "broken"]))
        ok &= check("the cap keeps the hot terms", rescue(cap=1)[0], ["dead"])
        ok &= check("a search nobody answered is not marked as done", rescue(google=RuntimeError("429"))[2], ["fine", "empty"])
        ok &= check("Google is left alone when only SearXNG was asked for", rescue(sources={"searxng"})[0], [])
        many = [("dead", "hot", f"en-{n}", "3h", NOW) for n in range(12)]
        ok &= check("a refusing Google is not asked on and on", len(rescue(google=RuntimeError("429"), queries=many)[0]),
                    pipeline.GOOGLE_MAX_FAILURES)
        # The backup runs while SearXNG is still searching: the last SearXNG search waits for Google to be asked.
        asked_google, seen_in_time = threading.Event(), []

        def slow(q, cfg_, ua, tier, lang):
            if q == "dead":
                raise pipeline.discover.NoEngineAnswered("blocked")
            seen_in_time.append(asked_google.wait(5))
            return []
        pipeline.discover.from_google_news = lambda *a: asked_google.set() or []
        pipeline.discover.searxng_check = lambda *a: (True, "OK", 1)
        pipeline.discover.from_searxng = slow
        try:
            REAL_DISCOVER_ALL(route_cfg, Store(tmp / "alongside.db"), mixed[:2], "test")
        finally:
            pipeline.discover.from_google_news = original_google
            pipeline.discover.searxng_check = original_searxng_check
            pipeline.discover.from_searxng = original_searxng
        ok &= check("the Google backup runs alongside SearXNG", seen_in_time, [True])

        # Failed searches Google News does not get are asked once more, after all the others.
        def retry(names, recovers, sources={"searxng"}, on=True):
            """recovers: the searches whose second try is answered. Returns what was asked, links, done searches, log."""
            asked, tries, lock = [], {}, threading.Lock()
            store_ = Store(tmp / f"retry{len(names)}{len(recovers)}{len(sources)}{on}.db")

            def flaky(q, cfg_, ua, tier, lang):
                with lock:
                    asked.append(q)
                    tries[q] = tries.get(q, 0) + 1
                if q != "fine" and not (tries[q] > 1 and q in recovers):
                    raise pipeline.discover.NoEngineAnswered("bing news (timeout)")
                return [cand("https://ex.com/" + q, "UPI story " + q, tier=tier)]
            route_cfg.settings["searxng"]["retry_failed"] = on
            pipeline.discover.from_google_news = lambda q, *a: []
            pipeline.discover.searxng_check = lambda *a: (True, "OK", 1)
            pipeline.discover.from_searxng = flaky
            queries = [(n, "all", "en-IN", "3h", NOW) for n in names]
            try:
                with unittest.TestCase().assertLogs("crawler", "INFO") as logs:
                    links = REAL_DISCOVER_ALL(route_cfg, store_, queries, "test", sources=sources)
            finally:
                pipeline.discover.from_google_news = original_google
                pipeline.discover.searxng_check = original_searxng_check
                pipeline.discover.from_searxng = original_searxng
                del route_cfg.settings["searxng"]["retry_failed"]
            store_.commit_searched(NOW)
            done = [n for n in names if store_.last_searched("en-IN|" + n)]
            return asked, sorted(c.url[15:] for c in links), done, "\n".join(logs.output)

        asked, links, done, text = retry(["weak", "fine", "gone"], {"weak"})
        ok &= check("failed searches are retried once, after all the others",
                    (sorted(asked[:3]), sorted(asked[3:])), (["fine", "gone", "weak"], ["gone", "weak"]))
        ok &= check("a retry that works gives its links and counts as done; one that fails does not",
                    (links, done), (["fine", "weak"], ["weak", "fine"]))
        ok &= check("the log says what the retry brought",
                    "retried 2 failed searches, 1 now answered (1 links)" in text, True)
        ok &= check("searches handed to Google News are not retried",
                    len(retry(["weak", "fine", "gone"], {"weak"}, sources={"searxng", "google"})[0]), 3)
        ok &= check("retry_failed: false turns it off", len(retry(["weak", "fine", "gone"], {"weak"}, on=False)[0]), 3)
        lots = [f"n{i}" for i in range(120)]
        asked, _, _, text = retry(lots, set())
        ok &= check("retrying stops when none of the first 50 is answered (2 workers: at most one more)",
                    (50 <= len(asked) - 120 <= 51, "may be down or limiting us" in text), (True, True))
        ok &= check("retrying goes on when enough are answered", len(retry(lots, set(lots[:60]))[0]), 240)

        with unittest.TestCase().assertLogs("crawler", "WARNING") as logs:
            crawl_feed(tmp / "deadfeed", STORIES[:1], broken="two")
        ok &= check("failed feeds are named again at the end of the run",
                    logs.output[-1], "WARNING:crawler:1 of 2 feeds could not be read: two")
        with unittest.TestCase().assertNoLogs("crawler", "WARNING"):
            crawl_feed(tmp / "livefeed", STORIES[:1])
        failed = pipeline.discover._not_answered
        dead = [["bing news", "parsing error"], ["brave.news", "too many requests"]]
        ok &= check("all engines failed / one failed, one silent / results came anyway / none failed",
                    (failed({"results": [], "unresponsive_engines": dead}),
                     failed({"results": [], "unresponsive_engines": dead[1:]}),
                     failed({"results": [{}], "unresponsive_engines": dead}),
                     failed({"results": [], "unresponsive_engines": []})), (True, True, False, False))

        # When run_with_searxng is true, both Google News and SearXNG run in parallel (capped separately).
        parallel_cfg = config.load(ROOT)
        parallel_cfg.settings["google_news"]["delay_sec"] = 0
        parallel_cfg.settings["google_news"]["groups"] = []
        parallel_cfg.settings["google_news"]["run_with_searxng"] = True
        parallel_cfg.settings["google_news"]["max_queries_per_run"] = 1
        parallel_cfg.settings["searxng"]["delay_sec"] = 0
        parallel_cfg.settings["searxng"]["workers"] = 2
        parallel_cfg.settings["searxng"]["tiers"] = ["hot", "all"]
        parallel_cfg.settings["searxng"]["max_queries_per_run"] = 1
        parallel_cfg.settings["feeds"] = []
        parallel_google = []
        parallel_searxng = []
        pipeline.discover.from_google_news = lambda q, ua, when, edition, tier: parallel_google.append(
            (q, tier)) or []
        pipeline.discover.searxng_check = lambda *a: (True, "OK", 1)
        pipeline.discover.from_searxng = lambda q, cfg, ua, tier, lang: parallel_searxng.append(
            (q, tier)) or []
        try:
            REAL_DISCOVER_ALL(parallel_cfg, Store(tmp / "parallel.db"), route_queries, "test")
        finally:
            pipeline.discover.from_google_news = original_google
            pipeline.discover.searxng_check = original_searxng_check
            pipeline.discover.from_searxng = original_searxng
        ok &= check("parallel mode runs both Google and SearXNG up to max_queries_per_run",
                    (parallel_google, parallel_searxng),
                    ([("primary", "hot")], [("primary", "hot")]))

        limited = config.load(ROOT)
        limited.settings["google_news"]["delay_sec"] = 0
        limited.settings["google_news"]["groups"] = ["npci_entity"]
        limited.settings["feeds"] = []
        limited_seen = []
        pipeline.discover.from_google_news = lambda q, ua, when, edition, tier: limited_seen.append(
            (q, tier)) or [cand("https://ex.com/npci-kept", "NPCI tightens UPI checks", tier=tier)]
        pipeline.discover.searxng_check = lambda *a: (False, "unavailable", 0)
        limited_store = Store(tmp / "limited.db")
        try:
            REAL_DISCOVER_ALL(limited, limited_store, [
                ("NPCI", "hot", "en-IN", "3h", NOW),
                ("Bitcoin price", "all", "en-IN", "3h", NOW),
            ], "test")
        finally:
            pipeline.discover.from_google_news = original_google
            pipeline.discover.searxng_check = original_searxng_check
        ok &= check("Google News searches only the configured groups", limited_seen, [("NPCI", "hot")])
        waiting = limited_store.queue_waiting()
        ok &= check("links of a finished search wait in the queue, with their dates",
                    [(d["url"], d["published"], d["extra"]["since"]) for d in waiting],
                    [("https://ex.com/npci-kept", NOW, NOW)])

        # The queue: a result removes a link, handled links do not enter, and leftovers are not kept for ever.
        q = limited_store
        q.record("https://ex.com/npci-kept", "filtered")
        q.queue_put([cand("https://ex.com/npci-kept", "again"), cand("https://ex.com/a", "a"), cand("https://ex.com/b", "b")])
        ok &= check("handled links leave the queue and stay out", [d["url"][-1] for d in q.queue_waiting()], ["a", "b"])
        q.db.execute("UPDATE queue SET added = ? WHERE url_hash = ?",
                     ((NOW - dt.timedelta(hours=25)).isoformat(timespec="seconds"), pipeline.url_hash("https://ex.com/a")))
        q.queue_put([cand("https://ex.com/a", "a")])      # found again: still the old link
        ok &= check("a link found over 24 hours ago is dropped", (q.queue_expire(24, 3), [d["url"][-1] for d in q.queue_waiting()]),
                    ([("a", "https://ex.com/a", True)], ["b"]))
        for _ in range(3):
            q.queue_try("https://ex.com/b")
        ok &= check("a link started again three times is dropped", (q.queue_expire(24, 3), q.queue_count()),
                    ([("b", "https://ex.com/b", False)], 0))
        old_db = sqlite3.connect(tmp / "older.db")
        old_db.execute("CREATE TABLE queue (url_hash TEXT PRIMARY KEY, data TEXT, added TEXT)")
        old_db.commit()
        old_db.close()
        older = Store(tmp / "older.db")
        older.queue_put([cand("https://ex.com/a", "a")])
        ok &= check("a database from before the queue counted tries still works", len(older.queue_waiting()), 1)

        # A crawl killed at each stage: the next run finishes its links, and saves nothing twice.
        for when, want in (("searching", {"resumed": 3, "saved_full": 3}),
                           ("saved", {"resumed": 3, "already_saved": 1, "saved_full": 2}),
                           ("recorded", {"resumed": 2, "saved_full": 2})):
            folder = tmp / f"killed-{when}"
            code = subprocess.run([sys.executable, "-X", "utf8", "-c", CRASH, str(ROOT), str(folder), when],
                                  capture_output=True, timeout=120).returncode
            got = crawl_feed(folder, [])
            store_ = Store(folder / "data" / "crawler.db")
            ok &= check(f"killed while {when}: the next run finishes the links", (code, got), (9, want))
            ok &= check(f"killed while {when}: three files, nothing left over",
                        (len(list((folder / "out").rglob("*.md"))), store_.queue_count(), store_.stats()), (3, 0, {"saved": 3}))
            ok &= check(f"killed while {when}: the run after that starts clean", crawl_feed(folder, []), {})

        # What the log says about an interruption, and about links given up.
        import logging
        folder, said = tmp / "logged", []
        store_ = Store(folder / "data" / "crawler.db")
        store_.run_started(dt.datetime(2026, 12, 30, 9, 9, tzinfo=dt.timezone.utc))
        store_.queue_put([cand("https://ex.com/o1", "Old story"), cand("https://ex.com/t1", "Tried story"),
                          cand("https://ex.com/ok", "UPI payments grow")])
        store_.db.execute("UPDATE queue SET added = '2026-01-01' WHERE data LIKE '%Old story%'")
        store_.db.execute("UPDATE queue SET tries = 3 WHERE data LIKE '%Tried story%'")
        store_.db.commit()
        listener = logging.Handler()
        listener.emit = lambda r: said.append(r.getMessage()) if r.levelno >= logging.WARNING or "dropped" in r.msg else None
        crawl_log = logging.getLogger("crawler")
        level = crawl_log.level
        crawl_log.addHandler(listener)
        crawl_log.setLevel(logging.INFO)
        try:
            got = crawl_feed(folder, [])
            first_said, said[:] = list(said), []
            crawl_feed(folder, [])
        finally:
            crawl_log.removeHandler(listener)
            crawl_log.setLevel(level)
        ok &= check("the log reports an unfinished run and the links given up", (first_said, got.get("dropped")),
                    (["the run started 30 Dec 14:39 IST did not finish; 3 links left",
                      "dropped 2 leftover links: 1 over 24 hours old, 1 after 3 tries",
                      "dropped: Old story  (https://ex.com/o1)", "dropped: Tried story  (https://ex.com/t1)"], 2))
        ok &= check("a run after a finished one reports nothing", said, [])

        # An error or Ctrl+C reaches the log file, not only the screen.
        for error, want_code, want in (("RuntimeError('disk full')", 1, ("crawler stopped by an error", "RuntimeError: disk full")),
                                       ("KeyboardInterrupt()", 130, ("crawler stopped by the user (Ctrl+C)",))):
            folder = tmp / f"stopped-{want_code}"
            folder.mkdir()
            shutil.copy(ROOT / "config" / "keywords.yml", folder)
            (folder / "settings.yml").write_text(yaml.safe_dump({
                "output_dir": str(folder / "out"), "data_dir": str(folder / "data"), "log_dir": str(folder / "logs")}), encoding="utf-8")
            code = subprocess.run([sys.executable, "-X", "utf8", "-c", "import sys; sys.path.insert(0, sys.argv.pop(1)); import crawl\n"
                                   f"def run(*a, **k): raise {error}\ncrawl.pipeline.run = run\nsys.exit(crawl.main())",
                                   str(ROOT), "--config", str(folder)], capture_output=True, timeout=120).returncode
            text = "".join(p.read_text(encoding="utf-8") for p in (folder / "logs" / "crawler").glob("*.log"))
            ok &= check(f"logged: {want[0]}", (code, [w in text for w in want]), (want_code, [True] * len(want)))

        # After an interruption, searches it finished within the hour are not repeated.
        skip_cfg, skip = config.load(ROOT), Store(tmp / "skip.db")
        everything = len(pipeline.pick_queries(skip_cfg, skip, ["hot"])[0])
        ago = {m: dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=m) for m in (20, 40, 80, 100, 120)}
        for name, m in (("NPCI", 20), ("NPCI circular", 80), ("NPCI board", 120)):
            skip.searched("en-IN|" + name)
            skip.commit_searched(ago[m])

        def skipped(cut_short):
            left = {x[0] for x in pipeline.pick_queries(skip_cfg, skip, ["hot"], cut_short)[0]}
            return sorted({"NPCI", "NPCI circular", "NPCI board"} - left), everything - len(left)
        ok &= check("searches just finished are skipped only after an interruption",
                    (skipped(None), skipped(ago[100]), skipped(ago[20])), (([], 0), (["NPCI"], 1), ([], 0)))
        ok &= check("the first of several interrupted runs counts, a finished one does not",
                    (skip.run_started(ago[40]), skip.run_started(ago[20]) == ago[40].replace(microsecond=0),
                     skip.run_finished(), skip.run_started(ago[20])), (None, True, None, None))

        # Parallel downloads still keep the pause between two requests to one site.
        import time
        f = Fetcher({"user_agent": "test", "per_domain_delay_sec": 0.2})
        stamps = []
        threads = [threading.Thread(target=lambda: (f._wait_for("one.site"), stamps.append(time.monotonic())))
                   for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        stamps.sort()
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        ok &= check("same-site requests spaced out across threads", min(gaps) >= 0.18, True)

        # Run lock: a second run is refused while the first holds the lock.
        from crawler.runlock import AlreadyRunning, run_lock
        lock = tmp / "x.lock"
        with run_lock(lock):
            try:
                with run_lock(lock):
                    second = "started"
            except AlreadyRunning:
                second = "refused"
        ok &= check("second run refused while one is running", second, "refused")
        with run_lock(lock):
            pass                # released at the end of the block, though the file stays
        holder = subprocess.Popen(
            [sys.executable, "-c", "import os, sys, time; sys.path.insert(0, sys.argv[1]); from pathlib import Path\n"
             "from crawler.runlock import run_lock\n"
             "with run_lock(Path(sys.argv[2])): print(os.getpid(), flush=True); time.sleep(60)", str(ROOT), str(lock)],
            stdout=subprocess.PIPE, text=True)
        try:
            holder_pid = holder.stdout.readline().strip()     # not holder.pid: in a Windows .venv that is only a launcher
            try:
                with run_lock(lock):
                    while_held = "started"
            except AlreadyRunning as e:
                while_held = f"pid {holder_pid} " in str(e)      # says who holds it
        finally:
            holder.kill()
            holder.wait()
        for _ in range(50):         # the system lets go of a killed process's lock within moments
            try:
                with run_lock(lock):
                    after = "started"
                break
            except AlreadyRunning:
                after = "refused"
                time.sleep(0.1)
        ok &= check("lock held by another process, then that process killed", (while_held, after), (True, "started"))

        # Catch-all feed items need a keyword in the headline; undated links
        # whose page turns out to be old, or has no date at all, are dropped.
        cfg2 = config.load(ROOT)
        cfg2.settings["output_dir"] = str(tmp / "out2")
        cfg2.settings["data_dir"] = str(tmp / "data2")
        section = cand("https://ex.com/biz", "Markets close higher")
        section.extra["needs_title_keyword"] = True
        section_hit = cand("https://ex.com/biz-upi", "UPI payments hit a record")
        section_hit.extra["needs_title_keyword"] = True
        undated = cand("https://ex.com/undated", "UPI payments outage", published=None)
        no_date = cand("https://ex.com/nodate", "UPI payments outage again", published=None)
        pipeline.discover_all = lambda *a, **k: [section, section_hit, undated, no_date]
        old_day = (NOW - dt.timedelta(days=20)).date().isoformat()
        Fetcher.fetch = lambda self, url: {"ok": True, "final_url": url, "title": "",
                                           "text": "UPI payments news." + FILLER,
                                           "date": old_day if url.endswith("undated") else ""}
        got = dict(pipeline.run(cfg2, force_tiers=["all"], sources={"google"}))
        ok &= check("section feed + undated old page", got,
                    {"skipped_no_keyword": 1, "saved_full": 1, "old": 1, "no_date": 1})

        # Junk headlines and non-English pages are skipped before download;
        # "NETC" / "toll plaza" alone need FASTag-type context.
        cfg3 = config.load(ROOT)
        cfg3.settings["output_dir"] = str(tmp / "out3")
        cfg3.settings["data_dir"] = str(tmp / "data3")
        pages3 = {
            "https://ex.com/navy": "NETC modernizes the Navy training catalog with new search tools." + FILLER,
            "https://ex.com/crash": "A truck crashed into a car near the toll plaza; police registered a case." + FILLER,
            "https://ex.com/toll": "NHAI said the toll plaza will move to cashless FASTag payments." + FILLER,
            "https://ex.com/de-body": ("Die Bundesbank hat heute die Zinsen für Kredite erhöht, und die Banken "
                                       "sind nach dem Beschluss nicht mehr bereit, mit UPI und der Zahlung zu "
                                       "arbeiten. ") * 20,
        }
        pipeline.discover_all = lambda *a, **k: [
            cand("https://ex.com/table", "Table 178: Numbers of Foreign Tourist Visits"),
            cand("https://ex.com/ipo", "Tmc Transformers IPO Allotment Status: Check Online"),
            cand("https://ex.com/visa", "India e-Visa Now Costs $0 for Vietnam"),
            cand("https://ex.com/visa-upi", "UPI payments now accepted for e-Visa fees"),
            cand("https://ex.com/de", "Kryptobörsen: Nach dem Krypto-Ausverkauf legt der Bitcoin wieder zu"),
            cand("https://ex.com/hi", "&#2327;&#2357;&#2352;&#2381;&#2344;&#2352; &#2325;&#2366; &#2360;&#2381;"),
            cand("https://ex.com/de-body", "Bundesbank UPI"),
            cand("https://ex.com/navy", "NETC modernizes Navy training catalog"),
            cand("https://ex.com/crash", "Truck crashes near toll plaza"),
            cand("https://ex.com/toll", "Toll plaza goes cashless"),
        ]
        Fetcher.fetch = lambda self, url: {"ok": True, "final_url": url, "title": "",
                                           "text": pages3.get(url, "UPI payments news." + FILLER)}
        got = dict(pipeline.run(cfg3, force_tiers=["all"], sources={"google"}))
        ok &= check("junk headlines, other languages, NETC/toll plaza context", got,
                    {"junk_title": 3, "not_english": 3, "filtered": 2, "saved_full": 2})

        # Google rate limit while decoding: wait, then try the link again.
        f = Fetcher({"user_agent": "t", "google_retry_waits_sec": [0, 0]})
        replies = iter([(None, "Failed to fetch data attributes from Google News."), ("https://real/1", "")])
        Fetcher._decode_once = staticmethod(lambda url: next(replies))
        Fetcher.resolve_google_news = REAL_RESOLVE   # undo the stub set by run_pipeline
        got = f.resolve_google_news("https://news.google.com/rss/articles/x")
        replies = iter([(None, "Failed to fetch data attributes")] * 3)
        got2 = f.resolve_google_news("https://news.google.com/rss/articles/y")
        ok &= check("Google 429: wait and retry, then give up", (got, got2), ("https://real/1", None))

        # Look-back windows when checking dates.
        rel4 = Relevance(cfg)
        ok &= check("'UPI transactions' is about payments, UPI the news agency is not",
                    [rel4.context_problem(t, rel4.matched(t)) for t in
                     ("UPI sets new record with 26B transactions in December", "Storm hits the coast, UPI reports")],
                    [None, "'UPI' without context"])
        three_h = NOW - dt.timedelta(hours=3)
        ok &= check("published inside / before the search's window",
                    (rel4.too_old(NOW - dt.timedelta(hours=2), three_h), rel4.too_old(NOW - dt.timedelta(hours=5), three_h)),
                    (False, True))
        ok &= check("an article that was new when its run started stays so while it waits",
                    (rel4.too_old(NOW - dt.timedelta(hours=53), NOW - dt.timedelta(hours=54)),
                     rel4.too_old(NOW - dt.timedelta(hours=53))), (False, True))
        today = pipeline._ist_end_of_day(dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).date().isoformat())
        ok &= check("a page dated only 'today' is kept, 'yesterday' is not",
                    (rel4.too_old(today, three_h), rel4.too_old(today - dt.timedelta(days=1), three_h)), (False, True))

        # No per-run article cap: a legacy cap setting must not truncate downloads.
        cfg5 = config.load(ROOT)
        cfg5.settings["output_dir"] = str(tmp / "out5")
        cfg5.settings["data_dir"] = str(tmp / "data5")
        cfg5.settings["fetch"]["max_articles_per_run"] = 1
        first = [cand("https://ex.com/q1", "UPI payments record high"), cand("https://ex.com/q2", "UPI payments outage fixed")]
        pipeline.discover_all = lambda *a, **k: list(first)
        Fetcher.fetch = lambda self, url: {"ok": True, "final_url": url, "title": "", "text": "UPI payments news." + FILLER}
        got1 = dict(pipeline.run(cfg5, force_tiers=["all"], sources={"google"}))
        pipeline.discover_all = lambda *a, **k: []
        got2 = dict(pipeline.run(cfg5, force_tiers=["all"], sources={"google"}))
        ok &= check("all candidate articles are fetched without a cap",
                    (got1.get("saved_full"), got1.get("deferred"), got2.get("saved_full")), (2, None, None))

        # Versions: a saved article is never overwritten. Changed text on a later
        # visit is saved as an extra "-v2" file; unchanged text saves nothing.
        cfg6 = config.load(ROOT)
        cfg6.settings["output_dir"] = str(tmp / "out6")
        cfg6.settings["data_dir"] = str(tmp / "data6")
        cfg6.settings["versions"] = {"enabled": True, "recheck_hours": 0, "recheck_days": 3,
                                     "max_per_run": 10, "similarity_below": 0.95}
        story = cand("https://ex.com/story", "UPI payments rule explained")
        pipeline.discover_all = lambda *a, **k: [story]
        page = {"text": "NPCI explained the new UPI payments rule." + FILLER}
        Fetcher.fetch = lambda self, url: {"ok": True, "final_url": url, "title": "", "text": page["text"]}

        def files():
            return sorted(p.name for p in (tmp / "out6").rglob("*.md"))

        got = dict(pipeline.run(cfg6, force_tiers=["all"], sources={"google"}))
        ok &= check("version 1 saved", (got.get("saved_full"), len(files())), (1, 1))
        first = next((tmp / "out6").rglob("*.md"))
        first_bytes = first.read_bytes()

        got = dict(pipeline.run(cfg6, force_tiers=["all"], sources={"google"}))
        ok &= check("same text again: no new file", (got.get("recheck_unchanged"), len(files())), (1, 1))

        page["text"] = ("NPCI explained the new UPI payments rule." + FILLER
                        + " The regulator added a new limit and a deadline for banks to comply." * 12)
        got = dict(pipeline.run(cfg6, force_tiers=["all"], sources={"google"}))
        ok &= check("changed text: new version saved", (got.get("new_versions"), len(files())), (1, 2))
        ok &= check("old version file untouched", first.read_bytes(), first_bytes)
        newest = next(p for p in (tmp / "out6").rglob("*-v2.md"))
        meta2 = yaml.safe_load(newest.read_text(encoding="utf-8").split("---")[1])
        ok &= check("new version points back to the old one",
                    (meta2["version"], meta2["previous_version"].endswith(first.name)), (2, True))

        got = dict(pipeline.run(cfg6, force_tiers=["all"], sources={"google"}))
        ok &= check("new text seen again: no third file", (got.get("recheck_unchanged"), len(files())), (1, 2))

        cfg6.settings["versions"]["enabled"] = False
        page["text"] = "Something entirely different about UPI payments." + FILLER * 2
        got = dict(pipeline.run(cfg6, force_tiers=["all"], sources={"google"}))
        ok &= check("versions switched off: article skipped", (got.get("already_seen"), len(files())), (1, 2))

        print("ALL TESTS PASSED" if ok else "SOME TESTS FAILED")
        return 0 if ok else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
