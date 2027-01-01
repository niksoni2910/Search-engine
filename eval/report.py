"""Builds eval/results.html from the saved runs in eval/results/*.json.

    python eval/report.py                 # latest run of each test -> eval/results.html
    python eval/report.py --out page.html

Nothing is scored here: it only reads what eval_wiki.py saved. Run it again after a new eval run."""
from __future__ import annotations

import argparse
import html
import json
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
TYPOS_FILE = HERE / "typos.yml"

STYLE = """
:root{--ink:#1c1915;--muted:#5c564e;--line:#e4ddd2;--paper:#f7f4ee;--card:#fffdf9;--good:#1f6b45;--good-bg:#e7f3ec;
--warn:#8a5a12;--warn-bg:#f8efd8;--miss:#8d341f;--miss-bg:#f8ebe6;--track:#ece6dc}
@media (prefers-color-scheme:dark){:root{--ink:#ece8e1;--muted:#a29b90;--line:#35302a;--paper:#151311;--card:#1d1a17;
--good:#6fcf9a;--good-bg:#18281f;--warn:#e3b95f;--warn-bg:#2b2412;--miss:#f0937e;--miss-bg:#2e1b16;--track:#2a2621}}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.5 "Segoe UI",Georgia,sans-serif}
main{max-width:960px;margin:0 auto;padding:40px 20px 64px}h1{font-size:32px;line-height:1.15;margin:0 0 8px}
h2{font-size:20px;margin:0 0 4px}section{margin-top:34px}.sub{color:var(--muted);margin:0 0 12px;font-size:14px}
.meta{color:var(--muted);font-size:14px}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.score{padding:12px;border-radius:10px;background:var(--good-bg)}.score.warn{background:var(--warn-bg)}
.score .l{font-size:12px;letter-spacing:.04em;text-transform:uppercase;color:var(--muted)}
.score .v{font-size:28px;font-weight:650}.score .d{font-size:13px;color:var(--muted)}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin-top:12px;overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:14px}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-weight:600;color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.04em}td.n,th.n{text-align:right;white-space:nowrap}
.bar{display:inline-block;width:90px;height:8px;background:var(--track);border-radius:4px;vertical-align:middle;margin-left:8px}
.bar i{display:block;height:100%;border-radius:4px;background:var(--good)}.bar.warn i{background:var(--warn)}.bar.miss i{background:var(--miss)}
.miss{color:var(--miss)}.good{color:var(--good)}small{color:var(--muted)}
"""


def pct(x) -> str:
    return "-" if x is None else f"{round(x * 100)}%"


def esc(x) -> str:
    return html.escape(str(x))


def bar(x, low: float = 0.6, mid: float = 0.85) -> str:
    if x is None:
        return ""
    cls = "miss" if x < low else "warn" if x < mid else ""
    return f'<span class="bar {cls}"><i style="width:{round(x * 100)}%"></i></span>'


def card(label: str, value, detail: str = "", x: float | None = None, low: float = 0.6, mid: float = 0.85) -> str:
    warn = " warn" if x is not None and x < mid else ""
    return (f'<div class="score{warn}"><div class="l">{esc(label)}</div><div class="v">{esc(value)}</div>'
            f'<div class="d">{esc(detail)}</div></div>')


