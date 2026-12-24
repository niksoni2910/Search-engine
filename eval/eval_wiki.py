"""Measure how well the local model builds the wiki, against answers checked by hand.

    python eval/eval_wiki.py                 # both tests, the profile's model
    python eval/eval_wiki.py --model gemma4:e4b --only merges
    python eval/eval_wiki.py --skip-merge    # article flags and first-pass topics only
    python eval/eval_wiki.py --only questions   # question retrieval only, about a minute
    python eval/eval_wiki.py seed            # pick ~100 articles for the article test
    python eval/eval_wiki.py rescore         # add the new merge scores to saved results

Two tests, each with its own answer file in eval/:

  merge_pairs.yml   topic pairs with `same: true/false` (null = unsure, not scored).
                    The duplicate check is asked about each pair, exactly as a wiki
                    update asks. Scores, for the model and again after the subject check:
                    precision = right merges / merges made
                    recall    = right merges / real duplicates
                    F0.5      = the same two, weighted so a wrong merge costs more than a miss
                    candidate recall = real duplicates the production shortlist
                    (shared names and words, top 8) would have shown the model.
                    Precision matters most: a wrong merge hides articles.

  articles.yml      articles with the right flags and a `group` per story. Only
                    entries with `checked: true` are scored. Check them by hand in
                    Excel: `python eval/labels.py export`, edit eval/labels.xlsx,
                    then `python eval/labels.py import`. Optional fields, scored
                    when set and not null: business_lines, organisations, relations,
                    summary_facts.
                    Flags: accuracy, and precision / recall / F1 of the positive class
                    for npci_relevant, is_scam and is_law. impact_type, size, horizon
                    and law_status (only where the article is a law) get accuracy,
                    macro-F1 and a confusion matrix.
                    Topics: pair precision / recall, and the same averaged per story
                    so one long story does not dominate. Scored before the merge step
                    and again after it. Index story groups are scored the same way.
                    summary_token_groundedness: share of the summary's words that
                    also appear in the article (a word check, not a claim check).

Optional files, used on a full run when they exist:

  links.yml         - raw, links: [{raw, type}]   precision / recall of article links
  questions.yml     - question, raws, k           recall@k of the shortlist, no model
  keep.yml          - title, text, keep           precision / recall of the crawl filter

Each run is saved to eval/results/ so runs (models, prompt changes) can be compared.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import random
import shutil
import sys
import tempfile
import time
from collections import Counter
from itertools import combinations
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from wiki import newsindex  # noqa: E402
from wiki import update as wiki_update  # noqa: E402
from crawler import config as config_mod  # noqa: E402
from crawler.entities import EntityFinder  # noqa: E402
from crawler.graph import name_key  # noqa: E402
from wiki.entrystore import EntryStore, topic_key  # noqa: E402

PAIRS_FILE = HERE / "merge_pairs.yml"
ARTICLES_FILE = HERE / "articles.yml"
ARTICLE_DIR = HERE / "articles"
RESULTS_DIR = HERE / "results"
LINKS_FILE = HERE / "links.yml"
QUESTIONS_FILE = HERE / "questions.yml"
FOLLOWUPS_FILE = HERE / "followups.yml"
KEEP_FILE = HERE / "keep.yml"
FLAGS = ("npci_relevant", "is_scam", "is_law", "law_status", "impact_type", "size", "horizon")
BOOL_FLAGS = ("npci_relevant", "is_scam", "is_law")
ENUM_FLAGS = ("impact_type", "size", "horizon")
CANDIDATE_NOTE = (
    "Top 8 other topics named in merge_pairs.yml, scored the way a wiki update "
    "picks merge candidates: 2 per shared organisation (NPCI, RBI and UPI ignored) "
    "plus 1.5 per shared word. A full archive has more topics, so a duplicate that "
    "is in this shortlist can still fall out of the top 8 there."
)


def ratio(a: int, b: int) -> float | None:
    return round(a / b, 3) if b else None


def pct(x) -> str:
    return "  n/a" if x is None else f"{x:5.0%}"


def f_beta(precision, recall, beta: float = 1.0):
    """Harmonic mean weighted by beta. beta 0.5 weighs precision more than recall."""
    if precision is None or recall is None:
        return None
    b2 = beta * beta
    denom = b2 * precision + recall
    if denom == 0:
        return 0.0
    return round((1 + b2) * precision * recall / denom, 3)


def resolve_topic(topic: str, aliases: dict[str, str]) -> str:
    """Follow topic_aliases: old name key -> the topic it was merged into."""
    seen = set()
    while topic_key(topic) in aliases and topic_key(topic) not in seen:
        seen.add(topic_key(topic))
        topic = aliases[topic_key(topic)]
    return topic


def load_pairs() -> list:
    return yaml.safe_load(PAIRS_FILE.read_text(encoding="utf-8")) or []


# ---------- pure scores ----------
def _class_counts(rows, lab: str) -> tuple[int, int, int]:
    tp = sum(str(g) == lab and str(p) == lab for _, g, p in rows)
    fp = sum(str(g) != lab and str(p) == lab for _, g, p in rows)
    fn = sum(str(g) == lab and str(p) != lab for _, g, p in rows)
    return tp, fp, fn


def enum_score(rows: list[tuple]) -> dict:
    """rows are (id, gold, predicted). macro-F1 is the unweighted mean over gold classes."""
    labels = sorted({str(g) for _, g, p in rows})
    per = {}
    f1s = []
    for lab in labels:
        tp, fp, fn = _class_counts(rows, lab)
        prec, rec = ratio(tp, tp + fp), ratio(tp, tp + fn)
        f1 = 0.0 if prec is None and fn else f_beta(prec, rec, 1)
        per[lab] = {"precision": prec, "recall": rec, "f1": f1, "support": tp + fn}
        f1s.append(0.0 if f1 is None else f1)
    matrix: dict[str, dict[str, int]] = {}
    for _, g, p in rows:
        matrix.setdefault(str(g), {})
        matrix[str(g)][str(p)] = matrix[str(g)].get(str(p), 0) + 1
    return {"n": len(rows), "accuracy": ratio(sum(g == p for _, g, p in rows), len(rows)),
            "macro_f1": round(sum(f1s) / len(f1s), 3) if f1s else None,
            "per_class": per, "confusion": matrix,
            "wrong": [raw for raw, g, p in rows if g != p]}


def score_flags(done: list[dict], got: dict) -> dict:
    """Accuracy for every flag. Booleans also get precision and recall of the
    positive class, which accuracy hides when almost every article is negative.
    law_status is scored only on articles that are laws."""
    out = {}
    for f in BOOL_FLAGS:
        rows = [(a["raw"], a[f], got[a["raw"]].get(f)) for a in done if a.get(f) is not None]
        tp = sum(g is True and p is True for _, g, p in rows)
        fp = sum(g is not True and p is True for _, g, p in rows)
        fn = sum(g is True and p is not True for _, g, p in rows)
        prec, rec = ratio(tp, tp + fp), ratio(tp, tp + fn)
        out[f] = {"n": len(rows), "accuracy": ratio(sum(g == p for _, g, p in rows), len(rows)),
                  "precision": prec, "recall": rec, "f1": f_beta(prec, rec, 1),
                  "support": tp + fn, "wrong": [raw for raw, g, p in rows if g != p]}
    for f in ENUM_FLAGS:
        rows = [(a["raw"], a[f], got[a["raw"]].get(f)) for a in done if a.get(f) is not None]
        out[f] = enum_score(rows)
    law = [(a["raw"], a["law_status"], got[a["raw"]].get("law_status"))
           for a in done if a.get("is_law") is True and a.get("law_status") is not None]
    out["law_status"] = enum_score(law)
    out["law_status"]["when"] = "is_law is true"
    return out


def _item_set(values, keyfn) -> set:
    out = set()
    for x in values or []:
        if isinstance(x, dict):
            key = keyfn(x)
            if isinstance(key, tuple):
                if all(key):
                    out.add(key)
            elif key:
                out.add(key)
        else:
            key = keyfn(x)
            if key:
                out.add(key)
    return out


def multilabel(pairs: list[tuple], keyfn) -> dict:
    """Micro precision / recall over the members of each set, plus exact-set accuracy."""
    tp = fp = fn = exact = 0
    for gold, pred in pairs:
        g, p = _item_set(gold, keyfn), _item_set(pred, keyfn)
        tp += len(g & p)
        fp += len(p - g)
        fn += len(g - p)
        exact += g == p
    prec, rec = ratio(tp, tp + fp), ratio(tp, tp + fn)
    return {"n": len(pairs), "precision": prec, "recall": rec, "f1": f_beta(prec, rec, 1),
            "exact": ratio(exact, len(pairs))}


def _rows(done, got, field) -> list[tuple]:
    return [(a[field], got[a["raw"]].get(field)) for a in done if a.get(field) is not None]


def line_key(value) -> str:
    return " ".join(str(value).lower().split())


def rel_key(value) -> tuple:
    if not isinstance(value, dict):
        return ("", "", "")
    return (name_key(value.get("subject") or ""), str(value.get("relation") or "").strip().lower(),
            name_key(value.get("object") or ""))


def fact_covered(fact: str, summary: str) -> bool:
    words = newsindex._tokens(fact)
    if not words:
        return str(fact).lower() in str(summary).lower()
    return words <= newsindex._tokens(summary)


def score_optional_labels(done: list[dict], got: dict) -> dict:
    """Fields the article file may carry. Absent or null fields are left out."""
    out = {}
    if rows := _rows(done, got, "business_lines"):
        out["business_lines"] = multilabel(rows, line_key)
    if rows := _rows(done, got, "organisations"):
        out["organisations"] = multilabel(rows, name_key)
    if rows := _rows(done, got, "relations"):
        out["relations"] = multilabel(rows, rel_key)
    facts = [(a["summary_facts"], str(got[a["raw"]].get("summary") or ""))
             for a in done if a.get("summary_facts")]
    if facts:
        hit = total = 0
        for wanted, summary in facts:
            for fact in wanted:
                total += 1
                hit += fact_covered(str(fact), summary)
        out["summary_facts"] = {"n": len(facts), "facts": total, "recall": ratio(hit, total)}
    return out


def token_groundedness(summary: str, body: str) -> float | None:
    """Share of the summary's words that also occur in the article."""
    words = newsindex._tokens(summary)
    if not words:
        return None
    return round(len(words & newsindex._tokens(body)) / len(words), 3)


