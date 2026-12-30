"""Offline checks for the wiki eval scores. No Ollama."""
from __future__ import annotations

import contextlib
import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

import eval_wiki  # noqa: E402
from crawler import config as config_mod  # noqa: E402
from crawler.relevance import Relevance  # noqa: E402


def main() -> None:
    assert eval_wiki.f_beta(1.0, 1.0, 0.5) == 1.0
    assert eval_wiki.f_beta(1.0, 0.0, 0.5) == 0.0
    assert eval_wiki.f_beta(None, 0.5, 0.5) is None
    # 8/9 recall rounded the way the merge report stores it.
    assert eval_wiki.f_beta(1.0, 0.889, 0.5) == 0.976
    assert eval_wiki.f_beta(1.0, 0.333, 0.5) == 0.714

    flags = eval_wiki.score_flags([
        {"raw": "a", "npci_relevant": True, "is_scam": True, "is_law": False,
         "impact_type": "risk", "size": "high", "horizon": "now", "law_status": "not applicable"},
        {"raw": "b", "npci_relevant": True, "is_scam": False, "is_law": True,
         "impact_type": "risk", "size": "low", "horizon": "now", "law_status": "in force"},
        {"raw": "c", "npci_relevant": False, "is_scam": False, "is_law": False,
         "impact_type": "opportunity", "size": "low", "horizon": "months", "law_status": "not applicable"},
        {"raw": "d", "npci_relevant": False, "is_scam": True, "is_law": False,
         "impact_type": "neutral-watch", "size": "low", "horizon": "now", "law_status": "in force"},
    ], {
        "a": {"npci_relevant": True, "is_scam": True, "is_law": False,
              "impact_type": "risk", "size": "high", "horizon": "now", "law_status": "in force"},
        "b": {"npci_relevant": False, "is_scam": False, "is_law": True,
              "impact_type": "neutral-watch", "size": "low", "horizon": "now", "law_status": "proposed"},
        "c": {"npci_relevant": False, "is_scam": True, "is_law": False,
              "impact_type": "opportunity", "size": "low", "horizon": "months", "law_status": "not applicable"},
        "d": {"npci_relevant": False, "is_scam": False, "is_law": False,
              "impact_type": "neutral-watch", "size": "medium", "horizon": "long term", "law_status": "passed"},
    })
    npci = flags["npci_relevant"]
    assert npci["accuracy"] == 0.75 and npci["precision"] == 1.0 and npci["recall"] == 0.5
    assert npci["support"] == 2 and "a" not in npci["wrong"] and "b" in npci["wrong"]
    scam = flags["is_scam"]
    assert scam["precision"] == 0.5 and scam["recall"] == 0.5 and scam["f1"] == 0.5
    # d is not a law, so a wrong law_status there must not move this score.
    law = flags["law_status"]
    assert law["n"] == 1 and law["accuracy"] == 0.0 and law["wrong"] == ["b"]
    assert flags["impact_type"]["confusion"]["risk"]["neutral-watch"] == 1
    assert flags["size"]["n"] == 4

    labels = eval_wiki.score_optional_labels([
        {"raw": "a", "business_lines": ["UPI", "RuPay"],
         "organisations": ["NPCI", "HDFC Bank Ltd"],
         "relations": [{"subject": "RBI", "relation": "penalised", "object": "HDFC Bank"}],
         "summary_facts": ["UPI limits", "FASTag fee"]},
    ], {"a": {"business_lines": ["upi", "IMPS"], "organisations": ["NPCI"],
              "relations": [{"subject": "RBI", "relation": "penalised", "object": "HDFC Bank"}],
              "summary": "NPCI cut UPI limits for banks."}})
    assert labels["business_lines"]["precision"] == 0.5
    assert labels["business_lines"]["recall"] == 0.5
    assert labels["organisations"]["recall"] == 0.5
    assert labels["relations"]["precision"] == 1.0 and labels["relations"]["recall"] == 1.0
    assert labels["summary_facts"]["recall"] == 0.5

    done = [
        {"raw": "a1", "group": "S1"}, {"raw": "a2", "group": "S1"}, {"raw": "a3", "group": "S1"},
        {"raw": "b1", "group": "S2"}, {"raw": "b2", "group": "S2"},
    ]
    topics = {"a1": "SpiceJet", "a2": "SpiceJet", "a3": "SpiceJet",
              "b1": "SpiceJet Share Suspension", "b2": "Dalal Street"}
    before = eval_wiki.topic_pair_scores(done, lambda r: topics[r], lambda t: t)
    assert before["pair_recall"] == 0.75          # 3 of 4 same-story pairs
    assert before["pair_precision"] == 1.0        # the only shared topic is one story
    assert before["macro_recall"] == 0.5          # one story fully together, one split
    assert before["macro_recall"] < before["pair_recall"]
    aliases = {eval_wiki.topic_key("SpiceJet Share Suspension"): "SpiceJet"}
    # Put b2 on the short name too, so the alias is what joins the story.
    topics["b2"] = "SpiceJet"
    after = eval_wiki.topic_pair_scores(
        done, lambda r: topics[r], lambda t: eval_wiki.resolve_topic(t, aliases))
    assert after["pair_recall"] == 1.0 and after["macro_recall"] == 1.0

    pairs = [
        {"topic": "UPI fraud", "into": "UPI scam cases", "same": True,
         "topic_headlines": ["NPCI tightens UPI fraud checks"], "into_headlines": ["UPI scam cases rise"]},
        {"topic": "Walmart Inc", "into": "Snowflake Inc", "same": False,
         "topic_headlines": ["Walmart Inc. (WMT)"], "into_headlines": ["Snowflake growth"]},
    ]
    short = eval_wiki.candidate_shortlist_recall(pairs)
    assert short["duplicates"] == 1 and short["recall"] == 1.0 and short["missed"] == []

    labelled = eval_wiki.load_pairs()
    live = eval_wiki.candidate_shortlist_recall(labelled)
    assert live["duplicates"] == sum(p.get("same") is True for p in labelled)
    assert 0.0 <= live["recall"] <= 1.0

    assert eval_wiki.token_groundedness("NPCI issued UPI rules", "NPCI issued new UPI rules yesterday") == 1.0
    low = eval_wiki.token_groundedness("invented quantum penalty", "NPCI issued UPI rules")
    assert low == 0.0

    rel = Relevance(config_mod.load(ROOT))
    assert eval_wiki.would_keep(rel, "NPCI tightens UPI fraud checks", "Banks must apply the new UPI rule.")
    assert not eval_wiki.would_keep(rel, "XYZ IPO Allotment Status", "Check your allotment.")

    # --only questions runs the question test alone and saves just that block.
    import tempfile
    real_q, real_dir = eval_wiki.eval_questions, eval_wiki.RESULTS_DIR
    seen = {}
    eval_wiki.eval_questions = lambda cfg, profile_name=None, model=None, path=None, rewrite=False: seen.update(model=model) or {
        "n": 1, "recall_at_k": 0.5, "any_hit": 1.0,
        "questions": [{"question": "Why?", "k": 8, "gold": 2, "hit": 1, "recall": 0.5}]}
    with tempfile.TemporaryDirectory() as tmp:
        eval_wiki.RESULTS_DIR = Path(tmp)
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                assert eval_wiki.main(["--only", "questions", "--model", "test-model"]) == 0
            saved = json.loads(next(Path(tmp).glob("*.json")).read_text(encoding="utf-8"))
        finally:
            eval_wiki.eval_questions, eval_wiki.RESULTS_DIR = real_q, real_dir
    assert seen == {"model": "test-model"}, seen
    assert set(saved) == {"model", "profile", "at", "questions"}, saved.keys()
    assert "1/2  Why?" in out.getvalue(), out.getvalue()

    # ---- answer checks ----
    assert eval_wiki._plain("\u20b91,200 crore and US$ 33.6 billion") == "rs1200 crore and $33.6 billion"
    got, missing = eval_wiki.facts_found("Reliance pays Rs. 16,371 crore in two instalments.", [["\u20b916,371"], ["instalment"], ["2029"]])
    assert (got, missing) == (2, ["2029"]), (got, missing)
    assert eval_wiki._plain("Suspended on December 10, 2026 and by 31st December") == "suspended on 10 december 2026 and by 31 december"
    assert eval_wiki.split_answer("Profile x. Dates: any. Names: none. 5 candidates.\n\nThe answer [1].")[0] == "The answer [1]."
    assert eval_wiki.declined("Not found: the indexed articles do not appear to cover this question.")
    assert eval_wiki.declined("anything", judge=lambda a: True) and not eval_wiki.declined("Not found", judge=lambda a: False)
    assert eval_wiki.declined("Not found: nothing", judge=lambda a: None)          # a judge that cannot tell: the phrases
    assert eval_wiki.declined("The sources do not mention any such ban.") and not eval_wiki.declined("The RBI raised the cap [1].")
    head, srcs = eval_wiki.split_answer("The cap is 5 lakh [1].\n\nSources:\n[1] 2026-12-10 - A title - www.x.com - raw/2026/12/10/a-b.md\n    found by: names\n")
    assert head.startswith("The cap") and srcs == {1: "raw/2026/12/10/a-b.md"}, (head, srcs)
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        (base / "raw").mkdir()
        (base / "raw" / "a.md").write_text("---\ntitle: x\n---\nThe regulator fined the bank for late reporting of fraud.\n", encoding="utf-8")
        ok, total, bad = eval_wiki.citation_support(
            "The regulator fined the bank for late fraud reporting [1]. Shares of Tesla doubled in Brazil overnight [1]. No cite here at all.",
            {1: "raw/a.md"}, base)
    assert (ok, total) == (1, 2) and "Tesla" in bad[0], (ok, total, bad)

    # --only notfound saves a "not_found" block and the report names what got through and what false-alarmed.
    real_nf = eval_wiki.eval_not_found
    eval_wiki.eval_not_found = lambda cfg, profile_name=None, model=None, path=None, controls=True, judge=True: {
        "n": 2, "caught": 0.5, "false_alarm": 0.5, "by_kind": {"absent": {"n": 1, "stopped": 1},
                                                              "near": {"n": 1, "stopped": 0},
                                                              "answerable": {"n": 2, "stopped": 1}},
        "questions": [
            {"question": "Zerodha fees?", "kind": "absent", "stopped": True, "picked": 0, "titles": []},
            {"question": "SpiceJet 2012 revenue?", "kind": "near", "stopped": False, "picked": 1, "titles": ["SpiceJet news"]},
            {"question": "Why was SpiceJet suspended?", "kind": "answerable", "stopped": False, "picked": 3, "titles": []},
            {"question": "Odd question?", "kind": "answerable", "stopped": True, "picked": 0, "titles": []}]}
    with tempfile.TemporaryDirectory() as tmp:
        eval_wiki.RESULTS_DIR = Path(tmp)
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                assert eval_wiki.main(["--only", "notfound"]) == 0
            saved = json.loads(next(Path(tmp).glob("*.json")).read_text(encoding="utf-8"))
        finally:
            eval_wiki.eval_not_found, eval_wiki.RESULTS_DIR = real_nf, real_dir
    text = out.getvalue()
    assert set(saved) == {"model", "profile", "at", "not_found"}, saved.keys()
    assert "stopped 50% of 2 unanswerable, false alarms 50% on" in " ".join(text.split()).replace("stopped 50%", "stopped 50%"), text
    assert "got through [near] SpiceJet 2012 revenue?" in text and "false alarm [answerable] Odd question?" in text, text
    assert "Zerodha" not in text   # a stopped absent question is not listed
    # the data files parse and every row has what the scorer reads
    import yaml
    # The question files are each person's own and not in git: checked only where they exist.
    mine = all((ROOT / "eval" / f).exists() for f in ("not_found.yml", "typos.yml", "questions.yml"))
    if mine:
        nf = yaml.safe_load((ROOT / "eval" / "not_found.yml").read_text(encoding="utf-8"))
        assert len(nf) >= 30 and {"absent", "offscope", "near", "wrongdate", "future", "falsepremise", "mixed"} <= {r["kind"] for r in nf}
        ty = yaml.safe_load((ROOT / "eval" / "typos.yml").read_text(encoding="utf-8"))
        qs = {r["question"]: r for r in yaml.safe_load((ROOT / "eval" / "questions.yml").read_text(encoding="utf-8"))}
        assert ty and all(t["original"] in qs and t["raws"] == qs[t["original"]]["raws"] and t["question"] != t["original"]
                          for t in ty)

    # ---- the results page is built from saved runs, and an empty reply is not scored ----
    import report
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        run = {"model": "m", "profile": "p", "at": "2026-12-24T10:00:00",
               "answers": {"n": 3, "facts_found": 0.5, "all_facts_questions": 0.5, "citations_supported": 1.0,
                           "cited_sentences": 4, "declined": 0.5, "by_kind": {},
                           "questions": [
                               {"question": "q1", "kind": "facts", "facts": 2, "found": 1, "missing": ["x"], "answer": "a"},
                               {"question": "q2", "kind": "absent", "declined": True, "answer": "Not found"},
                               {"question": "q3", "kind": "absent", "declined": False, "answer": ""}]}}
        Path(tmp, "2026-12-24T100000-m.json").write_text(json.dumps(run), encoding="utf-8")
        page = report.build(report.load_runs(Path(tmp)), set(), set())
        assert "Whole answers" in page and "of 1 unanswerable" in page and "got no reply" in page
        assert report.build([], set(), set()).startswith("<!DOCTYPE html>")
        # two engines are compared side by side, and a profile's own runs head the page
        other = json.loads(json.dumps(run).replace('"profile": "p"', '"profile": "q"'))
        for r in (run, other):
            r["questions"] = {"n": 39, "recall_at_k": 0.9, "any_hit": 1.0, "questions": [{"question": "a", "hit": 1, "gold": 1, "recall": 1.0}]}
        runs = [{"at": "2026-12-24T10:00:00", "model": "m", "profile": "p", "key": "questions", "block": run["questions"], "file": "a"},
                {"at": "2026-12-25T10:00:00", "model": "n", "profile": "q", "key": "questions", "block": other["questions"], "file": "b"}]
        page = report.build(runs, set(), set(), "p")
        assert "Engines side by side" in page and "rtx" not in page and "for m on p" in page

    print("eval scores ok")


if __name__ == "__main__":
    main()
