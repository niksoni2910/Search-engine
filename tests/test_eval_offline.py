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

    print("eval scores ok")


if __name__ == "__main__":
    main()