def topic_pair_scores(done: list[dict], topic_of, resolve) -> dict:
    """Pair scores, plus the mean of those scores inside each story and each
    predicted cluster. A story of five articles then counts once, the same as
    a story of two. Empty topics never count as a match."""
    def key(raw: str) -> str:
        return topic_key(resolve(topic_of(raw) or ""))

    labelled = [a for a in done if a.get("group")]
    same_topic = same_group = both = 0
    for a, b in combinations(labelled, 2):
        t = bool(key(a["raw"])) and key(a["raw"]) == key(b["raw"])
        g = a["group"] == b["group"]
        same_topic += int(t)
        same_group += int(g)
        both += int(t and g)
    recs = []
    by_group: dict[str, list] = {}
    for a in labelled:
        by_group.setdefault(a["group"], []).append(a)
    for members in by_group.values():
        if len(members) < 2:
            continue
        hit = total = 0
        for a, b in combinations(members, 2):
            total += 1
            hit += bool(key(a["raw"])) and key(a["raw"]) == key(b["raw"])
        recs.append(hit / total)
    precs = []
    by_topic: dict[str, list] = {}
    for a in labelled:
        k = key(a["raw"])
        if k:
            by_topic.setdefault(k, []).append(a)
    for members in by_topic.values():
        if len(members) < 2:
            continue
        hit = total = 0
        for a, b in combinations(members, 2):
            total += 1
            hit += a["group"] == b["group"]
        precs.append(hit / total)

    def mean(xs: list[float]):
        return round(sum(xs) / len(xs), 3) if xs else None

    return {"pair_precision": ratio(both, same_topic), "pair_recall": ratio(both, same_group),
            "macro_precision": mean(precs), "macro_recall": mean(recs),
            "pairs_same_topic": same_topic, "pairs_same_group": same_group, "pairs_both": both,
            "topics_used": len({key(a["raw"]) for a in done if key(a["raw"])}),
            "stories": len({a["group"] for a in labelled})}


