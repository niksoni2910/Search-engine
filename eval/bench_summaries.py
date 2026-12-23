"""Run the wiki's article-summary prompt on a fixed sample through one backend; writes nothing to the wiki.

    python eval/bench_summaries.py LABEL ollama|openai URL MODEL N OUT.json

Example: python eval/bench_summaries.py tf9b openai http://localhost:8090 Qwen3.5-9B-MLX-4bit 20 out.json
The N articles are spread evenly over wiki_entries.db, the same for every model; each is compared with the
stored entry (topic, summary, NPCI flag). The prompt is the production one with an empty topic list and the
article cut at 12,000 characters.
"""
import json, sqlite3, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent; sys.path.insert(0, str(ROOT))
from wiki import backend, guardrails            # noqa: E402
import wiki.update as U                         # noqa: E402
from wiki.newsindex import read_article          # noqa: E402

label, kind, url, model, n = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5])
backend.use(kind)
db = sqlite3.connect(ROOT / "wiki_inbox" / "wiki_entries.db")
ents = {json.loads(d)["raw"]: json.loads(d) for (d,) in db.execute("SELECT data FROM entries")}
raws = sorted(ents)
sample = raws[len(raws) // (2 * n)::len(raws) // n][:n]      # evenly spread, same for every model
system = f"{U.PROMPT_FILE.read_text(encoding='utf-8')}\n{guardrails.DATA_RULE}\nSchema:\n{json.dumps(U.SCHEMA)}"
out, t0 = [], time.time()
for i, rel in enumerate(sample, 1):
    meta, body = read_article(ROOT / "wiki_inbox" / rel)
    hints = {k: meta.get(k) for k in ("title", "source", "status", "npci_business_lines", "impact_areas")}
    text = body[:12000]
    user = (f"Existing topics: []\n\nArticle details (keyword hints, may be wrong): {json.dumps(hints, default=str)}\n\n"
            f"<article>\n{guardrails.defuse_article(text)}\n</article>")
    s = time.time()
    try:
        r = U.ask_model(url, model, 16384, system, user, False)
        err = ""
    except Exception as ex:
        r, err = {}, f"{type(ex).__name__}: {str(ex)[:150]}"
    sec = round(time.time() - s, 1)
    ref = ents[rel]
    out.append({"raw": rel, "title": meta.get("title"), "sec": sec, "err": err, "topic": r.get("topic"),
                "summary": r.get("summary"), "npci": r.get("npci_relevant"),
                "ref_topic": ref.get("topic"), "ref_summary": ref.get("summary"), "ref_npci": ref.get("npci_relevant")})
    print(f"[{i}/{n}] {sec:5.1f}s  {str(r.get('topic'))[:34]:34} | ref: {str(ref.get('topic'))[:30]} {err}", flush=True)
Path(f"{sys.argv[6]}").write_text(json.dumps(out, indent=1, ensure_ascii=False))
print(f"total {time.time()-t0:.0f}s, mean {sum(o['sec'] for o in out)/len(out):.1f}s, errors {sum(1 for o in out if o['err'])}")
