"""Offline test of wiki_update.py with a fake model. No Ollama needed."""
from __future__ import annotations

import datetime as dt
import json
from collections import Counter
import sys
import contextlib
import io
import tempfile
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wiki import update as wiki_update  # noqa: E402
from wiki.entrystore import EntryStore  # noqa: E402
from wiki import query as wiki_query  # noqa: E402
from wiki import newsindex  # noqa: E402
import crawler.save as save_module  # noqa: E402
from crawler.save import save_article  # noqa: E402

GOOD = {"topic": "UPI fraud", "summary": "NPCI issued | new rules.", "npci_relevant": True,
        "why": "Changes UPI checks.", "impact_type": "risk", "size": "high", "horizon": "now",
        "business_lines": ["UPI"], "is_law": False, "law_status": "not applicable", "is_scam": True}


def stored(base: Path) -> dict:
    store = EntryStore(base / "wiki_entries.db")
    try:
        return store.all()
    finally:
        store.close()


REAL_ASK_MODEL, REAL_SHORT_CALL = wiki_update.ask_model, wiki_update._short_call




def main() -> None:
    wiki_update.ask_links = lambda *a, **k: {"links": []}   # no Ollama in tests
    wiki_update.ask_merges = lambda *a, **k: {"merges": []}
    wiki_update.ask_topic = lambda *a, **k: "UPI fraud"     # follow-up for headline topics

    # A headline as the topic: one follow-up asks for a subject name; an
    # entry from before the check with a headline topic is read again once.
    assert wiki_update.topic_problem("Stock markets turn negative after initial gains; IT, metal stocks drag", "x")
    assert wiki_update.topic_problem("Tata Sons vs Tata Trusts", "Tata Sons vs Tata Trusts: the rules") is None
    assert wiki_update.topic_problem("Fino Payments Bank Limited", "Fino Payments Bank Limited") is None   # a name is fine
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        p1 = save_article(base, {"title": "Fraudsters drain UPI accounts in Pune via fake KYC calls", "source": "E",
                                 "url": "https://ex.com/h1", "published": now, "status": "full"}, "UPI fraud text.")
        p2 = save_article(base, {"title": "Old one", "source": "E", "url": "https://ex.com/h2", "published": now,
                                 "status": "full"}, "UPI fraud text two.")
        rel2 = p2.relative_to(base).as_posix()
        st = EntryStore(base / "wiki_entries.db")
        st.put(rel2, {**GOOD, "topic": "Fraudsters drain UPI accounts in Pune via fake KYC calls", "title": "Old one",
                      "date": now[:10], "raw": rel2, "source": "E", "url": ""})
        st.close()
        asked = []
        wiki_update.ask_model = lambda *a: (asked.append(1), dict(GOOD, topic="Fraudsters drain UPI accounts in Pune via fake KYC calls"))[1]
        assert wiki_update.main(["--output-dir", tmp, "--max-files", "0"]) == 0
        got = stored(base)
        assert {e["topic"] for e in got.values()} == {"UPI fraud"}, {e["topic"] for e in got.values()}
        assert all(e["topic_checked"] for e in got.values()) and len(asked) == 2, len(asked)
        assert wiki_update.main(["--output-dir", tmp, "--max-files", "0"]) == 0 and len(asked) == 2   # not again

    long_body = ("# Background\n\n" + ("A detailed background statement. " * 50) +
                 "\n\n## Findings\n\n" + ("A separate finding with evidence. " * 50))
    sections = wiki_update.article_content_sections(long_body, "raw/long.md", max_chars=500)
    assert len(sections) > 2 and any(section["title"] == "Findings" for section in sections)
    assert all(long_body[section["start"]:section["end"]].strip() for section in sections)

    with tempfile.TemporaryDirectory() as tmp:
        fixed_now = dt.datetime(2025, 1, 2, 3, 4, tzinfo=save_module.IST)
        with patch("crawler.save.dt.datetime") as mock_datetime:
            mock_datetime.now.return_value = fixed_now
            path = save_article(Path(tmp), {"title": "IST check", "url": "https://ex.com/ist"}, "test")
            pay_path = save_article(
                Path(tmp),
                {"title": "UPI outage update", "url": "https://ex.com/upi", "npci_business_lines": ["UPI"]},
                "test",
            )
        assert mock_datetime.now.call_count == 2
        assert path.parent.parts[-4:] == ("financial-services-and-technology", "2025", "01", "02"), path
        assert pay_path.parent.parts[-4:] == ("payments", "2025", "01", "02"), pay_path

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        for name, status in (("one", "full"), ("two", "full"), ("bad", "full")):
            save_article(base, {"title": name, "source": "Example", "url": f"https://ex.com/{name}",
                                "published": now, "status": status, "npci_entities": ["NPCI"],
                                "global": name == "two"}, f"NPCI issued new rules. {name}")
        # An older article without a `contacts:` field: found in the text instead.
        save_article(base, {"title": "legacy", "source": "Example", "url": "https://ex.com/legacy",
                            "published": now, "status": "full"},
                     "NPCI issued new rules. Fraudsters called from 9876543210. Helpline 1800-120-1740. Ravi (9123456789) spoke.")
        # A newer one with the crawler's field.
        save_article(base, {"title": "fresh", "source": "Example", "url": "https://ex.com/fresh", "published": now,
                            "status": "full", "contacts": [
                                {"type": "phone", "value": "9876543210", "category": "scam_reported", "context": "x"},
                                {"type": "phone", "value": "9876543233", "category": "private"}]}, "NPCI issued new rules. two")

        assert len(list(base.glob("raw/*/????/??/??/*.md"))) == 5, "expected domain/year/month/day folders"

        def fake(url, model, num_ctx, system, user, think):
            if "# bad" in user:
                return {"topic": "x"}          # incomplete reply
            return dict(GOOD, topic="upi FRAUD" if "# two" in user else "UPI fraud")

        # Seed a legacy flat topic file to verify migration cleanup.
        legacy_topic = base / "wiki" / "topics" / "old-flat-topic.md"
        legacy_topic.parent.mkdir(parents=True, exist_ok=True)
        legacy_topic.write_text(f"{wiki_update.MARKER}\n# Old\n", encoding="utf-8")

        wiki_update.ask_model = fake
        args = ["--output-dir", tmp]
        assert wiki_update.main(args) == 1, "a failed article must fail the run"
        assert not legacy_topic.exists(), "legacy flat topic page should be cleaned up"
        topics = [p for p in (base / "wiki" / "topics").rglob("*.md") if p.name != "index.md"]
        assert [p.relative_to(base / "wiki" / "topics").as_posix() for p in topics] == [
            "fraud-and-cybersecurity/upi-fraud.md"
        ], topics
        page = topics[0].read_text(encoding="utf-8")
        assert page.count("- **") == 4
        # Links in depth-2 topic pages must resolve back to raw/.
        import re as _re
        raw_refs = _re.findall(r"\[raw\]\(<([^>]+)>\)", page)
        assert raw_refs and all((topics[0].parent / ref).resolve().exists() for ref in raw_refs), raw_refs
        global_digest = (base / "wiki" / "this-week-global.md").read_text(encoding="utf-8")
        assert "two" in global_digest, "global articles should remain in the global digest"
        tree_dir = base / "wiki" / "pageindex"
        read = lambda rel: json.loads((tree_dir / rel).read_text(encoding="utf-8"))
        pageindex = read("index.json")
        assert pageindex["format"] == "finance-news-pageindex-v4"
        assert pageindex["node"]["article_count"] == 4
        year = pageindex["node"]["children"][0]
        assert year["kind"] == "year" and year["file"].endswith("/index.json") and "children" not in year
        month = read(year["file"])["node"]["children"][0]
        assert month["kind"] == "month" and month["article_count"] == 4
        outline = read(month["file"])["node"]
        topic_entry = outline["children"][0]["children"][0]
        assert topic_entry["kind"] == "topic" and topic_entry["files"][0].count("/") == 2   # 2026/12/08.json
        day = read(topic_entry["files"][0])["node"]
        assert day["kind"] == "day" and day["article_count"] == 4
        domain = day["children"][0]
        topic = domain["children"][0]
        story = topic["children"][0]
        assert [domain["kind"], topic["kind"], story["kind"]] == ["domain", "topic", "story"]
        assert domain["title"] == "Fraud & Cybersecurity" and topic["title"] == "UPI"
        article = story["children"][0]
        assert article["kind"] == "article" and article["date"] and article["raw"].startswith("raw/")

        # The SQLite index: full-text search, entities, stories, passages.
        idx = newsindex.NewsIndex(base / "news_index.db")
        assert idx.count() == 4
        hits = idx.search("new rules", dates=None)
        assert hits and hits[0]["raw"].startswith("raw/")
        assert idx.search("new rules", dates=("1999-01-01", "1999-12-31")) == []
        secs = idx.best_sections(hits[0]["id"], "rules")
        assert secs and all(s["end"] > s["start"] for s in secs)
        npci = [e for e in idx.entity_graph()["nodes"] if e["name"] == "NPCI"]
        assert npci and npci[0]["articles"] == 4, npci   # every fake summary names NPCI
        idx.close()
        graph = json.loads((base / "wiki" / "relationships.json").read_text(encoding="utf-8"))
        assert graph["format"] == "finance-news-entity-graph-v2" and graph["generated_by"] == "wiki_update.py"
        assert (base / "wiki" / "entity-graph.md").exists() and \
            (base / "wiki" / "entities" / "organisations" / "npci.md").exists()
        assert (base / "wiki" / "topics" / "index.md").exists() and \
            (base / "wiki" / "entities" / "index.md").exists()

        def choose_first(query, parent, children, limit):
            return [child["id"] for child in children[:limit]]

        selected = wiki_query.navigate_tree(pageindex["node"], "UPI fraud", choose_first, max_articles=2,
                                            load=wiki_query.make_loader(tree_dir, None))
        assert len(selected) == 2 and all(item["raw"].startswith("raw/") for item in selected)

        # Scam numbers are grouped; private contacts are listed separately in full.
        scam = (base / "wiki" / "contacts" / "scam-identifiers.md").read_text(encoding="utf-8")
        assert scam.count("`9876543210`") == 1 and "| 2 |" in scam, scam
        private = (base / "wiki" / "contacts" / "private-contacts.md").read_text(encoding="utf-8")
        assert "`9123456789`" in private and "`9876543233`" in private, private
        assert "98XXXXXX33" not in private
        private_rows = (base / "wiki" / "contacts" / "private-contacts.csv").read_text(encoding="utf-8")
        assert "9123456789,phone,1," in private_rows and "9876543233,phone,1," in private_rows
        official = (base / "wiki" / "contacts" / "official-contacts.md").read_text(encoding="utf-8")
        assert "`1800-120-1740`" in official
        rows = (base / "wiki" / "contacts" / "scam-identifiers.csv").read_text(encoding="utf-8").splitlines()
        assert rows[0].startswith("identifier,") and rows[1].startswith("9876543210,phone,2,")
        assert "contacts/official-contacts.md" in (base / "wiki" / "index.md").read_text(encoding="utf-8")
        assert "contacts/private-contacts.md" in (base / "wiki" / "index.md").read_text(encoding="utf-8")
        assert (base / "wiki" / "companies" / "npci.md").exists()

        # Run again: only the failed article is retried, nothing is duplicated.
        seen = []
        wiki_update.ask_model = lambda *a: seen.append(a[4]) or GOOD
        assert wiki_update.main(args) == 0
        assert len(seen) == 1 and "# bad" in seen[0]
        assert topics[0].read_text(encoding="utf-8").count("- **") == 5

        # A re-fetched article replaces its old file: the old entry disappears.
        old = next(base.glob("raw/*/????/??/??/fresh-*.md"))
        old.unlink()
        assert wiki_update.main(args) == 0
        assert topics[0].read_text(encoding="utf-8").count("- **") == 4

        # Undated entries must never leak into this-week.md or this-week-global.md.
        undated_pages = wiki_update.build_pages([
            {**GOOD, "date": "undated", "title": "Undated local", "source": "Ex", "url": "https://ex.com/u1",
             "raw": "raw/u1.md", "global": False, "entities": []},
            {**GOOD, "date": "undated", "title": "Undated global", "source": "Ex", "url": "https://ex.com/u2",
             "raw": "raw/u2.md", "global": True, "entities": []},
        ])
        assert "Undated local" not in undated_pages["this-week.md"]
        assert "Undated global" not in undated_pages["this-week-global.md"]

        # A hand-written page is never overwritten.
        (base / "wiki" / "index.md").write_text("mine", encoding="utf-8")
        try:
            wiki_update.main(args)
        except RuntimeError:
            pass
        else:
            raise AssertionError("hand-written page was overwritten")
        assert (base / "wiki" / "index.md").read_text(encoding="utf-8") == "mine"
    # No limit (--max-files 0): every new article is done in one run, including
    # one that a crawl saves while the update is running.
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        for name in ("a1", "a2", "a3"):
            save_article(base, {"title": name, "source": "Example", "url": f"https://ex.com/{name}",
                                "published": now, "status": "full"}, name)
        calls = []

        def saving(*a):
            if not calls:
                save_article(base, {"title": "late", "source": "Example", "url": "https://ex.com/late",
                                    "published": now, "status": "full"}, "late")
            calls.append(a[4])
            return GOOD

        wiki_update.ask_model = saving
        assert wiki_update.main(["--output-dir", tmp, "--max-files", "0"]) == 0
        entries = stored(base)
        assert len(calls) == 4 and len(entries) == 4, (len(calls), len(entries))
        # With a limit, the rest waits.
        for name in ("b1", "b2", "b3"):
            save_article(base, {"title": name, "source": "Example", "url": f"https://ex.com/{name}",
                                "published": now, "status": "full"}, name)
        assert wiki_update.main(["--output-dir", tmp, "--max-files", "2"]) == 0
        assert len(stored(base)) == 6

    # Topic merges: the shared subject must be named on both sides; merges are
    # logged and can be undone, after which the topic is not merged again.
    assert wiki_update._names_subject("SpiceJet", "SpiceJet share suspension", [])
    assert not wiki_update._names_subject("Walmart", "Snowflake Inc", ["Snowflake growth"])
    assert not wiki_update._names_subject("", "SpiceJet", [])
    assert not wiki_update._names_subject("tax policy", "Japan restaurant support", ["restaurants get support"])
    sensex = ["Sensex falls 400 points: what is weighing on Dalal Street?"]
    dalal = ["Stock Market Today: Sensex opens above 84,600"]
    assert wiki_update._merge_allowed(
        "Dalal Street", "Sensex Today", sensex, "Dalal Street Market Performance", dalal)
    assert wiki_update._merge_allowed(
        "SpiceJet", "SpiceJet Share Suspension", ["SpiceJet stock suspended"], "SpiceJet", ["SpiceJet seeks funding"])
    assert wiki_update._shorter_page("SpiceJet share suspension", ["SpiceJet", "UPI"]) == "SpiceJet"
    assert wiki_update._shorter_page("Gold and silver prices fall after Fed decision", ["Silver Price"]) == \
        "Gold and silver prices fall after Fed decision"
    assert wiki_update._shorter_page("UPI market share cap", ["UPI"]) == "UPI market share cap"
    assert not wiki_update._merge_allowed(
        "Impact of Fed rate decisions on gold", "Gold Price Correction",
        ["Gold prices fall after the Fed decision"], "Fed Interest Rate Decision",
        ["Fed raises rates by 25 bps"])
    assert not wiki_update._merge_allowed(
        "Tax policy changes", "Japan Restaurant Tax Support",
        ["Japan govt. sets financial support for restaurants"], "Capital Gains Tax 2027",
        ["What is LTCG and STCG?"])
    assert not wiki_update._merge_allowed(
        "ED fraud actions", "Assam Investment Fraud",
        ["ED traces money from Assam depositors"], "GoMillions Fraud Case",
        ["ED attaches flats in Guwahati"])
    assert not wiki_update._merge_allowed(
        "silver price", "Silver Price",
        ["Silver price crashes 64 percent from its record high"],
        "Gold and silver prices fall after Fed decision",
        ["Gold falls from a 3-week peak as the Fed outlook dents appeal"])
    assert not wiki_update._merge_allowed(
        "OYO IPO", "Six Mainboard IPOs Open On December 11",
        ["Six Mainboard IPOs Open On December 11 As Atomberg And OYO Begin Bidding"],
        "OYO IPO", ["Beyond SoftBank: Oyo IPO faces toughest investor scrutiny yet"])
    assert not wiki_update._merge_allowed(
        "Unnati Agri Commerce", "Unnati Agri Commerce",
        ["Agri commerce platform Unnati begins lending to crop input retailers"],
        "Universal Commerce Protocol",
        ["Commerce Enables BigCommerce Merchants to Integrate UCP Across Google"])
    assert wiki_update._merge_allowed(
        "Fed Interest Rate Decision", "FOMC Interest Rate Decision",
        ["December FOMC Meeting: Unanimous Rate Hike, Interest Rate Forecast at 4.6 percent"],
        "Fed Interest Rate Decision",
        ["Stock market today: Major indexes fall after Fed raises interest rates"])
    assert wiki_update._merge_allowed(
        "Payments Regulatory Board", "Payments Regulatory Board",
        ["Second Meeting of Payments Regulatory Board"],
        "RBI PRB Digital Payment Review",
        ["RBI Payments Regulatory Board reviews digital payment security measures"])
    # Rare words count for more than common ones.
    w = wiki_query.word_weights(["RBI bank rules", "RBI bank fines", "RBI bank data", "Sovereign gold redemption"])
    assert wiki_query.title_overlap("RBI bank gold", "Gold prices", w) > wiki_query.title_overlap("RBI bank gold", "RBI bank", w)
    assert wiki_query.title_overlap("RBI bank", "RBI bank rules") == 2
    ranked = wiki_query.rank_named([
        {"title": "NSE changes tick size", "date": "2026-12-11"},
        {"title": "NSE market value tops Rs 6 lakh crore", "date": "2026-12-10"},
    ], "Why did the NSE market value cross Rs 6 lakh crore?", limit=1)
    assert ranked[0]["title"].startswith("NSE market value")
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        titles = {"sj1": "SpiceJet", "sj2": "SpiceJet", "sj3": "SpiceJet share suspension",
                  "wm": "Walmart stock", "sf": "Snowflake stock"}
        for name, title in titles.items():
            save_article(base, {"title": f"{title} {name}", "source": "Example", "url": f"https://ex.com/{name}",
                                "published": now, "status": "full"}, name)
        topic_of = {"SpiceJet": "SpiceJet", "SpiceJet share suspension": "SpiceJet share suspension",
                    "Walmart stock": "Walmart stock", "Snowflake stock": "Snowflake stock"}

        def by_title(url, model, num_ctx, system, user, think):
            title = next(t for t in sorted(topic_of, key=len, reverse=True) if f'"title": "{t}' in user)
            return dict(GOOD, topic=topic_of[title])

        wiki_update.ask_model = by_title
        wiki_update.ask_merges = lambda *a, **k: {"merges": [
            {"topic": "SpiceJet share suspension", "into": "SpiceJet", "same_subject": "SpiceJet"},
            {"topic": "Walmart stock", "into": "Snowflake stock", "same_subject": "Walmart"}]}
        wiki_update.confirm_merge = lambda *a, **k: True
        assert wiki_update.main(["--output-dir", tmp]) == 0
        topics_now = {e["title"]: e["topic"] for e in stored(base).values()}
        assert topics_now["SpiceJet share suspension sj3"] == "SpiceJet", topics_now
        assert topics_now["Walmart stock wm"] == "Walmart stock", "merge without a shared subject"
        store = EntryStore(base / "wiki_entries.db")
        merges = store.merges()
        store.close()
        assert [(m["topic"], m["into"], len(m["raws"])) for m in merges] == \
            [("SpiceJet share suspension", "SpiceJet", 1)], merges
        assert wiki_update.main(["--output-dir", tmp, "--undo-merge", "spicejet share suspension"]) == 0
        topics_now = {e["title"]: e["topic"] for e in stored(base).values()}
        assert topics_now["SpiceJet share suspension sj3"] == "SpiceJet share suspension", topics_now
        assert list((base / "wiki" / "topics").rglob("spicejet-share-suspension.md")), "undone topic page missing"
        store = EntryStore(base / "wiki_entries.db")
        assert store.merges() == [] and store.resolve_topic("SpiceJet share suspension") == "SpiceJet share suspension"
        assert "SpiceJet share suspension" in store.reviewed()
        store.close()
    wiki_update.ask_merges = lambda *a, **k: {"merges": []}

    # A proposed merge is looked at again on its own, and a chain cannot carry a topic onto a page it was
    # never compared with.
    class _NoLinks:
        class db:
            @staticmethod
            def execute(*a):
                return type("R", (), {"fetchall": lambda self: []})()

        def _hubs(self):
            return set()

    with tempfile.TemporaryDirectory() as tmp:
        sizes = {"Kaveri outage": 1, "Kaveri app outage": 2, "Kaveri web outage": 3}
        entries = {f"raw/{t}/{i}.md": {"topic": t, "title": f"{t} {i}", "date": "2026-12-01"}
                   for t, n in sizes.items() for i in range(n)}
        wiki_update.ask_merges = lambda *a, **k: {"merges": [
            {"topic": "Kaveri outage", "into": "Kaveri app outage", "same_subject": "Kaveri outage"},
            {"topic": "Kaveri app outage", "into": "Kaveri web outage", "same_subject": "Kaveri outage"}]}
        for refused, expect in ((("Kaveri outage", "Kaveri web outage"), {"Kaveri app outage", "Kaveri web outage"}),
                                (None, {"Kaveri web outage"})):
            asked = []

            def confirm(url, model, num_ctx, topic, heads, into, into_heads, think=False):
                asked.append((topic, into))
                return (topic, into) != refused

            wiki_update.confirm_merge = confirm
            rows = {k: dict(v) for k, v in entries.items()}
            store = EntryStore(Path(tmp) / f"{len(expect)}.db")
            with contextlib.redirect_stdout(io.StringIO()):
                wiki_update.merge_topics(_NoLinks(), rows, store, "http://x", "m", {"num_ctx": 8192})
            store.close()
            assert ("Kaveri outage", "Kaveri web outage") in asked, asked
            left = {e["topic"] for e in rows.values()}
            assert (left == expect if refused is None else "Kaveri app outage" in left), (refused, left)
    wiki_update.ask_merges = lambda *a, **k: {"merges": []}

    settings = wiki_update.config_mod.load(ROOT).settings
    for name in ("mac_16gb", "rtx_5080"):
        used, profile = wiki_update.load_profile(settings, name)
        assert used == name and {"model", "url", "num_ctx", "max_chars", "max_files"} <= set(profile)
    configured = settings["wiki"].get("profile") or "auto"                     # the profile settings.yml names (or auto)
    assert wiki_update.load_profile(settings, None)[0] in (configured, "mac_16gb", "rtx_5080")
    wiki_update.backend.use(None)                                               # a profile may switch the backend; back to Ollama

    # Same article, same answer: every model call is sent with temperature 0 and a fixed seed.
    sent = []

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"message": {"content": json.dumps({"topic": "UPI"})}}

    real_post = wiki_update.requests.post
    wiki_update.requests.post = lambda url, json=None, **k: sent.append(json["options"]) or _Resp()
    try:
        REAL_ASK_MODEL("u", "m", 4096, "s", "u")
        REAL_SHORT_CALL("u", "m", 4096, "s", "u", False, {})
    finally:
        wiki_update.requests.post = real_post
    assert [(o["temperature"], o["seed"]) for o in sent] == [(0, 42), (0, 42)], sent

    # A headline-style page name is never offered to the model as an existing topic.
    class _Idx:
        def _hubs(self):
            return set()
    counts = Counter({"Gold Prices": 3, "Gold and silver prices fall after Fed decision": 2,
                      "Gold: what next?": 1, "UPI": 5})
    offered = wiki_update.relevant_topics(_Idx(), None, counts, list(counts), "Gold prices rise again", "")
    assert offered == ["Gold Prices", "UPI"], offered
    # The other end of a follow-up chain is added after the model's picks: the linked candidate that
    # shares the most words with the question first, never more than `extra`, never past the limit.
    pool = [{"id": i, "title": t, "summary": "", "date": d} for i, t, d in (
        ("a", "Final directions on concentration norms", "2026-12-11"),
        ("b", "Concentration risk directions draft for rural banks", "2026-08-06"),
        ("c", "Concentration risk directions repeal notice", "2026-12-10"),
        ("d", "Unrelated gold price story", "2026-12-11"),
        ("e", "Concentration risk directions amendment", "2026-12-10"))]
    links = [{"article_id": "a", "other_id": "b"}, {"article_id": "c", "other_id": "a"},
             {"article_id": "a", "other_id": "e"}, {"article_id": "d", "other_id": "d"}]
    q = "How did the final concentration risk directions change the draft for rural banks?"
    got = [c["id"] for c in wiki_query.add_linked(links, [pool[0]], pool, q, limit=8)]
    assert got == ["a", "b", "c"], got                    # the draft first, then one more; 'd' is not linked
    assert [c["id"] for c in wiki_query.add_linked(links, [pool[0]], pool, q, limit=2)] == ["a", "b"]
    assert [c["id"] for c in wiki_query.add_linked(links, [pool[0]], pool, q, limit=1)] == ["a"]
    assert [c["id"] for c in wiki_query.add_linked([], [pool[0]], pool, q, limit=8)] == ["a"]
    # Evidence budget: short articles are read whole, and the long ones share what is left.
    assert wiki_query.split_budget(16384, [1700, 16000, 16000, 1200]) == [1700, 6742, 6742, 1500]
    assert wiki_query.split_budget(16384, [5000, 6000]) == [5000, 6000]
    assert wiki_query.split_budget(16384, [None, None]) == [8192, 8192]
    assert wiki_query.split_budget(16384, [30000], cap=16000) == [16000]
    assert wiki_query.split_budget(16384, [30000]) == [16384]      # the default cap leaves the share to the context window
    assert wiki_query.split_budget(65536, [30000, 1700]) == [30000, 1700]
    assert wiki_query.without_title_words(
        "How did the final concentration risk directions cap deposits kept with a single bank?",
        "Rural Co-operative Banks - Concentration Risk Management Directions, 2026") == \
        "How did the final cap deposits kept with a single"
    body = ("Directions on exposure. Title words repeat here: concentration risk directions rural banks. "
            "The deposits kept with any single bank shall not exceed 5 per cent of total deposits. "
            "Exposure limit table for each deposit size of the bank.")
    keys = wiki_query.key_sentences(body, "How did the directions change the cap on deposits kept with a single bank?",
                                    "Concentration Risk Directions for Rural Banks")
    assert keys == ["The deposits kept with any single bank shall not exceed 5 per cent of total deposits."], keys
    assert wiki_query.key_sentences("Short.", "anything about deposits", "Title") == []
    # Keyword search is also used when no candidate looks like the question.
    q4 = "Compare India's monthly current account deficit in the two most recent balance of payments releases."
    assert not wiki_query._titles_match([{"title": "India-US trade pact not yet operational"},
                                         {"title": "FINO Payments Bank share price"}], q4)
    one = {"title": "Developments in India's Balance of Payments for the Month of September 2026"}
    two = {"title": "Developments in India's Balance of Payments for the Month of October 2026"}
    assert not wiki_query._titles_match([one], q4)           # a comparison needs both reports
    assert wiki_query._titles_match([one, two], q4)
    assert not wiki_query._titles_match([], q4)

    body = ("RBI/2026-27/328 Directions, 2026 December 10, 2026. Intro words. "
            "The deposits kept with any single bank shall not exceed 5 per cent of total deposits. "
            "Table of exposure ceilings by deposit size.")
    note = wiki_query.quoted_notes(body, "How did the cap on deposits kept with a single bank change?", "Directions 2026")
    assert "- The deposits kept with any single bank shall not exceed 5 per cent of total deposits." in note, note
    assert "The document opens: RBI/2026-27/328 Directions, 2026 December 10, 2026." in note, note
    assert wiki_query.quoted_notes("Nothing here.", "cap on deposits kept with a single bank", "T") == ""

    # A sentence is judged against the whole evidence of its source, not only the shortened notes the model saw.
    class _R:
        def __init__(self, content): self.content = content
        def raise_for_status(self): pass
        def json(self): return {"message": {"content": self.content}}
    real_post2 = wiki_query.requests.post
    try:
        wiki_query.requests.post = lambda url, json=None, **k: _R(
            "The cap is 5 per cent of total deposits [1]. The limit applies from 1 April 2027 [1].")
        notes_only = "[1] Directions\n- The cap is 5 per cent of total deposits."
        whole = "[1] Directions\nThe cap is 5 per cent of total deposits. The limit applies from 1 April 2027."
        short = wiki_query.answer_query("u", "m", 8192, False, "q", [notes_only], [])
        full = wiki_query.answer_query("u", "m", 8192, False, "q", [notes_only], [], "", [whole])
        assert "2027" not in short and "2027" in full, (short, full)
    finally:
        wiki_query.requests.post = real_post2

    assert not wiki_update._ungrounded("The draft of August 6, 2026 capped the RCB's deposits at 25 per cent.",
                                       "2026-08-06 | RBI\nThe RCB deposits shall not exceed 25 per cent.")
    assert wiki_update._ungrounded("The draft of September 6, 2026 capped it at 25 per cent.",
                                   "2026-08-06 | RBI\nThe RCB deposits shall not exceed 25 per cent.")

    # "Most recent" questions: the newest reports of the kind asked about go first.
    bop = lambda i, d, m: {"id": i, "date": d, "title": f"Developments in India's Balance of Payments for the Month of {m}"}
    pool = [{"id": "x", "date": "2026-12-14", "title": "India-US trade pact"}, bop("a", "2026-09-10", "June"),
            bop("b", "2026-12-09", "September"), bop("c", "2026-12-12", "October")]
    qb = "Compare India's current account deficit in the two most recent balance of payments releases."
    assert [c["id"] for c in wiki_query.recent_first(pool, qb)][:3] == ["c", "b", "a"]
    assert wiki_query.recent_first(pool, "What is India's current account deficit in balance of payments?") is pool
    assert wiki_query.recent_first(pool[:2], qb) == pool[:2]     # one report of the kind: nothing to reorder

    # Near-identical titles of a chosen article are added (another month, another series), others are not.
    sgb = lambda i, d, series: {"id": i, "date": d, "title": f"Premature redemption under Sovereign Gold Bond (SGB) Scheme - Redemption Price for SGB {series}"}
    qs = "What redemption prices did the RBI set for premature redemption of SGB 2020-21 Series II and SGB 2019-20 Series I?"
    pool5 = [sgb("a", "2026-11-18", "2020-21 Series II"), sgb("b", "2026-11-23", "2021-22 Series I"),
             sgb("c", "2026-12-11", "2019-20 Series I"),
             {"id": "z", "date": "2026-12-15", "title": "Aditya Birla Capital share price"}]
    got5 = wiki_query.add_siblings([pool5[0]], pool5, qs, limit=5)
    assert [c["id"] for c in got5] == ["a", "c", "b"], [c["id"] for c in got5]       # newest sibling first, share price left out
    assert [c["id"] for c in wiki_query.add_siblings([pool5[0]], pool5, qs, limit=1)] == ["a"]       # no room
    assert [c["id"] for c in wiki_query.add_siblings([pool5[3]], pool5, qs, limit=5)] == ["z"]       # nothing resembles it
    # A title that differs by a word ("Repeal"), not by a number or date, is a different document.
    fin = {"id": "f", "date": "2026-12-10", "title": "Reserve Bank of India (Rural Co-operative Banks - Concentration Risk Management) Directions, 2026"}
    rep_ = {"id": "r", "date": "2026-12-10", "title": "Reserve Bank of India (Rural Co-operative Banks - Concentration Risk Management) Repeal Directions, 2026"}
    assert [c["id"] for c in wiki_query.add_siblings([fin], [fin, rep_], "How did the concentration risk directions for rural co-operative banks change?", limit=5)] == ["f"]

    # The section picker is told it is choosing sections, and the hint is a sentence, not a cut-off.
    seen2 = {}
    real_req = wiki_query._request_json
    wiki_query._request_json = lambda url, model, ctx, system, user, think, schema, n: seen2.update(user=user) or {"selected_ids": []}
    try:
        wiki_query.pick_articles("u", "m", 8192, False, "q", [{"id": "s1", "title": "T"}], 2, extra=wiki_query.SECTION_GUIDE)
    finally:
        wiki_query._request_json = real_req
    assert "sections of one document" in seen2["user"]
    hint = wiki_query.section_hint("Intro. The deposits kept with any single bank shall not exceed 5 per cent. More.", 7, 80)
    assert hint.endswith("The deposits kept with any single bank shall not exceed 5 per cent."), hint

    # --lean leaves out the small-model prompt lines; the rest of the prompt stays.
    class _S:
        def __init__(self): self.system = ""
    seen3 = _S()
    def grab(url, json=None, **k):
        seen3.system = json["messages"][0]["content"]; return _R("A [1].")
    real_post3 = wiki_query.requests.post
    try:
        wiki_query.requests.post = grab
        for lean in (False, True):
            wiki_query.LEAN = lean
            wiki_query.answer_query("u", "m", 8192, False, "q", ["[1] T\ntext"], [])
            has = "state the earlier value and the new value" in seen3.system
            assert has == (not lean), (lean, has)
            assert "proposed" in seen3.system and "Do not write a Sources list" in seen3.system   # the rest is kept
    finally:
        wiki_query.requests.post = real_post3
        wiki_query.LEAN = False

    # A right sentence with the wrong source number is re-cited, when one source holds all of it.
    mats = ["[1] Press release about the directions.",
            "[2] Directions: the cap is 5 per cent of total deposits.",
            "[3] Draft: the cap is 25 per cent of Tier-I capital."]
    assert wiki_query.scrub_citations("The final cap is 5 per cent [1].", mats) == "The final cap is 5 per cent [2]."
    assert wiki_query.scrub_citations("The final cap is 5 per cent [9][1].", mats) == "The final cap is 5 per cent [2]."
    # a list is checked item by item: no full stops needed, "Ltd." and "Rs." end nothing, one bad item goes alone
    fines = ["Acme Bank Ltd. was fined Rs. 10 lakh.", "Beta Finance Limited paid 2.05 lakh.", "Gamma Bank Ltd., Pune: 6.00 lakh."]
    listed = "Penalties:\n- Acme Bank Ltd. \u2014 10 lakh [1]\n- Beta Finance \u2014 {} lakh [2]\n- Gamma Bank Ltd. \u2014 6.00 lakh [3]"
    assert wiki_query.scrub_citations(listed.format("2.05"), fines) == listed.format("2.05")
    assert wiki_query.scrub_citations(listed.format("99"), fines) == "\n".join(
        x for x in listed.split("\n") if "Beta" not in x)
    # marks after the full stop belong to their own sentence, which is dropped or kept with them
    assert wiki_query.scrub_citations("Acme Bank was fined Rs. 10 lakh. [1] Zeta was fined 7 lakh. [2] Beta paid 2.05 lakh. [2]",
                                      fines) == "Acme Bank was fined Rs. 10 lakh. [1] Beta paid 2.05 lakh. [2]"
    # "FY" is a label: the year's digits decide
    assert wiki_update._keep_grounded("It filed FY 2025-26 accounts. It paid FY 2031-32 dues.", "accounts for 2025-26"
                                      ) == "It filed FY 2025-26 accounts."
    none = wiki_query.scrub_citations("The cap is 77 per cent [1].", mats)
    assert "77" not in none, none                                   # in no source: still dropped
    split = wiki_query.scrub_citations("It moved from 25 per cent to 5 per cent [1].", mats)
    assert split == "It moved from 25 per cent to 5 per cent [2][3].", split      # two sources hold it together
    part = wiki_query.scrub_citations("It moved from 25 per cent to 8 per cent [1].", mats)
    assert "25" not in part, part                                   # one figure is nowhere: still dropped

    # When two sources hold the figures, the one worded like the sentence is cited, not the first.
    two = ["[1] Note.",
           "[2] Draft: 25 per cent of Tier-I capital. Also 5 other items.",
           "[3] Final: deposits with a single bank shall not exceed 5 per cent of total deposits; Tier 1 capital 25."]
    got = wiki_query.scrub_citations("Deposits with a single bank shall not exceed 5 per cent of total deposits, not 25 of Tier-I [1].", two)
    assert got.endswith("Tier-I [3]."), got

    # Options are sent as one plain line each, without empty fields.
    line = wiki_query.option_lines([{"id": "a1", "date": "2026-12-10", "title": "Final | directions", "summary": "x" * 500,
                                     "linked": None}])
    assert line == "a1 | 2026-12-10 | Final / directions | " + "x" * 160, line
    assert wiki_query.option_lines([{"id": "t", "title": "Topic", "kind": "topic", "articles": 3}]) == "t | - | Topic | topic, 3 articles"

    # The sections of two long documents are chosen in one call, and each gets only its own picks.
    class _Db:
        def __init__(self, rows): self.rows = rows
        def execute(self, sql, args): return [r for r in self.rows if r["article_id"] == args[0]]
    class _Two:
        def __init__(self, rows): self.db = _Db(rows)
    with tempfile.TemporaryDirectory() as d:
        base2 = Path(d)
        body2 = "".join(f"Piece {i} " + "word " * 100 + "\n" for i in range(1, 9))
        for name in ("one.md", "two.md"):
            (base2 / name).write_text("---\ntitle: T\n---\n" + body2, encoding="utf-8")
        cuts = [body2.index(f"Piece {i} ") for i in range(1, 9)] + [len(body2)]
        rows2 = [{"id": f"{x}{i}", "article_id": x, "n": i, "title": f"H{i}", "start": cuts[i - 1], "end": cuts[i]}
                 for x in ("p", "q") for i in range(1, 9)]
        arts = [{"id": "p", "raw": "one.md", "title": "Draft", "date": "d1"}, {"id": "q", "raw": "two.md", "title": "Final", "date": "d2"}]
        calls, real_pa = [], wiki_query.pick_articles
        def fake_pa(url, model, ctx, think, q, options, limit, links=None, extra="", summary_chars=0):
            calls.append((len(options), limit, extra))
            return ["p6", "p7"]                                  # nothing from the second document
        wiki_query.pick_articles = fake_pa
        try:
            got = wiki_query.pick_sections_together(_Two(rows2), base2, arts, [6 * 510, 6 * 510], "u", "m", 8192, False, "q")
            assert len(calls) == 1 and got == {"p": ["p6", "p7"], "q": None}, (calls, got)
            assert 'A is "Draft"' in calls[0][2] and "from document B" in calls[0][2], calls[0][2]
            assert wiki_query.pick_sections_together(_Two(rows2), base2, arts[:1], [6 * 510], "u", "m", 8192, False, "q") == {}
        finally:
            wiki_query.pick_articles = real_pa

    # Notes for one long document: a bad reply or a failed call gives "" and the caller keeps the text.
    class _R:
        def __init__(self, content): self.content = content
        def raise_for_status(self): pass
        def json(self): return {"message": {"content": self.content}}
    real_post = wiki_query.requests.post
    try:
        seen = {}
        wiki_query.requests.post = lambda url, json=None, **k: seen.update(body=json) or _R("- Cap: 5 per cent of total deposits.")
        got = wiki_query.extract_notes("u", "m", 8192, False, "What is the cap?", "Directions", "2026-12-10", "long text")
        assert got == "- Cap: 5 per cent of total deposits.", got
        assert "What is the cap?" in seen["body"]["messages"][1]["content"] and seen["body"]["options"]["num_predict"] == 450
        wiki_query.requests.post = lambda url, json=None, **k: _R("no bullet list here")
        assert wiki_query.extract_notes("u", "m", 8192, False, "q", "t", "d", "x") == ""
        def boom(*a, **k): raise wiki_query.requests.ConnectionError("down")
        wiki_query.requests.post = boom
        assert wiki_query.extract_notes("u", "m", 8192, False, "q", "t", "d", "x") == ""
    finally:
        wiki_query.requests.post = real_post
    # Long articles: the opening stays word for word, later parts are condensed, nothing is dropped
    body = "\n\n".join(f"Paragraph {i}. " + "word " * 80 for i in range(60))      # about 25,000 characters
    head, parts = wiki_update.split_long(body, 4000, 3000)
    assert head + "".join(parts) == body and len(head) <= 4000 and all(len(p) <= 3000 for p in parts)
    short = "x" * 5
    same, cond = wiki_update.fit_article("u", "m", 8192, body[:900], 1000)
    assert (same, cond) == (body[:900], False)                                     # fits: untouched
    calls = []
    def fake(url, model, num_ctx, text, limit, think=False):
        calls.append((len(text), limit)); return "Cap 5 per cent. " + short
    out, cond = wiki_update.fit_article("u", "m", 8192, body, 10000, condense=fake)
    assert cond and out.startswith(body[:200]) and "[Later part 1 of" in out and len(calls) >= 3, (len(calls), out[:80])
    assert len(out) <= 12000 and "Cap 5 per cent." in out
    def boom(*a, **k): raise RuntimeError("down")
    out, cond = wiki_update.fit_article("u", "m", 8192, body, 10000, condense=boom)
    assert cond and "[Later part 1 of" in out                                      # a failed part is cut, the run goes on
    # Unclear evidence: similar stories become one plain question, never a list of headlines
    short = [{"id": "a1", "title": "BSE suspends SpiceJet stock trading", "summary": "Trading halted", "story_id": 1, "topic": "SpiceJet", "date": "2026-12-10"},
             {"id": "a2", "title": "SpiceJet appeals against BSE trading suspension", "summary": "", "story_id": 1},
             {"id": "a3", "title": "SpiceJet faces SEBI stock probe", "summary": "", "story_id": 2},
             {"id": "a4", "title": "Gold prices rise", "summary": "", "story_id": 3}]
    class _J:
        def __init__(s, body): s.body = body
        def raise_for_status(s): pass
        def json(s): return {"message": {"content": s.body}}
    real_post = wiki_query.replycache.post
    try:
        # the model says which stories are about the question's own subject; one per story, bad numbers ignored
        wiki_query.replycache.post = lambda *a, **k: _J('{"same_subject": [1, 2, 3, 9, "x"]}')
        sim = wiki_query.similar_stories("u", "m", 8192, "SpiceJet stock suspended", short)
        assert [c["id"] for c in sim] == ["a1", "a3"], sim
        wiki_query.replycache.post = lambda *a, **k: _J('{"same_subject": []}')
        assert wiki_query.similar_stories("u", "m", 8192, "What happened to Mars?", short) == []
        wiki_query.replycache.post = lambda *a, **k: _J("not json")
        assert wiki_query.similar_stories("u", "m", 8192, "What happened to Mars?", short) == []     # a failed call: ask for a detail
        assert wiki_query.similar_stories("u", "m", 8192, "x", []) == []
        # the coverage check can only stop an answer: a failed call counts as covered, no articles as not
        brief = wiki_query.brief(short[0], "Trading in the stock was halted by the exchange.")
        assert "BSE suspends SpiceJet" in brief and "halted" in brief
        wiki_query.replycache.post = lambda *a, **k: _J('{"covered": false, "reason": "different subject"}')
        assert wiki_query.covers("u", "m", 8192, "Why did Mars fall?", [brief]) is False
        wiki_query.replycache.post = lambda *a, **k: _J('{"covered": true}')
        assert wiki_query.covers("u", "m", 8192, "Why was SpiceJet suspended?", [brief]) is True
        wiki_query.replycache.post = lambda *a, **k: _J("not json")
        assert wiki_query.covers("u", "m", 8192, "q", [brief]) is True
        assert wiki_query.covers("u", "m", 8192, "q", []) is False
    finally:
        wiki_query.replycache.post = real_post
    sim = [short[0], short[2]]
    class _R2(_R):
        pass
    try:
        wiki_query.replycache.post = lambda *a, **k: _R('{"question": "Which one?", "choices": ["the trading halt", "the SEBI probe"]}')
        c = wiki_query.clarification("u", "m", 8192, "SpiceJet stock suspended", [{"name": "SpiceJet"}], sim)
        assert c == {"kind": "choice", "text": "Which one?",
                     "choices": [{"label": "the trading halt", "id": "a1"}, {"label": "the SEBI probe", "id": "a3"}]}, c
        assert "1. the trading halt" in wiki_query.clarification_text(c)
        c = wiki_query.clarification("u", "m", 8192, "SpiceJet stock suspended", [], sim[:1])
        assert c["kind"] == "confirm" and len(c["choices"]) == 1                 # the reply had two labels, one story: model reply unusable
        wiki_query.replycache.post = lambda *a, **k: _R("not json")
        c = wiki_query.clarification("u", "m", 8192, "SpiceJet stock suspended", [], sim)
        assert c["kind"] == "choice" and c["choices"][0]["label"] == "Trading halted"          # a failed call: the summary
        wiki_query.replycache.post = lambda *a, **k: _R('{"question": "SpiceJet stock suspended", "choices": ["x", "y"]}')
        assert wiki_query.clarification("u", "m", 8192, "SpiceJet stock suspended", [], sim)["text"] == "Which of these do you mean?"   # the question repeated
        wiki_query.replycache.post = lambda *a, **k: _R('{"question": "Which?", "choices": ["BSE suspends SpiceJet stock trading", "SpiceJet faces SEBI stock probe"]}')
        assert wiki_query.clarification("u", "m", 8192, "SpiceJet stock suspended", [], sim)["text"] == "Which of these do you mean?"   # headlines copied
        assert wiki_query.clarification("u", "m", 8192, "what happened?", [], [])["kind"] == "detail"
        assert wiki_query.clarification("u", "m", 8192, "Mars Inc?", [{"name": "Mars"}], []) is None
    finally:
        wiki_query.replycache.post = real_post
    # The rewrite adds search terms only: repeats, long or odd replies and non-lists are dropped
    ct = wiki_query.clean_terms
    q = "Why was SpiceJet stock suspended?"
    assert ct(["Halted", "trading halt", "stock", "suspended", "BSE!", "x " * 30, 7, "halted"], q) == ["halted", "trading halt", "bse"], ct(["Halted", "trading halt", "stock", "suspended", "BSE!"], q)
    assert ct("halted", q) == [] and ct(None, q) == [] and ct([f"word{i}" for i in range(20)], q, limit=3) == ["word0", "word1", "word2"]
    real_post = wiki_query.replycache.post
    class _R:
        def __init__(s, body): s.body = body
        def raise_for_status(s): pass
        def json(s): return {"message": {"content": s.body}}
    try:
        wiki_query.replycache.post = lambda *a, **k: _R('{"terms": ["halted", "bse", "stock"]}')
        assert wiki_query.rewrite_terms("u", "m", 8192, q) == ["halted", "bse"]
        wiki_query.replycache.post = lambda *a, **k: _R("not json")
        assert wiki_query.rewrite_terms("u", "m", 8192, q) == []                  # a bad reply leaves the search as it was
    finally:
        wiki_query.replycache.post = real_post

    # ---- the streamed answer is the same text as the one returned whole, however the pieces are cut ----
    mats = ["[1] RBI fines Paytm Payments Bank | 2026-12-07\nThe RBI fined Paytm Payments Bank Rs 5.39 crore on 11 December.",
            "[2] Zomato results | 2026-12-08\nZomato reported a profit of Rs 211 crore. See https://example.com/x for more."]
    replies = {
        "plain": "The RBI fined Paytm Payments Bank Rs 5.39 crore [1]. Zomato made Rs 211 crore [2].",
        "dropped": "The RBI fined Paytm Payments Bank Rs 5.39 crore [1]. It also fined Zomato Rs 99 crore [1]. Done [2].",
        "wrong source": "Zomato reported a profit of Rs 211 crore [1]. The RBI fined Paytm Payments Bank Rs 5.39 crore [2].",
        "lists": "The RBI acted.\n\n- It fined Paytm Payments Bank Rs 5.39 crore [1].\n- Zomato made Rs 211 crore [2].\n\nMore text.",
        "sources list": "The RBI fined Paytm Payments Bank Rs 5.39 crore [1].\n\nSources:\n[1] 2026-12-07 - RBI fines Paytm. More.",
        "link": "Zomato made Rs 211 crore [2], see https://example.com/x. And [link](https://evil.example/y) ends.",
        "nothing kept": "Nvidia made Rs 77 crore [1]. Apple made Rs 88 crore [2].",
        "no final stop": "The RBI fined Paytm Payments Bank Rs 5.39 crore [1]. Zomato made Rs 211 crore [2]",
    }
    real_stream = wiki_query.replycache.stream
    try:
        for name, text in replies.items():
            for size in (1, 3, 7, 50):
                wiki_query.replycache.stream = lambda url, body, timeout, text=text, size=size: (isinstance(body, dict) and isinstance(timeout, int)) and iter(
                    [text[i:i + size] for i in range(0, len(text), size)])
                got = "".join(wiki_query.answer_stream("u", "m", 8192, False, "q", mats, []))
                want = wiki_query.guardrails.strip_output(
                    wiki_query.scrub_citations(wiki_query._cut_source_list(text.strip()), mats))
                assert got == want, (name, size, got, want)
        wiki_query.replycache.stream = lambda url, body, timeout: iter(["  "])
        try:
            list(wiki_query.answer_stream("u", "m", 8192, False, "q", mats, []))
            raise AssertionError("an empty reply must raise")
        except ValueError:
            pass
        # a sentence is shown only once it is complete: nothing before its full stop arrives
        wiki_query.replycache.stream = lambda url, body, timeout: iter(["The RBI fined Paytm Payments Bank", " Rs 5.39 crore [1]", ". Zomato"])
        gen = wiki_query.answer_stream("u", "m", 8192, False, "q", mats, [])
        assert next(gen) == "The RBI fined Paytm Payments Bank Rs 5.39 crore [1]."   # the first, before the reply has ended
        assert list(gen) == [" Zomato"]
    finally:
        wiki_query.replycache.stream = real_stream
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