def candidate_shortlist_recall(pairs: list, finder=None) -> dict:
    """Would the wiki update's own shortlist have included each real duplicate?

    The universe is the topics named in the pair file, not the live archive.
    """
    names: list[str] = []
    headlines: dict[str, list[str]] = {}
    for p in pairs:
        for side, key in (("topic", "topic_headlines"), ("into", "into_headlines")):
            name = p.get(side)
            if not name:
                continue
            if name not in names:
                names.append(name)
            for line in p.get(key) or []:
                if line not in headlines.setdefault(name, []):
                    headlines[name].append(line)
    tokens = {n: wiki_update._topic_tokens(n) for n in names}
    hubs = newsindex.ALWAYS_HUBS
    entities = {n: set() for n in names}
    if finder is not None:
        for n in names:
            text = "\n".join([n, *headlines.get(n, [])])
            entities[n] = {e.name.lower() for e in finder.find(text) if e.name.lower() not in hubs}

    def shortlist(topic: str) -> list[str]:
        scored = []
        for other in names:
            if other == topic:
                continue
            score = 2 * len(entities[topic] & entities[other])
            score += 1.5 * len(tokens[topic] & tokens[other])
            if score >= 1.5:
                scored.append((score, other))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [other for _, other in scored[:8]]

    real = [p for p in pairs if p.get("same") is True]
    missed = []
    hits = 0
    for p in real:
        if p.get("into") in shortlist(p["topic"]):
            hits += 1
        else:
            missed.append(f"{p['topic']} -> {p['into']}")
    return {"note": CANDIDATE_NOTE, "topics": len(names), "duplicates": len(real),
            "in_shortlist": hits, "recall": ratio(hits, len(real)), "missed": missed}