def load_runs(folder: Path = RESULTS) -> list[dict]:
    """Every saved run as {at, model, profile, key, block}; a file holds one block per test."""
    runs = []
    for path in sorted(folder.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        for key, block in data.items():
            if isinstance(block, dict) and isinstance(block.get("questions"), list):
                runs.append({"at": data.get("at") or path.stem, "model": data.get("model", ""),
                             "profile": data.get("profile", ""), "key": key, "block": block, "file": path.name})
    return runs


def typo_texts(path: Path = TYPOS_FILE) -> tuple[set[str], set[str]]:
    """(the misspelt questions, the same questions typed correctly), from eval/typos.yml."""
    try:
        rows = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    except (OSError, yaml.YAMLError):
        return set(), set()
    return ({r["question"] for r in rows if r.get("question")}, {r["original"] for r in rows if r.get("original")})


def classify(run: dict, typos: set[str], typed_ok: set[str]) -> str:
    """Which test a run is: questions, followups, typos, typed (the typo set typed correctly), not_found, answers."""
    key, qs = run["key"], run["block"]["questions"]
    first = qs[0].get("question") if qs else None
    # the typo set is its own file; its typed-correctly twin shares questions with the main set, so size tells them apart
    if key == "questions" and typos and first in typos and len(qs) == len(typos):
        return "typos"
    if key == "questions" and typed_ok and first in typed_ok and len(qs) == len(typed_ok):
        return "typed"
    return key


def latest(runs: list[dict], kind: str, typos: set[str], typed_ok: set[str], **where) -> dict | None:
    """The newest run of a test, optionally with the same number of questions (`n=`)."""
    found = [r for r in runs if classify(r, typos, typed_ok) == kind
             and all(r["block"].get(k) == v for k, v in where.items())]
    return max(found, key=lambda r: r["at"]) if found else None


def retrieval_section(title: str, blurb: str, run: dict | None) -> str:
    if not run:
        return ""
    b = run["block"]
    weak = sorted((q for q in b["questions"] if q.get("hit", 0) < q.get("gold", 0)), key=lambda q: q["recall"])
    rows = "".join(f'<tr><td class="n">{q["hit"]}/{q["gold"]}</td><td>{esc(q["question"])}</td></tr>' for q in weak[:12])
    table = (f'<div class="card"><table><tr><th class="n">found</th><th>question with a missed article</th></tr>{rows}</table></div>'
             if rows else '<p class="sub">Every gold article was found.</p>')
    return (f'<section><h2>{esc(title)}</h2><p class="sub">{esc(blurb)} {b["n"]} questions, run {esc(run["at"][:16])}.</p>'
            f'<div class="cards">{card("recall@k", pct(b["recall_at_k"]), "gold articles in the 8 read", b["recall_at_k"])}'
            f'{card("any gold article", pct(b["any_hit"]), "at least one found", b["any_hit"])}</div>{table}</section>')


def typos_section(typos_run: dict | None, typed_run: dict | None) -> str:
    if not typos_run:
        return ""
    t = typos_run["block"]
    c = typed_run["block"] if typed_run else None
    miss = [q for q in t["questions"] if not q.get("any_hit")]
    rows = "".join(f'<tr><td>{esc(q["question"])}</td></tr>' for q in miss)
    table = (f'<div class="card"><table><tr><th>questions where no gold article was found</th></tr>{rows}</table></div>' if rows else "")
    cards = (card("with typos", pct(t["recall_at_k"]), f'any article {pct(t["any_hit"])}', t["recall_at_k"])
             + (card("typed correctly", pct(c["recall_at_k"]), f'any article {pct(c["any_hit"])}', c["recall_at_k"]) if c else ""))
    return (f'<section><h2>Typing mistakes</h2><p class="sub">The same {t["n"]} questions, misspelt and typed correctly. '
            f'There is no spelling fix (by design), so a misspelt name can find nothing.</p><div class="cards">{cards}</div>{table}</section>')


def not_found_section(run: dict | None) -> str:
    if not run:
        return ""
    b = run["block"]
    kinds = {k: v for k, v in b["by_kind"].items() if k != "answerable"}
    rows = "".join(f'<tr><td>{esc(k)}</td><td class="n">{v["stopped"]}/{v["n"]}</td>'
                   f'<td>{bar(v["stopped"] / v["n"] if v["n"] else None)}</td></tr>' for k, v in kinds.items())
    ans = b["by_kind"].get("answerable")
    p = b.get("prompts") or {}
    prompts = (f'<p class="sub">When it stops it asks instead of a bare "Not found" in {p["asked"]} cases '
               f'(detail {p.get("detail", 0)}, confirm {p.get("confirm", 0)}, choice {p.get("choice", 0)}).</p>') if p else ""
    return (f'<section><h2>Questions the archive cannot answer</h2><p class="sub">{b["n"]} unanswerable questions in seven kinds, plus '
            f'{ans["n"] if ans else 0} answerable ones as controls. Run {esc(run["at"][:16])}.</p>'
            f'<div class="cards">{card("stopped", pct(b["caught"]), "of the unanswerable", b["caught"], mid=0.95)}'
            f'{card("false alarms", pct(b["false_alarm"]), "answerable ones stopped", 1 - b["false_alarm"], mid=0.97)}</div>'
            f'<div class="card"><table><tr><th>kind</th><th class="n">stopped</th><th></th></tr>{rows}</table></div>{prompts}</section>')


def answers_section(run: dict | None) -> str:
    if not run:
        return ""
    b = run["block"]
    silent = [q for q in b["questions"] if not q.get("answer")]
    unanswerable = [q for q in b["questions"] if q.get("kind") != "facts" and q.get("answer")]
    declined = sum(bool(q.get("declined")) for q in unanswerable) / len(unanswerable) if unanswerable else None
    missing = [q for q in b["questions"] if q.get("kind") == "facts" and q.get("found", 0) < q.get("facts", 0) and q.get("answer")]
    rows = "".join(f'<tr><td>{esc(", ".join(m.strip() for m in q["missing"]))}</td><td>{esc(q["question"][:110])}</td></tr>' for q in missing)
    table = (f'<div class="card"><table><tr><th>missing</th><th>question</th></tr>{rows}</table></div>' if rows else "")
    note = (f'<p class="sub miss">{len(silent)} question(s) got no reply in this run (a server fault) and are not scored here; '
            f'see the not-found run above for those kinds.</p>') if silent else ""
    cited = f"of {b['cited_sentences']} cited sentences"      # on its own line: Python 3.10 cannot nest these quotes
    return (f'<section><h2>Whole answers</h2><p class="sub">A full answer for each question, not only the articles picked. Run {esc(run["at"][:16])}.</p>'
            f'<div class="cards">{card("facts found", pct(b["facts_found"]), "expected dates, amounts, names", b["facts_found"])}'
            f'{card("every fact", pct(b["all_facts_questions"]), "all facts in the answer", b["all_facts_questions"])}'
            f'{card("citations", pct(b["citations_supported"]), cited, b["citations_supported"], mid=0.95)}'
            f'{card("declined", pct(declined), f"of {len(unanswerable)} unanswerable", declined or 0, mid=0.95)}</div>{note}{table}</section>')


def compare_section(runs: list[dict], typos: set[str], typed_ok: set[str]) -> str:
    """The engines side by side on the current question sets: the latest run of each test for each profile."""
    profiles = sorted({r["profile"] for r in runs if classify(r, typos, typed_ok) == "questions" and r["block"]["n"] >= 30})
    if len(profiles) < 2:
        return ""
    cols = ["questions", "followups", "typos", "typed", "not found stopped", "false alarms", "facts", "every fact", "citations", "declined"]
    rows = ""
    for prof in profiles:
        mine = [r for r in runs if r["profile"] == prof]
        pick = lambda kind: latest(mine, kind, typos, typed_ok)  # noqa: E731
        cells = []
        for kind in ("questions", "followups", "typos", "typed"):
            r = pick(kind)
            cells.append(pct(r["block"]["recall_at_k"]) if r else "-")
        nf, an = pick("not_found"), pick("answers")
        cells += [pct(nf["block"]["caught"]) if nf else "-", pct(nf["block"]["false_alarm"]) if nf else "-"]
        if an:
            b = an["block"]
            ok = [q for q in b["questions"] if q.get("answer")]
            nfq = [q for q in ok if q.get("kind") != "facts"]
            cells += [pct(b["facts_found"]), pct(b["all_facts_questions"]), f'{pct(b["citations_supported"])} of {b["cited_sentences"]}',
                      pct(sum(bool(q.get("declined")) for q in nfq) / len(nfq)) if nfq else "-"]
        else:
            cells += ["-"] * 4
        model = next((r["model"] for r in mine if r["profile"] == prof), "")
        rows += (f'<tr><td>{esc(model)}<br><small>{esc(prof)}</small></td>'
                 + "".join(f'<td class="n">{c}</td>' for c in cells) + "</tr>")
    head = "".join(f'<th class="n">{c}</th>' for c in cols)
    return ('<section><h2>Engines side by side</h2><p class="sub">Latest run of each test on the current question sets '
            '(recall@k for the retrieval columns).</p><div class="card"><table><tr><th>model</th>'
            f'{head}</tr>{rows}</table></div></section>')


def engines_section(runs: list[dict], typos: set[str], typed_ok: set[str]) -> str:
    """Latest run of each model on the original sets (12 questions, 16 follow-ups), so engines can be compared."""
    best: dict[tuple[str, str], dict] = {}
    for r in runs:
        kind = classify(r, typos, typed_ok)
        n = r["block"]["n"]
        if (kind, n) in (("questions", 12), ("followups", 16)):
            cur = best.setdefault((r["profile"], r["model"]), {})
            if kind not in cur or r["at"] > cur[kind]["at"]:
                cur[kind] = r
    if len(best) < 2:
        return ""
    rows = ""
    for (profile, model), got in sorted(best.items(), key=lambda kv: max(v["at"] for v in kv[1].values())):
        cells = ""
        for kind in ("questions", "followups"):
            b = got[kind]["block"] if kind in got else None
            cells += (f'<td class="n">{pct(b["recall_at_k"])}</td><td class="n">{pct(b["any_hit"])}</td>' if b
                      else '<td class="n">-</td><td class="n">-</td>')
        rows += f'<tr><td>{esc(model)}<br><small>{esc(profile)}</small></td>{cells}</tr>'
    return ('<section><h2>Model and engine comparison</h2><p class="sub">Latest run of each setup on the original 12 questions '
            'and 16 follow-ups.</p><div class="card"><table><tr><th>model</th><th class="n">questions recall</th><th class="n">any</th>'
            f'<th class="n">follow-ups recall</th><th class="n">any</th></tr>{rows}</table></div></section>')


def build(runs: list[dict], typos: set[str], typed_ok: set[str], profile: str | None = None) -> str:
    """The page for `profile` (None: every run, newest first), with all engines compared."""
    every = runs
    runs = [r for r in runs if r["profile"] == profile] if profile else runs
    pick = lambda kind, **w: latest(runs, kind, typos, typed_ok, **w)  # noqa: E731
    newest = max(runs, key=lambda r: r["at"]) if runs else None
    who = f'{esc(newest["model"])} on {esc(newest["profile"])}' if newest else "no runs saved"
    body = "".join([
        compare_section(every, typos, typed_ok),
        retrieval_section("Finding the right articles", "Does the model pick the articles a person marked as answering the question?",
                          pick("questions")),
        retrieval_section("Follow-up questions", "Questions about one detail of a story, with the facts checked against the article text.",
                          pick("followups")),
        typos_section(pick("typos"), pick("typed")),
        not_found_section(pick("not_found")),
        answers_section(pick("answers")),
        engines_section(every, typos, typed_ok),
    ])
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>Wiki evaluation results</title><style>{STYLE}</style></head><body><main><header><h1>Wiki evaluation results</h1>'
            f'<p class="meta">Latest runs from eval/results/ for {who}. Built by eval/report.py; run it again after a new eval.</p></header>'
            f'{body}</main></body></html>')


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", default=str(HERE / "results.html"))
    ap.add_argument("--results", default=str(RESULTS), help="folder with the saved run files")
    ap.add_argument("--profile", help="show the runs of this profile in detail (default: the wiki profile in settings.yml; "
                                      "`all`: the newest runs whatever the profile)")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    runs = load_runs(Path(args.results))
    typos, typed_ok = typo_texts()
    profile = args.profile
    if profile is None:
        try:
            profile = yaml.safe_load((HERE.parent / "config" / "settings.yml").read_text(encoding="utf-8"))["wiki"]["profile"]
        except (OSError, KeyError, TypeError, yaml.YAMLError):
            profile = None
    profile = None if profile in (None, "all", "auto") else profile
    Path(args.out).write_text(build(runs, typos, typed_ok, profile), encoding="utf-8")
    print(f"wrote {args.out} from {len(runs)} saved runs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
