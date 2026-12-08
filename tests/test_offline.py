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

import yaml  # noqa: E402

from crawler import config, contacts, pipeline  # noqa: E402
from crawler.discover import Candidate  # noqa: E402
from crawler.fetch import Fetcher  # noqa: E402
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