def would_keep(rel, title: str, text: str) -> bool:
    """The crawl's relevance decision on a title and body, ignoring age and duplicates."""
    if rel.negative_hit(title) or rel.junk_title(title) or rel.language_problem(title, text):
        return False
    body = f"{title} {text}"
    matched = rel.matched(body)
    if matched and rel.context_problem(body, matched):
        matched = []
    if not matched and len(rel.weak_hits(body)) < rel.weak_needed:
        return False
    return rel.negative_hit(body) is None


def summary_groundedness(done, got, base: Path) -> dict:
    scores = []
    for a in done:
        try:
            _, body = newsindex.read_article(base / a["raw"])
        except (OSError, ValueError):
            continue
        g = token_groundedness(str(got[a["raw"]].get("summary") or ""), body)
        if g is not None:
            scores.append(g)
    return {"n": len(scores), "mean": round(sum(scores) / len(scores), 3) if scores else None,
            "note": "Share of the summary's words that also appear in the article. Not a check that each claim is true."}


def story_scores(base: Path, done: list[dict]) -> dict:
    path = base / "news_index.db"
    if not path.exists():
        return {"skipped": "no news index"}
    idx = newsindex.NewsIndex(path)
    try:
        ids = {r["raw"]: "" if r["story_id"] is None else str(r["story_id"])
               for r in idx.db.execute("SELECT raw, story_id FROM articles")}
    finally:
        idx.close()
    scored = topic_pair_scores(done, lambda raw: ids.get(raw, ""), lambda t: t)
    scored["clusters"] = scored["topics_used"]
    return scored


# ---------- merges ----------
def eval_merges(url: str, model: str, profile: dict, finder=None) -> dict:
    pairs = load_pairs()
    system = (f"{wiki_update.MERGE_PROMPT_FILE.read_text(encoding='utf-8')}\n"
              f"Schema:\n{json.dumps(wiki_update.MERGE_SCHEMA)}")
    # As in a wiki update: each topic once, with all its candidates, 8 topics per call.
    titles: dict[str, list[str]] = {}
    cands: dict[str, list[str]] = {}
    for p in pairs:
        titles[p["topic"]] = p["topic_headlines"]
        titles[p["into"]] = p["into_headlines"]
        cands.setdefault(p["topic"], []).append(p["into"])
    counts = Counter({t: len(h) for t, h in titles.items()})
    topics = list(cands)
    asked, said, kept, errors = [], set(), set(), 0
    batches = (len(topics) + 7) // 8
    for start in range(0, len(topics), 8):
        print(f"  merge batch {start // 8 + 1}/{batches}", flush=True)
        batch = [(t, cands[t]) for t in topics[start:start + 8]]
        chunk = [p for p in pairs if p["topic"] in dict(batch)]
        try:
            reply = wiki_update.ask_merges(url, model, profile["num_ctx"], system,
                                           wiki_update.merge_request(batch, counts, titles),
                                           profile.get("think", False))
        except Exception as ex:  # noqa: BLE001 - counted and reported, the rest still runs
            print(f"  merge batch failed: {ex}", file=sys.stderr)
            errors += 1
            continue
        asked += chunk
        said |= {(m.get("topic"), m.get("into")) for m in reply.get("merges") or [] if isinstance(m, dict)}
        kept |= {(t, into) for t, into, _ in wiki_update.accepted_merges(reply, batch, titles)}
    scored = [p for p in asked if p.get("same") is not None]
    real = {(p["topic"], p["into"]) for p in scored if p["same"]}
    wrong = {(p["topic"], p["into"]) for p in scored if not p["same"]}

    def score(merged: set) -> dict:
        merged = merged & (real | wrong)
        prec = ratio(len(merged & real), len(merged))
        rec = ratio(len(merged & real), len(real))
        return {"merges": len(merged), "right": len(merged & real),
                "precision": prec, "recall": rec, "f0_5": f_beta(prec, rec, 0.5)}

    return {"pairs": len(scored), "duplicates": len(real), "failed_batches": errors,
            "model": score(said), "after_check": score(kept),
            "candidate_shortlist": candidate_shortlist_recall(pairs, finder),
            "wrong_merges": sorted(f"{a} -> {b}" for a, b in kept & wrong),
            "missed": sorted(f"{a} -> {b}" for a, b in real - kept),
            "stopped_by_check": sorted(f"{a} -> {b}" for a, b in (said - kept) & (real | wrong))}


# ---------- articles ----------
def _apply_merges(base: Path, model: str, profile: dict, cfg, done: list[dict]) -> tuple[dict, dict]:
    finder = EntityFinder(cfg)
    store = EntryStore(base / "wiki_entries.db")
    idx = newsindex.NewsIndex(base / "news_index.db", finder)
    try:
        entries = store.all()
        stats = wiki_update.merge_topics(idx, entries, store, profile["url"], model, profile)
        if stats.get("changed"):
            idx.update(base, entries)
        got = store.all()
        aliases = store.aliases()
        after = topic_pair_scores(done, lambda raw: got[raw].get("topic") or "",
                                  lambda topic: resolve_topic(topic, aliases))
        return after, {"checked": stats.get("checked", 0), "merged": stats.get("merged", 0),
                       "changed": stats.get("changed", 0), "calls": stats.get("calls", 0)}
    finally:
        idx.close()
        store.close()


