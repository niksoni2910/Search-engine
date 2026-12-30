"""Offline test of the news index (newsindex.py) and the query tool
(wiki_query.py) with a fake model. No Ollama or internet needed."""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from wiki import newsindex  # noqa: E402
from wiki import query as wiki_query  # noqa: E402
from wiki import update as wiki_update  # noqa: E402
from wiki.entrystore import EntryStore  # noqa: E402
from crawler import config  # noqa: E402
from crawler.entities import EntityFinder  # noqa: E402
from crawler.runlock import AlreadyRunning, run_lock  # noqa: E402

FILLER = " More details followed in the report." * 20
OK = True


def check(name, got, want):
    global OK
    good = got == want
    OK &= good
    print(f"{'ok  ' if good else 'FAIL'} {name}: {got}" + ("" if good else f"  (expected {want})"))


def write(base: Path, rel: str, title: str, body: str, **meta) -> None:
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    front = yaml.safe_dump({"title": title, **meta}, allow_unicode=True).strip()
    p.write_text(f"---\n{front}\n---\n# {title}\n\n{body}\n", encoding="utf-8")


def entry(rel, title, topic, date="2026-12-07", summary="", **extra):
    e = {"topic": topic, "summary": summary or title, "npci_relevant": True, "why": "", "impact_type": "risk",
         "size": "medium", "horizon": "now", "business_lines": [], "is_law": False,
         "law_status": "not applicable", "is_scam": False, "date": date, "title": title,
         "source": "Example", "url": f"https://ex.com/{rel}", "raw": rel, "global": False,
         "entities": []}
    e.update(extra)
    return e


