"""Measure how well the local model builds the wiki, against answers checked by hand.

    python eval/eval_wiki.py                 # both tests, the profile's model
    python eval/eval_wiki.py --model gemma4:e4b --only merges
    python eval/eval_wiki.py seed            # pick ~100 articles for the article test

Two tests, each with its own answer file in eval/:

  merge_pairs.yml   topic pairs with `same: true/false` (null = unsure, not scored).
                    The duplicate check is asked about each pair, exactly as a wiki
                    update asks, and its merges are scored:
                    precision = right merges / merges, recall = right merges / real duplicates.
                    Precision matters most: a wrong merge hides articles.

  articles.yml      articles with the right flags and a `group` per story; the
                    article files are copied to eval/articles/ (not in git). Only
                    entries with `checked: true` are scored, so `seed` can fill the
                    file with the model's current answers for you to correct.
                    The articles are summarised in a temporary wiki and scored:
                    accuracy per flag, and whether articles of one story share a topic
                    and articles of different stories don't (pair precision / recall).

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

import wiki_update  # noqa: E402
from crawler import config as config_mod  # noqa: E402
from entrystore import EntryStore  # noqa: E402

PAIRS_FILE = HERE / "merge_pairs.yml"
ARTICLES_FILE = HERE / "articles.yml"
ARTICLE_DIR = HERE / "articles"
RESULTS_DIR = HERE / "results"
FLAGS = ("npci_relevant", "is_scam", "is_law", "law_status", "impact_type", "size", "horizon")


def ratio(a: int, b: int) -> float | None:
    return round(a / b, 3) if b else None


def pct(x) -> str:
    return "  n/a" if x is None else f"{x:5.0%}"


# ---------- merges ----------
def eval_merges(url: str, model: str, profile: dict) -> dict:
    pairs = yaml.safe_load(PAIRS_FILE.read_text(encoding="utf-8")) or []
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
    for start in range(0, len(topics), 8):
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
        return {"merges": len(merged), "right": len(merged & real),
                "precision": ratio(len(merged & real), len(merged)), "recall": ratio(len(merged & real), len(real))}

    return {"pairs": len(scored), "duplicates": len(real), "failed_batches": errors,
            "model": score(said), "after_check": score(kept),
            "wrong_merges": sorted(f"{a} -> {b}" for a, b in kept & wrong),
            "missed": sorted(f"{a} -> {b}" for a, b in real - kept),
            "stopped_by_check": sorted(f"{a} -> {b}" for a, b in (said - kept) & (real | wrong))}


# ---------- articles ----------
def eval_articles(model: str, profile_name: str | None) -> dict:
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
    fields = {}
    for f in FLAGS:
        rows = [(a[f], got[a["raw"]].get(f)) for a in done if a.get(f) is not None]
        fields[f] = {"n": len(rows), "accuracy": ratio(sum(x == y for x, y in rows), len(rows)),
                     "wrong": [a["raw"] for a in done if a.get(f) is not None and got[a["raw"]].get(f) != a[f]]}
    same_topic = same_group = both = 0
    for a, b in combinations([a for a in done if a.get("group")], 2):
        t = got[a["raw"]]["topic"] == got[b["raw"]]["topic"]
        g = a["group"] == b["group"]
        same_topic += t
        same_group += g
        both += t and g
    return {"articles": len(gold), "summarised": len(done), "failed": len(gold) - len(done),
            "seconds_per_article": round(secs / max(len(done), 1), 1), "flags": fields,
            "topics": {"pair_precision": ratio(both, same_topic), "pair_recall": ratio(both, same_group),
                       "topics_used": len({got[a["raw"]]["topic"] for a in done}),
                       "stories": len({a["group"] for a in done if a.get("group")})}}


# ---------- seeding the article set ----------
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
        rows.append({"raw": r, "title": e["title"], "checked": False, "group": e["topic"],
                     **{f: e.get(f) for f in FLAGS}})
    head = ("# Answers for the article test. These are the model's answers at seeding time:\n"
            "# correct each entry, then set `checked: true`. Only checked entries are scored.\n"
            "# group: articles about the same story share a group name (any text).\n"
            "# A field set to null is not scored.\n")
    ARTICLES_FILE.write_text(head + yaml.safe_dump(rows, allow_unicode=True, sort_keys=False, width=200),
                             encoding="utf-8")
    print(f"{len(rows)} articles copied to {ARTICLE_DIR} and listed in {ARTICLES_FILE}")


# ---------- report ----------
def report(res: dict) -> None:
    print(f"\n== {res['model']} ({res['at']})")
    m = res.get("merges")
    if m:
        print(f"merges: {m['pairs']} labelled pairs, {m['duplicates']} real duplicates"
              + (f", {m['failed_batches']} batches failed" if m["failed_batches"] else ""))
        for k, label in (("model", "model alone"), ("after_check", "after the subject check")):
            s = m[k]
            print(f"  {label:24} {s['merges']:3} merges  precision {pct(s['precision'])}  recall {pct(s['recall'])}")
        for k in ("wrong_merges", "missed", "stopped_by_check"):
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
            if s["n"]:
                print(f"  {f:14} {pct(s['accuracy'])} of {s['n']}")
        t = a["topics"]
        print(f"  topics: {t['topics_used']} used for {t['stories']} stories; same-story pairs "
              f"precision {pct(t['pair_precision'])}, recall {pct(t['pair_recall'])}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", nargs="?", default="run", choices=("run", "seed"))
    ap.add_argument("--only", choices=("merges", "articles"))
    ap.add_argument("--profile")
    ap.add_argument("--model")
    ap.add_argument("-n", type=int, default=100, help="articles to pick with `seed`")
    args = ap.parse_args(argv)
    cfg = config_mod.load(ROOT)
    if args.command == "seed":
        seed(cfg.path("output_dir"), args.n)
        return 0
    name, profile = wiki_update.load_profile(cfg.settings, args.profile)
    model = args.model or profile["model"]
    res = {"model": model, "profile": name, "at": dt.datetime.now().isoformat(timespec="seconds")}
    if args.only != "articles":
        res["merges"] = eval_merges(profile["url"], model, profile)
    if args.only != "merges":
        res["articles"] = eval_articles(model, args.profile)
    RESULTS_DIR.mkdir(exist_ok=True)
    out = RESULTS_DIR / f"{res['at'].replace(':', '')}-{model.replace(':', '_').replace('/', '_')}.json"
    out.write_text(json.dumps(res, indent=1, ensure_ascii=False), encoding="utf-8")
    report(res)
    print(f"\nsaved {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