def eval_articles(model: str, profile_name: str | None, profile: dict, cfg, skip_merge: bool = False) -> dict:
    gold = [a for a in (yaml.safe_load(ARTICLES_FILE.read_text(encoding="utf-8")) or []) if a.get("checked")]
    if not gold:
        return {"skipped": "no checked articles in eval/articles.yml (run `seed`, then check them)"}
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        for a in gold:
            dest = base / a["raw"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ARTICLE_DIR / a["raw"], dest)
        argv = ["--output-dir", tmp, "--max-files", "0", "--skip-links", "--skip-topic-check", "--model", model]
        if profile_name:
            argv += ["--profile", profile_name]
        started = time.monotonic()
        wiki_update.main(argv)
        secs = time.monotonic() - started
        store = EntryStore(base / "wiki_entries.db")
        got = store.all()
        store.close()
        done = [a for a in gold if a["raw"] in got]
        before = topic_pair_scores(done, lambda raw: got[raw].get("topic") or "", lambda t: t)
        result = {"articles": len(gold), "summarised": len(done), "failed": len(gold) - len(done),
                  "seconds_per_article": round(secs / max(len(done), 1), 1),
                  "flags": score_flags(done, got), "labels": score_optional_labels(done, got),
                  "summary_token_groundedness": summary_groundedness(done, got, base),
                  "topics_before": before}
        if skip_merge:
            result["topics_after"] = {"skipped": "--skip-merge"}
            result["stories"] = story_scores(base, done)
            return result
        try:
            after, info = _apply_merges(base, model, profile, cfg, done)
            result["topics_after"] = after
            result["merge"] = info
        except Exception as ex:  # noqa: BLE001 - the before-merge scores are still useful
            print(f"  topic merge failed: {ex}", file=sys.stderr)
            result["topics_after"] = {"error": str(ex)}
        result["stories"] = story_scores(base, done)
        return result


# ---------- optional label files ----------
def eval_links(cfg) -> dict | None:
    if not LINKS_FILE.exists():
        return None
    rows = yaml.safe_load(LINKS_FILE.read_text(encoding="utf-8")) or []
    db = cfg.path("output_dir") / "news_index.db"
    if not db.exists():
        return {"skipped": "no news index; run a wiki update first"}
    gold, sources = set(), set()
    for row in rows:
        sources.add(row["raw"])
        for link in row.get("links") or []:
            gold.add((row["raw"], link["raw"], link["type"]))
    idx = newsindex.NewsIndex(db)
    try:
        pred = set()
        query = ("SELECT a.raw src, o.raw dst, l.type FROM links l "
                 "JOIN articles a ON a.id = l.article_id JOIN articles o ON o.id = l.other_id")
        for r in idx.db.execute(query):
            if r["src"] in sources:
                pred.add((r["src"], r["dst"], r["type"]))
    finally:
        idx.close()
    tp = len(pred & gold)
    prec, rec = ratio(tp, len(pred)), ratio(tp, len(gold))
    return {"n": len(sources), "gold_links": len(gold), "predicted": len(pred),
            "precision": prec, "recall": rec, "f1": f_beta(prec, rec, 1),
            "missed": sorted(f"{a} -{t}-> {b}" for a, b, t in gold - pred),
            "extra": sorted(f"{a} -{t}-> {b}" for a, b, t in pred - gold)}