def main() -> int:
    cfg = config.load(ROOT)
    finder = EntityFinder(cfg)

    # ---- names ----
    found = [e.name for e in finder.find(
        "The Reserve Bank of India met State Bank of India. Bank of India also joined. The CRED app added UPI.")]
    check("names: aliases win over shorter names", found, ["RBI", "SBI", "Bank of India", "CRED", "UPI"])
    check("names: 'visa' without payments context", [e.name for e in finder.find("I need a visa to travel.")], [])
    check("names: model spelling resolved", (finder.resolve("PhonePe Pvt Ltd").name,
                                             finder.resolve("Reserve Bank of India").name), ("PhonePe", "RBI"))

    # ---- dates ----
    today = dt.date(2026, 12, 8)
    check("dates", [wiki_query.parse_dates(q, today) for q in
                    ("UPI today", "this week", "since 1 December", "in November", "it may happen")],
          [("2026-12-08", "2026-12-08"), ("2026-12-01", "2026-12-08"), ("2026-12-01", "2026-12-08"),
           ("2026-11-01", "2026-11-30"), None])

    today = dt.date(2026, 12, 24)
    check("date ranges and limits", [wiki_query.parse_dates("What happened " + q + "?", today) for q in
          ("between 5 and 8 December", "from 5 to 8 December", "from 1 December to 8 December",
           "between 28 November and 3 December", "before 5 December", "until 15 December", "before the IPO",
           "from UPI to cards")],
          [("2026-12-05", "2026-12-08"), ("2026-12-05", "2026-12-08"), ("2026-12-01", "2026-12-08"),
           ("2026-11-28", "2026-12-03"), ("0000-01-01", "2026-12-04"), ("0000-01-01", "2026-12-15"), None, None])
    check("date ranges filter when about the news", [wiki_query.publication_dates(q, today) for q in
          ("news between 5 and 8 December", "what happened between 28 November and 3 December",
           "what was reported before 5 December", "the deadline until 15 December")],
          [("2026-12-05", "2026-12-08"), ("2026-11-28", "2026-12-03"), ("0000-01-01", "2026-12-04"), None])
    today = dt.date(2026, 12, 8)

    check("dates that filter: only when about when the news came out", [wiki_query.publication_dates(q, today) for q in
          ("UPI news today", "what changed since 1 December", "Navi news in November", "November headlines on UPI",
           "trade deficit in October 2026", "price for the tranche due on 19 November",
           "what takes effect from 1 April 2027", "the figure first given in January")],
          [("2026-12-08", "2026-12-08"), ("2026-12-01", "2026-12-08"), ("2026-11-01", "2026-11-30"),
           ("2026-11-01", "2026-11-30"), None, None, None, None])

    # ---- model reply checks: bad extras are dropped, never fatal ----
    reply = {"topic": "x", "summary": "y", "npci_relevant": False, "why": "", "impact_type": "neutral-watch",
             "size": "low", "horizon": "now", "business_lines": [], "is_law": False,
             "law_status": "not applicable", "is_scam": False,
             "organisations": ["PhonePe", 5, ""], "relations": [{"subject": "RBI", "relation": "fined",
                                                                  "object": "Paytm"}, {"subject": "RBI"}, "junk"]}
    r = wiki_update.check(reply)
    check("reply extras cleaned", (r["organisations"], len(r["relations"])), (["PhonePe"], 1))
    check("reply: own wording mapped to a relation type", r["relations"][0],
          {"subject": "RBI", "relation": "penalised", "object": "Paytm", "detail": "fined"})

    # ---- keeping the graph tidy (crawler/graph.py) ----
    from crawler import graph
    check("relations: wordings -> types", [graph.normalise_relation(v) for v in (
        "will stop sending sms alerts for", "discontinues sms alerts for", "imposed penalty on",
        "was fined by", "developed by", "serves as book running lead manager for", "partnered with")],
        [("changed terms for", False), ("changed terms for", False), ("penalised", False),
         ("penalised", True), ("launched", True), ("supports", False), ("partnered with", False)])
    check("names: not names", [n for n in ("Rs 2,000", "fintech firms", "Aug 1, 2026", "6%", "AI agents",
                                           "no signs of system-level stress", "1LINK", "e-Kuber", "Bank of India",
                                           "Jehanabad toll plaza") if graph.name_problem(n)],
          ["Rs 2,000", "fintech firms", "Aug 1, 2026", "6%", "AI agents", "no signs of system-level stress"])
    check("names: variants share a key", len({graph.name_key(n) for n in (
        "KFin Technologies Limited", "KFin Technologies", "KFIN TECHNOLOGIES LTD.")}) == 1
        and graph.name_key("J. Swaminathan") == graph.name_key("RBI Deputy Governor Swaminathan J."), True)
    del reply["organisations"], reply["relations"]
    check("older reply without extras accepted", wiki_update.check(reply)["relations"], [])

    source = "The Reserve Bank of India fined Paytm Payments Bank Rs 2 crore for KYC lapses."
    grounded = wiki_update.ground_reply({
        "summary": "The Reserve Bank of India fined Paytm Payments Bank Rs 2 crore. It also froze Rs 9 crore.",
        "why": "NPCI must change UPI checks.",
        "organisations": ["Paytm Payments Bank", "NPCI"],
        "relations": [
            {"subject": "Reserve Bank of India", "relation": "penalised", "object": "Paytm Payments Bank",
             "detail": "Rs 2 crore for KYC lapses"},
            {"subject": "Reserve Bank of India", "relation": "penalised", "object": "NPCI", "detail": "Rs 9 crore"},
        ],
    }, source)
    check("summary drops a figure the article does not contain",
          "9" not in grounded["summary"] and "2" in grounded["summary"], True)
    check("why drops a name the article does not contain", grounded["why"], "")
    check("relation kept only when both names are in the article",
          [(r["object"], r.get("detail")) for r in grounded["relations"]],
          [("Paytm Payments Bank", "Rs 2 crore for KYC lapses")])
    check("links need a specific shared name, not just RBI or fraud",
          (wiki_update._shares_subject(
              {"title": "HDFC Bank stops SMS alerts", "summary": "HDFC Bank will stop SMS alerts for UPI."},
              {"title": "RBI finalises SMS alert rules", "summary": "HDFC Bank may stop SMS alerts."}),
           wiki_update._shares_subject(
              {"title": "Assam investment fraud", "summary": "ED traces money from Assam depositors."},
              {"title": "GoMillions fraud case", "summary": "ED attaches flats in Guwahati."})),
          (True, False))
    check("a cited figure must be in that source",
          wiki_query.scrub_citations(
              "RBI fined Paytm Payments Bank Rs 2 crore [1]. The fine was Rs 9 crore [1].",
              ["RBI fined Paytm Payments Bank Rs 2 crore for KYC lapses."]),
          "RBI fined Paytm Payments Bank Rs 2 crore [1].")

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        entries = {}
        arts = [
            ("raw/a/navi1.md", "Navi raises $100m in Series B led by Elevation, Prosus", "Navi Fintech Funding",
             "Navi, the fintech founded by Sachin Bansal, raised $100m from Elevation and Prosus."),
            ("raw/a/navi2.md", "Sachin Bansal's Navi lands $100M from Prosus ahead of IPO", "Navi Fintech Funding",
             "Navi raised money from Prosus."),
            ("raw/a/ipo1.md", "Integris Medtech IPO allotment status: check online on MUFG Intime",
             "Integris Medtech IPO", "Integris Medtech IPO allotment."),
            ("raw/a/ipo2.md", "Tmc Transformers IPO allotment status: check online on MUFG Intime",
             "TMC Transformers IPO", "TMC Transformers IPO allotment."),
            ("raw/a/fine.md", "RBI fines Paytm Payments Bank for KYC lapses", "Paytm Payments Bank penalty",
             "The Reserve Bank of India fined Paytm Payments Bank for KYC lapses in UPI onboarding."),
        ]
        for rel, title, topic, text in arts:
            write(base, rel, title, text + FILLER)
            extra = {}
            if rel.endswith("fine.md"):
                extra = {"is_law": True, "organisations": ["Reserve Bank of India", "Paytm Payments Bank"],
                         "relations": [{"subject": "Reserve Bank of India", "relation": "fined",
                                        "object": "Paytm Payments Bank"}]}
            entries[rel] = entry(rel, title, topic, summary=text, **extra)

        idx = newsindex.NewsIndex(base / "news_index.db", finder)
        check("index: first build", idx.update(base, entries), {"added": 5, "removed": 0, "total": 5, "unreadable": 0})
        check("index: nothing new -> nothing redone", idx.update(base, entries),
              {"added": 0, "removed": 0, "total": 5, "unreadable": 0})
        story = lambda rel: idx.article(newsindex.article_node_id(rel))["story_id"]
        check("stories: follow-ups grouped", story("raw/a/navi1.md") == story("raw/a/navi2.md"), True)
        check("stories: look-alike headlines kept apart", story("raw/a/ipo1.md") == story("raw/a/ipo2.md"), False)
        # An article that continues two stories joins them: they were one story in pieces.
        b2 = base / "bridge"
        bridge = {}
        for rel, day, title in [("raw/s/s1.md", "2026-12-10", "BSE suspends SpiceJet shares"),
                                ("raw/s/s2.md", "2026-12-10", "Airline seeks government loan for revival"),
                                ("raw/s/s3.md", "2026-12-11", "SpiceJet seeks government loan after BSE suspension")]:
            write(b2, rel, title, title + FILLER)
            bridge[rel] = entry(rel, title, "SpiceJet", date=day, summary=title)
        bidx = newsindex.NewsIndex(b2 / "news_index.db", finder)
        bidx.update(b2, bridge)
        check("stories: an article continuing two stories joins them",
              len({bidx.article(newsindex.article_node_id(r))["story_id"] for r in bridge}), 1)
        bidx.close()
        facts = idx.relations_about([e["id"] for e in idx.entities_in("What did RBI do to Paytm Payments Bank?")])
        check("graph: relation stored with canonical names",
              [(f["subject"], f["relation"], f["object"]) for f in facts], [("RBI", "penalised", "Paytm Payments Bank")])
        check("search: date filter", idx.search("Navi Prosus", dates=("2027-01-01", "2027-12-31")), [])
        check("search: finds both Navi articles",
              sorted(a["raw"] for a in idx.search("Navi Prosus funding")[:2]), ["raw/a/navi1.md", "raw/a/navi2.md"])

        entries["raw/a/navi2.md"]["summary"] = "Changed summary."
        del entries["raw/a/ipo2.md"]
        check("stems: suspended / suspends / suspension, stock / stocks",
              (newsindex._stems("SpiceJet stock suspended") == newsindex._stems("SpiceJet stocks suspends"),
               newsindex.stem("suspension")), (True, "suspen"))
        check("index: changed and removed articles", idx.update(base, entries),
              {"added": 1, "removed": 1, "total": 4, "unreadable": 0})

        # Graph upkeep: passive wording turned round, non-names dropped,
        # spelling variants and acronyms become one node.
        for rel, title, orgs, rels in [
            ("raw/a/g1.md", "GVMC partners KFin Technologies for UPI tax payments",
             ["Greater Visakhapatnam Municipal Corporation", "GVMC", "KFin Technologies Limited"],
             [{"subject": "GVMC", "relation": "partnered with", "object": "KFin Technologies Limited",
               "detail": "UPI property-tax payments"},
              {"subject": "GVMC", "relation": "changed terms for", "object": "Rs 2,000"}]),
            ("raw/a/g2.md", "GVMC widens UPI collections with KFin",
             ["GVMC", "KFin Technologies"],
             [{"subject": "KFin Technologies", "relation": "partner with", "object": "GVMC"},
              {"subject": "Paytm Payments Bank", "relation": "was fined by", "object": "Reserve Bank of India"}]),
        ]:
            write(base, rel, title, title + FILLER)
            entries[rel] = entry(rel, title, "GVMC UPI payments", summary=title, organisations=orgs, relations=rels)
        idx.update(base, entries)
        gvmc = idx.entities_in("What is GVMC doing with KFin Technologies?")
        check("graph: acronym and full name are one node",
              sorted(e["name"] for e in gvmc), ["Greater Visakhapatnam Municipal Corporation", "KFin Technologies"])
        g = idx.entity_graph()
        check("graph: same link from two articles counted together, wording kept as detail",
              [(r["source"], r["relation"], r["target"], r["articles"], r["details"]) for r in g["relations"]
               if "KFin" in r["source"] + r["target"]],
              [("Greater Visakhapatnam Municipal Corporation", "partnered with", "KFin Technologies", 2,
                ["UPI property-tax payments", "partner with"])])
        check("graph: passive turned round, amounts dropped",
              [(r["source"], r["relation"], r["target"], r["articles"]) for r in g["relations"]
               if r["relation"] in ("penalised", "changed terms for")],
              [("RBI", "penalised", "Paytm Payments Bank", 2)])
        check("graph: no non-names stored",
              idx.db.execute("SELECT COUNT(*) FROM entities WHERE name LIKE 'Rs %'").fetchone()[0], 0)
        for rel in ("raw/a/g1.md", "raw/a/g2.md"):
            del entries[rel]
        idx.update(base, entries)

        # ---- links between articles ----
        scam = lambda v: [{"type": "upi_id", "value": v, "category": "scam_reported"}]
        for rel, date, title, topic, text, meta, extra in [
            ("raw/b/l1.md", "2026-11-20", "RBI issues draft rules on SMS alerts for small payments", "SMS alert rules",
             "RBI circular RBI/2026-27/88 proposes that HDFC Bank and other banks may drop SMS alerts.", {},
             {"is_law": True, "law_status": "proposed"}),
            ("raw/b/l2.md", "2026-12-01", "RBI finalises SMS alert rules for small payments", "SMS alert rules",
             "Under RBI/2026-27/88, HDFC Bank and other banks may stop SMS alerts below Rs 500.", {},
             {"is_law": True, "law_status": "in force"}),
            ("raw/b/l3.md", "2026-12-06", "HDFC Bank stops SMS alerts for small UPI payments", "Bank SMS alerts",
             "HDFC Bank will stop SMS alerts for UPI payments below Rs 500.", {}, {}),
            ("raw/b/l0.md", "2026-12-10", "Later story on SMS alert rules", "SMS alert rules",
             "HDFC Bank again.", {}, {}),
            ("raw/b/s1.md", "2026-12-02", "Pune man loses Rs 2 lakh in UPI scam", "UPI fraud",
             "Fraudsters used fraud.pay@ybl.", {"contacts": scam("fraud.pay@ybl")}, {"is_scam": True}),
            ("raw/b/s2.md", "2026-12-04", "Thane woman cheated via fake KYC call", "UPI fraud cases",
             "The money went to FRAUD.PAY@ybl.", {"contacts": scam("FRAUD.PAY@ybl")}, {"is_scam": True}),
        ]:
            write(base, rel, title, text + FILLER, **meta)
            entries[rel] = entry(rel, title, topic, date=date, summary=text, **extra)
        idx.update(base, entries)
        aid = newsindex.article_node_id
        got = sorted((x["article_id"] == aid("raw/b/l2.md") and "l2" or x["article_id"] == aid("raw/b/s2.md") and "s2",
                      x["type"], x["why"]) for x in idx.links_of([aid("raw/b/l1.md"), aid("raw/b/s1.md")]))
        check("links by rule: same circular, rule moved on, same scam identifier", got,
              [("l2", "rule moved on", "proposed -> in force"), ("l2", "same circular", "RBI/2026-27/88"),
               ("s2", "same scam identifier", "fraud.pay@ybl")])
        cand_raw = lambda rel: [c["raw"] for c in idx.link_candidates(aid(rel))]
        check("link candidates: earlier only, by topic and shared names",
              ("raw/b/l1.md" in cand_raw("raw/b/l2.md"), "raw/b/l0.md" in cand_raw("raw/b/l2.md"),
               "raw/b/l2.md" in cand_raw("raw/b/l3.md")), (True, False, True))

        def fake_links(url, model, num_ctx, system, user, think=False):
            n = next((i for i in range(1, 9) if f"[{i}] 2026-12-01 | RBI finalises" in user), None)
            return {"links": [{"n": n, "type": "reaction to", "why": "HDFC acts on the final rules"},
                              {"n": 99, "type": "reaction to", "why": "no such article"}] if n else []}

        wiki_update.ask_links = fake_links
        store = EntryStore(base / "test_entries.db")
        for e in entries.values():
            e["links_checked"] = True
        entries["raw/b/l3.md"].pop("links_checked")
        with contextlib.redirect_stdout(io.StringIO()):
            stats = wiki_update.link_articles(idx, entries, store, "http://x", "m", {"num_ctx": 8192})
        check("model links: judged once, unknown numbers dropped",
              (stats, entries["raw/b/l3.md"]["links"]),
              ({"checked": 1, "links": 1, "calls": 1, "days": {"2026-12-01", "2026-12-06"}},
               [{"raw": "raw/b/l2.md", "type": "reaction to", "why": "HDFC acts on the final rules"}]))
        idx.update(base, entries)       # links live on in a rebuilt index
        check("model links: kept in the index and the tree",
              ([x["type"] for x in idx.links_of([aid("raw/b/l3.md")]) if x["article_id"] == aid("raw/b/l3.md")],
               any(l["type"] == "reaction to" for d in idx.build_tree()["root"]["children"]
                   for t in d["children"] for st in t["children"] for a in st["children"]
                   if a["id"] == aid("raw/b/l3.md") for l in a["links"])),
              (["reaction to"], True))
        check("links page", "**reaction to**" in wiki_update.links_page(idx), True)

        # ---- the tree as year / month / day files ----
        tdir = base / "tree"
        files = wiki_update.pageindex_files(idx)
        for rel, data in files.items():
            (tdir / rel).parent.mkdir(parents=True, exist_ok=True)
            (tdir / rel).write_text(json.dumps(data), encoding="utf-8")
        tdir = tdir / "pageindex"
        check("tree files: year, month and day like raw/",
              all(f"pageindex/{x}" in files for x in ("index.json", "2026/index.json", "2026/11/index.json",
                                                      "2026/12/index.json", "2026/12/06.json", "2026/11/20.json")),
              True)
        check("tree files: only the touched day (and its month, year, root) rebuilt",
              sorted(wiki_update.pageindex_files(idx, {"2026-12-06"})),
              ["pageindex/2026/12/06.json", "pageindex/2026/12/index.json", "pageindex/2026/index.json",
               "pageindex/index.json"])
        outline = json.loads((tdir / "2026/12/index.json").read_text(encoding="utf-8"))["node"]
        sms = next(t for d in outline["children"] if d["title"] == "Policy & Regulation"
                   for t in d["children"] if t["title"] == "SMS alert rules")
        check("month outline: a topic lists its days", (sms["days"], sms["files"]),
              (["2026-12-01", "2026-12-10"], ["2026/12/01.json", "2026/12/10.json"]))
        opened = []
        base_load = wiki_query.make_loader(tdir, None)

        def spy(node):
            opened.append(node.get("file") or ",".join(node.get("files") or []))
            return base_load(node)

        top = json.loads((tdir / "index.json").read_text(encoding="utf-8"))["node"]
        leaf = {"kind": "article", "id": "a1", "date": "2026-12-01"}
        month = {"kind": "month", "id": "m", "children": [
            {"kind": "domain", "id": f"d{i}", "children": [leaf] if i == 0 else []} for i in range(4)]}
        asked = []
        got = wiki_query.navigate_tree(month, "x", lambda q, p, kids, n: asked.append(n) or ["d0"], max_calls=1)
        check("calls used up: a chosen branch is still opened", ([a["id"] for a in got], len(asked)), (["a1"], 1))
        wide = {"kind": "month", "id": "m", "children": [
            {"kind": "domain", "id": f"d{d}", "children": [
                {"kind": "topic", "id": f"t{d}-{i}", "title": "Silver prices" if (d, i) == (1, 3) else f"Subject {d} {i}", "domain": f"d{d}",
                 "children": [dict(leaf, id=f"a{d}-{i}")]} for i in range(wiki_query.MAX_SUBJECTS)]} for d in (0, 1)]}
        shown = []
        got = wiki_query.navigate_tree(wide, "silver", lambda q, p, kids, n: shown.append(kids) or ["t1-3"])
        check("a month is chosen by subject, across all areas",
              ({k["kind"] for k in shown[0]}, len(shown[0]), shown[0][0]["id"], [a["id"] for a in got]),
              ({"topic"}, 2 * wiki_query.MAX_SUBJECTS, "t1-3", ["a1-3"]))
        both = wiki_query._subjects([
            {"children": [{"title": "T", "domain": "A", "days": ["2026-12-01"], "files": ["a.json"]}]},
            {"children": [{"title": "T", "domain": "B", "days": ["2026-12-02"], "files": ["b.json"]}]}])
        check("one subject in two areas is offered once", (len(both), both[0]["domains"], both[0]["files"]),
              (1, ["A", "B"], ["a.json", "b.json"]))
        got = wiki_query.navigate_tree(top, "SMS alerts", lambda q, p, kids, n: [k["id"] for k in kids[:n]],
                                       max_articles=1, load=spy)
        check("no dates: newest month first, older months left closed",
              (got[0]["date"][:7], "2026/11/index.json" in opened), ("2026-12", False))
        got = wiki_query.navigate_tree(top, "SMS alerts", lambda q, p, kids, n: [k["id"] for k in kids[:n]],
                                       max_articles=40, max_calls=40, load=spy)
        check("no dates: older months opened only when more is needed",
              ("2026/11/index.json" in opened, got[0]["date"] >= got[-1]["date"]), (True, True))
        one_day = wiki_query.make_loader(tdir, ("2026-12-01", "2026-12-01"))(sms)
        check("loading a topic opens only the days asked about",
              [a["raw"] for st in one_day for a in st["children"]], ["raw/b/l2.md"])
        check("model links: saved row by row", store.all()["raw/b/l3.md"]["links"][0]["type"], "reaction to")

        # ---- topics: the right ones offered, duplicates merged ----
        counts = __import__("collections").Counter(e["topic"] for e in entries.values())
        offered = wiki_update.relevant_topics(idx, finder, counts, [], "HDFC Bank changes SMS alert rules",
                                              "HDFC Bank said ...", limit=5)
        check("topics offered by shared names and words (not just the newest)",
              "SMS alert rules" in offered and "Bank SMS alerts" in offered, True)

        def fake_merges(url, model, num_ctx, system, user, think=False):
            merges = []
            if 'Topic "UPI fraud cases"' in user and 'candidate "UPI fraud"' in user:
                merges.append({"topic": "UPI fraud cases", "into": "UPI fraud", "same_subject": "UPI fraud"})
            merges.append({"topic": "Bank SMS alerts", "into": "Not a candidate", "same_subject": "SMS alerts"})
            return {"merges": merges}

        wiki_update.ask_merges = fake_merges
        wiki_update.confirm_merge = lambda *a, **k: True
        before = {rel: dict(e) for rel, e in entries.items()}
        with contextlib.redirect_stdout(io.StringIO()):
            ms = wiki_update.merge_topics(idx, entries, store, "http://x", "m", {"num_ctx": 8192})
        check("topic merge: only real candidates, smaller into bigger",
              (ms["merged"], entries["raw/b/s2.md"]["topic"], store.resolve_topic("UPI fraud cases")),
              (1, "UPI fraud", "UPI fraud"))
        with contextlib.redirect_stdout(io.StringIO()):
            again = wiki_update.merge_topics(idx, entries, store, "http://x", "m", {"num_ctx": 8192})
        check("topic merge: each topic checked once", again["checked"], 0)
        check("topic merge: the model's later use of the old name lands on the merged topic",
              wiki_update.make_entry("raw/x.md", {"title": "x"}, {**{k: "" for k in wiki_update.SCHEMA["properties"]},
                                     "topic": "upi fraud cases"}, set(counts), store.resolve_topic)["topic"],
              "UPI fraud")
        entries.update(before)
        store.close()
        cands, _, _ = wiki_query.gather(idx, None, "HDFC Bank SMS alerts", None, None, use_tree=False, enough=1)
        check("query: names first; keyword search also runs when fewer than two titles match the question",
              (any("keyword search" in r for c in cands.values() for r in c["reasons"]),
               any(r.startswith("names:") for c in cands.values() for r in c["reasons"])), (True, True))
        cands, _, _ = wiki_query.gather(idx, None, "small payments alerts", None, None, use_tree=False, enough=8)
        check("query: keyword search only as a fallback",
              all(r == "keyword search (fallback)" for c in cands.values() for r in c["reasons"]) and bool(cands), True)
        for rel in [r for r in entries if r.startswith("raw/b/")]:
            del entries[rel]
        idx.update(base, entries)
        idx.close()

        # Tree for the query tool, as wiki_update writes it.
        wiki = base / "wiki"
        wiki.mkdir()
        idx = newsindex.NewsIndex(base / "news_index.db", finder)
        for rel, data in wiki_update.pageindex_files(idx).items():
            (wiki / rel).parent.mkdir(parents=True, exist_ok=True)
            (wiki / rel).write_text(json.dumps(data), encoding="utf-8")
        idx.close()

        # ---- the full question flow with a fake model ----
        calls = []

        class Resp:
            def __init__(self, text):
                self.text = text

            def raise_for_status(self):
                pass

            def json(self):
                return {"message": {"content": self.text}}

        def fake_post(url, timeout, json):
            user = json["messages"][1]["content"]
            if "covered" in str(json.get("format")):      # the model's coverage check: yes, the articles cover it
                return Resp('{"covered": true, "reason": "same story"}')
            if json.get("format"):
                calls.append("choose")
                if len(calls) == 1:
                    return Resp("not json")              # a bad reply is retried
                ids = [line.split(" | ", 1)[0] for line in user.split("Use only these ids:\n", 1)[1].splitlines()]
                return Resp(__import__("json").dumps({"selected_ids": ["made-up", *ids[:2]]}))
            calls.append("answer")
            fake_post.prompt = user
            fake_post.system = json["messages"][0]["content"]
            return Resp("RBI fined Paytm Payments Bank [1].")

        wiki_query.requests.post = fake_post
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = wiki_query.main(["--profile", "rtx_5080", "--no-cache", "--output-dir", tmp, "--max-articles", "2",
                                  "Why did RBI fine Paytm Payments Bank?"])
        text = out.getvalue()
        check("query: answered", rc, 0)
        check("query: month file of the tree opened and walked", "PageIndex tree" in text, True)
        check("query: at most 8 model calls (+1 retry)", len(calls) <= 9 and calls[-1] == "answer", True)
        check("query: right article first, cited as [1]",
              "[1] 2026-12-07 - RBI fines Paytm Payments Bank" in text, True)
        check("query: answer prompt asks for every source, every change, plain text",
              all(s in fake_post.system for s in ("Read every source", "each distinct change", "No headings, no bold", "Keep the strength of the source's own wording", "Open with one sentence")), True)
        check("query: list lines survive the citation check; unsupported line dropped",
              wiki_query.scrub_citations("Both raised funds [1].\n- A raised Rs 5 crore [1].\n- B raised Rs 7 crore [1].\n- B raised Rs 9 crore [1].",
                                         ["A raised Rs 5 crore. B raised Rs 9 crore."]),
              "Both raised funds [1].\n- A raised Rs 5 crore [1].\n- B raised Rs 9 crore [1].")
        flat = ("PART D: LIFECYCLE AND THIRD-PARTY ECOSYSTEM 67. AI should be managed. Guidance VI \u2013 Third-Party AI and "
                "Dependencies 110. AI adoption involves many providers. A. Assessment and Use of Third-Party AI 112. Entities may use "
                "external models. B. Contractual Arrangements and Accountability 115. Entities should agree contracts.")
        hint = wiki_query.section_hint(flat, 0, len(flat))
        check("query: section label shows the headings inside an unstructured piece",
              all(h in hint for h in ("Third-Party AI and Dependencies", "Assessment and Use of Third-Party AI",
                                      "Contractual Arrangements and Accountability", "LIFECYCLE AND THIRD-PARTY ECOSYSTEM")), True)
        other = ("CHAPTER 3: FEES AND CHARGES 12. Banks shall publish fees. Schedule II \u2013 Reporting Formats 14. Returns are due "
                 "monthly. C. Penalties for Delay 21. A fine applies. Annex 2: Forms to File 9. Rs 5 - large deals were seen.")
        check("query: headings of a different document style are found too",
              all(h in wiki_query.section_hint(other, 0, len(other)) for h in ("CHAPTER 3: FEES AND CHARGES", "Schedule II \u2013 Reporting Formats",
                                                                             "C. Penalties for Delay", "Annex 2: Forms to File")), True)
        check("query: no headings -> the opening words", wiki_query.section_hint("plain text here", 0, 15), "begins: plain text here")
        # 'must' is kept only when a cited text says must or shall; otherwise it was 'should'.
        check("query: must written where the source says should",
              wiki_query.scrub_citations("Entities must understand the data flow [1]. Banks Must report [2].",
                                         ["Entities should understand the data flow.", "Banks must report."]),
              "Entities should understand the data flow [1]. Banks Must report [2].")

        # A long document: its opening pieces are always read, the model picks only among the rest.
        class _Rows:
            def __init__(self, rows):
                self.rows = rows

            def execute(self, sql, params=()):
                return self.rows

        class _Idx:
            def __init__(self, rows):
                self.db = _Rows(rows)

            def best_sections(self, aid, question, names, n):
                return []
        doc = Path(tmp) / "long.md"
        pieces = [f"Piece {i} " + "word " * 55 for i in range(1, 9)]
        doc.write_text("---\ntitle: Long guidance\n---\n" + "\n\n".join(pieces), encoding="utf-8")
        _meta, long_body = newsindex.read_article(doc)
        starts = [long_body.index(f"Piece {i} ") for i in range(1, 9)] + [len(long_body)]
        rows = [{"id": f"s{i}", "n": i, "title": "Long guidance", "start": starts[i - 1], "end": starts[i]}
                for i in range(1, 9)]
        offered = {}
        real_pick = wiki_query.pick_articles
        wiki_query.pick_articles = lambda url, model, ctx, think, q, options, limit, links=None, extra="", summary_chars=0: (
            offered.update(ids=[o["id"] for o in options], limit=limit) or ["s7", "s5"])
        try:
            wiki_query.MODEL_PICKS_SECTIONS = True       # the default: the model chooses the sections
            text = wiki_query.read_evidence(_Idx(rows), doc.parent, {"id": "a", "raw": doc.name}, "q", [],
                                            budget=6 * 290, url="u", model="m", num_ctx=1000)
            asked_model = bool(offered)
            offered_by_default = dict(offered)
            offered.clear()
            wiki_query.MODEL_PICKS_SECTIONS = False      # switched off: no model call to choose sections
            wiki_query.read_evidence(_Idx(rows), doc.parent, {"id": "a", "raw": doc.name}, "q", [],
                                     budget=6 * 290, url="u", model="m", num_ctx=1000)
            check("query: the model chooses sections unless that is switched off", (asked_model, offered), (True, {}))
            offered.update(offered_by_default)
        finally:
            wiki_query.pick_articles = real_pick
            wiki_query.MODEL_PICKS_SECTIONS = True
        got = [int(x) for x in re.findall(r"Piece (\d) ", text)]
        check("query: opening pieces always read, the rest chosen, in document order",
              (got, offered["ids"], offered["limit"]), ([1, 2, 5, 7], [f"s{i}" for i in range(3, 9)], 4))
        check("query: graph fact given to the model",
              "- RBI penalised Paytm Payments Bank (fined) [1]" in fake_post.prompt,
              True)
        with contextlib.redirect_stdout(io.StringIO()):
            rc = wiki_query.main(["--profile", "rtx_5080", "--no-cache", "--output-dir", tmp, "Navi news in March 2001"])
        check("query: nothing in that period or before it", rc, 1)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = wiki_query.main(["--profile", "rtx_5080", "--no-cache", "--output-dir", tmp, "--from", "2026-12-09", "--to", "2026-12-09",
                                  "Why did RBI fine Paytm Payments Bank?"])
        text = out.getvalue()
        check("query: nothing on the date asked -> most recent earlier articles, and the answer says so",
              (rc, "looking at earlier articles" in text, "RBI fines Paytm Payments Bank" in text,
               "Nothing about this was found for 2026-12-09" in fake_post.prompt), (0, True, True, True))

        # ---- the old JSON records move into wiki_entries.db once ----
        old = base / ".wiki_entries.json"
        old.write_text(json.dumps({"raw/a/x.md": {"topic": "t"}}), encoding="utf-8")
        st = EntryStore(base / "moved.db")
        check("records moved from .wiki_entries.json",
              (st.import_json(old), st.all(), old.exists(), (base / ".wiki_entries.json.imported").exists()),
              (1, {"raw/a/x.md": {"topic": "t"}}, False, True))
        st.close()

        # ---- one wiki update at a time ----
        with run_lock(base / ".wiki_update.lock"):
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    second = wiki_update.main(["--output-dir", tmp])
            except AlreadyRunning:
                second = "raised"
        check("wiki update refused while another runs", second, 3)

    # ---- a long article is divided and titled by the model ----
    body = " ".join(f"Sentence number {i} about one matter." for i in range(400))      # about 15,000 characters
    seen = []
    def fake(texts):
        seen.extend(texts)
        return [{"start": 1, "title": "Opening"}, {"start": 9, "title": "The new limit"}, {"start": 999, "title": "x"}]
    secs = newsindex.article_content_sections(body, "raw/x.md", splitter=fake)
    check("model sections: its titles, in order", list(dict.fromkeys(s["title"].split(" (part")[0] for s in secs)),
          ["Opening", "The new limit"])
    check("model sections: cover the whole text without gaps",
          (secs[0]["start"], secs[-1]["end"], all(a["end"] == b["start"] for a, b in zip(secs, secs[1:]))),
          (0, len(body), True))
    check("model sections: no section is longer than the limit", max(s["end"] - s["start"] for s in secs) <= 2400, True)
    check("model sections: passages reach the model whole", " ".join(seen) == body, True)
    check("a failed model call cuts by size", all(s["title"].startswith("Article body") for s in
          newsindex.article_content_sections(body, "raw/y.md", splitter=lambda t: None)), True)
    asked = []
    newsindex.article_content_sections("short text", "raw/z.md", splitter=lambda t: asked.append(1))
    check("a short article is not sent to the model", asked, [])
    named = {f"n{i}": {"id": f"n{i}", "date": "2026-12-20", "score": 2.0, "reasons": ["names: X"]}
             for i in range(wiki_query.MAX_SHORTLIST + 2)}
    walked = {f"t{i}": {"id": f"t{i}", "date": "2026-12-01", "score": 1.0, "reasons": ["PageIndex tree"]}
              for i in range(wiki_query.TREE_PLACES + 2)}
    ids = [c["id"] for c in wiki_query.shortlist({**named, **walked})]
    check("shortlist: name matches cannot push out all the tree walk found",
          (len(ids), sum(i.startswith("t") for i in ids), ids[0][0]),
          (wiki_query.MAX_SHORTLIST, wiki_query.TREE_PLACES, "n"))
    check("shortlist: without tree finds the order is by score",
          [c["id"][0] for c in wiki_query.shortlist(named, 3)], ["n", "n", "n"])
    print("ALL TESTS PASSED" if OK else "SOME TESTS FAILED")
    return 0 if OK else 1


if __name__ == "__main__":
    sys.exit(main())