def eval_questions(cfg, profile_name: str | None = None, model: str | None = None,
                   path: Path | None = None, rewrite: bool = False) -> dict | None:
    """Recall@k after the model picks titles. Full-text search is only the fallback."""
    src = path or QUESTIONS_FILE
    if not src.exists():
        return None
    rows = yaml.safe_load(src.read_text(encoding="utf-8")) or []
    db = cfg.path("output_dir") / "news_index.db"
    if not db.exists():
        return {"skipped": "no news index; run a wiki update first"}
    from wiki import query as wiki_query  # local: it pulls the query stack only when this file exists
    _name, profile = wiki_update.load_profile(cfg.settings, profile_name)
    model, url = model or profile["model"], profile["url"]
    think, num_ctx = profile.get("think", False), profile["num_ctx"]
    idx = newsindex.NewsIndex(db, EntityFinder(cfg))
    try:
        scored = []
        for n, row in enumerate(rows, 1):
            print(f"  question {n}/{len(rows)}", flush=True)
            question = row["question"]
            extra = wiki_query.rewrite_terms(url, model, num_ctx, question) if rewrite else []
            k = int(row.get("k") or 8)
            gold = set(row.get("raws") or [])
            cands, names, _ = wiki_query.gather(
                idx, None, question, wiki_query.publication_dates(question), None, use_tree=False, enough=k,
                extra_terms=extra)
            short = wiki_query.shortlist(cands)
            picked = wiki_query.pick_articles(url, model, num_ctx, think, question, short, k)
            if picked is None:
                if not any("keyword search" in r for c in cands.values() for r in c["reasons"]):
                    for rank, a in enumerate(idx.search(
                            question, [e["name"] for e in names], wiki_query.publication_dates(question), limit=25)):
                        c = cands.setdefault(a["id"], {**a, "reasons": [], "score": 0.0})
                        c["reasons"].append("keyword search (fallback)")
                        c["score"] += 0.6 / (1 + rank * 0.15)
                    short = wiki_query.shortlist(cands)
                top = {c.get("raw") for c in short[:k]}
            else:
                by_id = {c["id"]: c for c in short}
                top = {by_id[i]["raw"] for i in picked if i in by_id}
            hit = len(gold & top)
            missed = sorted(Path(raw).name for raw in gold - top)
            scored.append({"question": question, "extra_terms": extra, "k": k, "gold": len(gold), "hit": hit,
                           "recall": ratio(hit, len(gold)), "any_hit": hit > 0, "missed": missed})
    finally:
        idx.close()
    recalls = [s["recall"] for s in scored if s["recall"] is not None]
    covered = [s for s in scored if s["any_hit"]]
    return {"n": len(scored), "recall_at_k": round(sum(recalls) / len(recalls), 3) if recalls else None,
            "any_hit": round(len(covered) / len(scored), 3) if scored else None,
            "questions": scored,
            "note": "The model picks up to 8 titles. Named articles are ordered by how many "
                    "question words are in the title, then by date. Full-text search runs only "
                    "when fewer than 8 articles match, or the pick fails. "
                    "The page tree is not walked and the model does not write the answer."}


def eval_keep(cfg) -> dict | None:
    if not KEEP_FILE.exists():
        return None
    from crawler.relevance import Relevance
    rows = [r for r in (yaml.safe_load(KEEP_FILE.read_text(encoding="utf-8")) or []) if r.get("keep") is not None]
    rel = Relevance(cfg)
    tp = fp = fn = 0
    wrong = []
    for r in rows:
        pred = would_keep(rel, str(r.get("title") or ""), str(r.get("text") or ""))
        gold = bool(r["keep"])
        if pred and gold:
            tp += 1
        elif pred and not gold:
            fp += 1
            wrong.append(r.get("title"))
        elif gold:
            fn += 1
            wrong.append(r.get("title"))
    prec, rec = ratio(tp, tp + fp), ratio(tp, tp + fn)
    return {"n": len(rows), "precision": prec, "recall": rec, "f1": f_beta(prec, rec, 1),
            "f0_5": f_beta(prec, rec, 0.5), "wrong": wrong,
            "note": "Headline junk, language and negative-keyword checks, then a keyword or "
                    "two weak-term families on the title and text. Age, blocked sites and "
                    "already-seen are not part of this score."}


# ---------- seeding ----------
def _seeded_fields(entry: dict) -> dict:
    out = {f: entry.get(f) for f in FLAGS}
    for f in ("business_lines", "organisations", "summary"):
        if entry.get(f):
            out[f] = entry[f]
    rels = [r for r in entry.get("relations") or [] if isinstance(r, dict)]
    if rels:
        out["relations"] = [{k: r.get(k, "") for k in ("subject", "relation", "object")} for r in rels]
    return out


def seed(base: Path, n: int) -> None:
    """Pick about n summarised articles (scams, laws, stories told by several
    articles, and a random rest), copy them to eval/articles/ and write
    articles.yml with the model's current answers, `checked: false`."""
    if ARTICLES_FILE.exists():
        sys.exit(f"{ARTICLES_FILE} exists; delete it to seed again")
    store = EntryStore(base / "wiki_entries.db")
    entries = {r: e for r, e in store.all().items() if (base / r).exists()}
    store.close()
    rng = random.Random(0)
    pool = sorted(entries)
    rng.shuffle(pool)
    picked: list[str] = []

    def take(raws, k):
        for r in [r for r in raws if r not in picked][:k]:
            picked.append(r)

    take([r for r in pool if entries[r].get("is_scam")], n // 7)
    take([r for r in pool if entries[r].get("is_law")], n // 7)
    by_topic: dict[str, list[str]] = {}
    for r in pool:
        by_topic.setdefault(entries[r]["topic"], []).append(r)
    for t in sorted((t for t, rs in by_topic.items() if len(rs) >= 2), key=lambda t: -len(by_topic[t]))[:n // 6]:
        take(by_topic[t], 3)
    take(pool, n - len(picked))
    rows = []
    for r in sorted(picked):
        e = entries[r]
        dest = ARTICLE_DIR / r
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(base / r, dest)
        rows.append({"raw": r, "title": e["title"], "checked": False, "group": e["topic"], **_seeded_fields(e)})
    head = ("# Answers for the article test. These are the model's answers at seeding time:\n"
            "# correct each entry, then set `checked: true`. Only checked entries are scored.\n"
            "# group: articles about the same story share a group name (any text).\n"
            "# A field set to null is not scored.\n"
            "# Optional, scored only when set: business_lines, organisations, relations\n"
            "# (subject / relation / object), summary_facts (claims the summary must cover).\n")
    ARTICLES_FILE.write_text(head + yaml.safe_dump(rows, allow_unicode=True, sort_keys=False, width=200),
                             encoding="utf-8")
    print(f"{len(rows)} articles copied to {ARTICLE_DIR} and listed in {ARTICLES_FILE}")


# ---------- report ----------
def _print_clusters(label: str, scored: dict | None, unit: str) -> None:
    if not scored:
        return
    if "skipped" in scored:
        print(f"  {label}: skipped, {scored['skipped']}")
        return
    if "error" in scored:
        print(f"  {label}: failed, {scored['error']}")
        return
    print(f"  {label}: {scored['topics_used']} {unit} for {scored['stories']} stories; "
          f"pair precision {pct(scored['pair_precision'])}, recall {pct(scored['pair_recall'])}; "
          f"per-story precision {pct(scored['macro_precision'])}, recall {pct(scored['macro_recall'])}")


def report(res: dict) -> None:
    print(f"\n== {res['model']} ({res['at']})")
    m = res.get("merges")
    if m:
        print(f"merges: {m['pairs']} labelled pairs, {m['duplicates']} real duplicates"
              + (f", {m['failed_batches']} batches failed" if m["failed_batches"] else ""))
        s = m["after_check"]
        print(f"  {s['merges']:3} merges kept  precision {pct(s['precision'])}  "
              f"recall {pct(s['recall'])}  F0.5 {pct(s.get('f0_5'))}")
        c = m.get("candidate_shortlist")
        if c:
            print(f"  candidate shortlist      {c['in_shortlist']:3}/{c['duplicates']} real duplicates  "
                  f"recall {pct(c['recall'])}")
            for x in c.get("missed") or []:
                print(f"    missed by shortlist: {x}")
        for k in ("wrong_merges", "missed"):
            if m[k]:
                print(f"  {k.replace('_', ' ')}:")
                for x in m[k]:
                    print(f"    {x}")
    a = res.get("articles")
    if a and "skipped" in a:
        print(f"articles: skipped, {a['skipped']}")
    elif a:
        print(f"articles: {a['summarised']}/{a['articles']} summarised, {a['seconds_per_article']} s each")
        for f, s in a["flags"].items():
            if not s.get("n"):
                continue
            line = f"  {f:16} acc {pct(s['accuracy'])} of {s['n']}"
            if "support" in s:
                line += (f"   P {pct(s['precision'])}  R {pct(s['recall'])}  F1 {pct(s['f1'])}"
                         f"  ({s['support']} positive)" if s["support"] else "   no positive cases")
            elif s.get("macro_f1") is not None:
                line += f"   macro-F1 {pct(s['macro_f1'])}"
                support = ", ".join(f"{lab} {info['support']}" for lab, info in
                                     sorted((s.get("per_class") or {}).items(),
                                            key=lambda kv: (-kv[1]["support"], kv[0])))
                if support:
                    line += f"  ({support})"
                if s.get("when"):
                    line += f"  ({s['when']})"
            print(line)
            for gold, preds in (s.get("confusion") or {}).items():
                for pred, n in preds.items():
                    if pred != gold:
                        print(f"      {gold} -> {pred}: {n}")
        for name, s in (a.get("labels") or {}).items():
            if "recall" in s and "precision" not in s:
                print(f"  {name:16} recall {pct(s['recall'])} of {s['facts']} facts")
            else:
                print(f"  {name:16} P {pct(s['precision'])}  R {pct(s['recall'])}  "
                      f"F1 {pct(s['f1'])}  exact {pct(s['exact'])}  (n {s['n']})")
        g = a.get("summary_token_groundedness") or {}
        if g.get("n"):
            print(f"  summary words    {pct(g['mean'])} of each summary also appear in the article"
                  f"  (n {g['n']})")
        _print_clusters("topics before merge", a.get("topics_before"), "topics")
        _print_clusters("topics after merge", a.get("topics_after"), "topics")
        if a.get("merge"):
            info = a["merge"]
            print(f"  merge step: {info['checked']} topics checked, {info['merged']} merged, "
                  f"{info['changed']} articles moved")
        _print_clusters("index stories", a.get("stories"), "clusters")
    for key, title in (("links", "links"), ("questions", "questions"),
                       ("followups", "follow-ups"), ("keep", "crawl filter")):
        block = res.get(key)
        if not block:
            continue
        if "skipped" in block:
            print(f"{title}: skipped, {block['skipped']}")
        elif key in ("questions", "followups"):
            line = f"{title}: recall@k {pct(block['recall_at_k'])} over {block['n']}"
            if block.get("any_hit") is not None:
                line += f", at least one gold article {pct(block['any_hit'])}"
            print(line)
            for q in block.get("questions") or []:
                if q.get("recall") is not None and q["recall"] < 1:
                    print(f"  {q['hit']}/{q['gold']}  {q['question']}")
        else:
            print(f"{title}: n {block['n']}  precision {pct(block['precision'])}  "
                  f"recall {pct(block['recall'])}  F1 {pct(block['f1'])}")


def rescore_saved(cfg) -> int:
    """Write F0.5 and candidate recall into results that were saved before those scores existed."""
    if not RESULTS_DIR.exists():
        print("no saved results")
        return 0
    cand = candidate_shortlist_recall(load_pairs(), EntityFinder(cfg))
    n = 0
    for path in sorted(RESULTS_DIR.glob("*.json")):
        res = json.loads(path.read_text(encoding="utf-8"))
        merges = res.get("merges")
        if not merges:
            continue
        for key in ("model", "after_check"):
            block = merges.get(key) or {}
            block["f0_5"] = f_beta(block.get("precision"), block.get("recall"), 0.5)
            merges[key] = block
        merges["candidate_shortlist"] = cand
        path.write_text(json.dumps(res, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"rescored {path.relative_to(ROOT)}")
        n += 1
    if not n:
        print("no merge results to rescore")
    return 0


def main(argv: list[str] | None = None) -> int:
    try:  # Windows consoles use cp1252 and fail on questions that contain "₹"
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", nargs="?", default="run", choices=("run", "seed", "rescore"))
    ap.add_argument("--only", choices=("merges", "articles", "questions", "followups"))
    ap.add_argument("--profile")
    ap.add_argument("--model")
    ap.add_argument("--skip-merge", action="store_true",
                    help="score article topics from the first pass only")
    ap.add_argument("-n", type=int, default=100, help="articles to pick with `seed`")
    ap.add_argument("--rewrite", action="store_true", help="questions: ask the model for extra search terms first")
    ap.add_argument("--file", type=Path, help="questions: another question file (eval/paraphrases.yml)")
    args = ap.parse_args(argv)
    cfg = config_mod.load(ROOT)
    if args.command == "seed":
        seed(cfg.path("output_dir"), args.n)
        return 0
    if args.command == "rescore":
        return rescore_saved(cfg)
    name, profile = wiki_update.load_profile(cfg.settings, args.profile)
    model = args.model or profile["model"]
    res = {"model": model, "profile": name, "at": dt.datetime.now().isoformat(timespec="seconds")}
    finder = EntityFinder(cfg)
    # A profile with its own archive has its own follow-ups: followups_<profile>.yml.
    own = HERE / f"followups_{name}.yml"
    followups_file = own if own.exists() else FOLLOWUPS_FILE
    if args.only == "questions":
        block = eval_questions(cfg, args.profile, model, args.file, args.rewrite)
        if block is None:
            raise SystemExit(f"no {(args.file or QUESTIONS_FILE).relative_to(ROOT) if not args.file else args.file}")
        res["questions"] = block
    if args.only == "followups":
        block = eval_questions(cfg, args.profile, model, args.file or followups_file, args.rewrite)
        if block is None:
            raise SystemExit(f"no {followups_file.relative_to(ROOT)}")
        res["followups"] = block
    if args.only in (None, "merges"):
        res["merges"] = eval_merges(profile["url"], model, profile, finder)
    if args.only in (None, "articles"):
        res["articles"] = eval_articles(model, args.profile, profile, cfg, skip_merge=args.skip_merge)
        if args.only is None:
            questions = lambda c: eval_questions(c, args.profile, model)  # noqa: E731
            followups = lambda c: eval_questions(c, args.profile, model, followups_file)  # noqa: E731
            for key, fn in (("links", eval_links), ("questions", questions),
                            ("followups", followups), ("keep", eval_keep)):
                block = fn(cfg)
                if block is not None:
                    res[key] = block
    RESULTS_DIR.mkdir(exist_ok=True)
    out = RESULTS_DIR / f"{res['at'].replace(':', '')}-{model.replace(':', '_').replace('/', '_')}.json"
    out.write_text(json.dumps(res, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    report(res)
    print(f"\nsaved {out.relative_to(ROOT) if out.is_relative_to(ROOT) else out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
