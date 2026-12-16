"""Check the article answers by hand, in Excel, then put them back into articles.yml.

    python eval/labels.py export              # eval/labels.xlsx from eval/articles.yml
    python eval/labels.py export --add 50     # ... plus 50 more NPCI-heavy articles from the archive
    python eval/labels.py import              # labels.xlsx -> eval/articles.yml

Reviewed rows stay reviewed: after an import you can delete labels.xlsx and
export again (say, with --add) and they come back marked yes.

The sheet starts with the model's answers in the yellow columns. Correct what
is wrong, then set Reviewed to "yes". Only rows marked "yes" are scored by
eval_wiki.py (`checked: true`); every other row is `checked: false`.
Story group: articles about the same event share a group name (any text).

Needs openpyxl (pip install openpyxl).
"""
from __future__ import annotations

import argparse
import random
import shutil
import sqlite3
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from wiki import newsindex  # noqa: E402
from crawler import config as config_mod  # noqa: E402
from wiki.entrystore import EntryStore  # noqa: E402

ARTICLES_FILE = HERE / "articles.yml"
ARTICLE_DIR = HERE / "articles"
SHEET_FILE = HERE / "labels.xlsx"

YES_NO = ["true", "false"]
CHOICES = {
    "npci_relevant": YES_NO,
    "is_scam": YES_NO,
    "is_law": YES_NO,
    "law_status": ["proposed", "passed", "in force", "struck down", "not applicable"],
    "impact_type": ["opportunity", "risk", "neutral-watch"],
    "size": ["high", "medium", "low"],
    "horizon": ["now", "months", "long term"],
}
# (header, field, width); fields starting with "_" are shown, not imported.
COLUMNS = [
    ("#", "_n", 5),
    ("Reviewed", "_reviewed", 10),
    ("Title (opens the article)", "_title", 46),
    ("Source", "_source", 16),
    ("Date", "_date", 11),
    ("Model's summary", "_summary", 60),
    ("Story group", "group", 24),
    ("NPCI relevant", "npci_relevant", 11),
    ("Scam", "is_scam", 9),
    ("Law", "is_law", 9),
    ("Law status", "law_status", 14),
    ("Impact for NPCI", "impact_type", 14),
    ("Size", "size", 10),
    ("Horizon", "horizon", 12),
    ("Notes", "notes", 30),
    ("raw (do not edit)", "raw", 40),
]
GUIDE = [
    ("How to use this sheet", ""),
    ("1", "Read the title and summary; click the title to open the article when unsure."),
    ("2", "Correct the yellow cells that are wrong. They start with the model's answers, so check each one, not just the ones that look odd."),
    ("3", "Set Reviewed to yes when the whole row is right. Only rows marked yes are scored."),
    ("4", "Save, then run:  python eval\\labels.py import"),
    ("", ""),
    ("Story group", "Articles about the same event share one group name (any text, e.g. SpiceJet BSE suspension). A different event about the same company gets a different group."),
    ("NPCI relevant", "true only if the story could affect NPCI's business (UPI, RuPay, FASTag/NETC, IMPS, NACH, AePS, Bharat Connect, its member banks and apps), whether or not it names NPCI."),
    ("Scam", "true for a scam or fraud pattern, or enforcement against one."),
    ("Law", "true for a new or amended law, a government or regulator rule, a court ruling or major financial-crime enforcement. Not NPCI's own circulars, routine arrests, speeches, market moves or company news."),
    ("Law status", "in force = the article says it is already binding; passed = agreed or approved but applies from a later date; proposed = bill, draft or consultation; struck down = overturned by a court; not applicable when Law is false."),
    ("Impact for NPCI", "opportunity = could grow use, reach, revenue or trust in an NPCI product; risk = could harm them (fraud, outages, competition, limits, penalties, costly obligations); neutral-watch = unclear, two-sided, or NPCI's own routine changes."),
    ("Size", "The effect on NPCI's business; low whenever NPCI relevant is no. high = changes the rules, limits, pricing or market structure of UPI, RuPay, FASTag or IMPS across the country; medium = many users or members of one NPCI product, or a whole payments segment; low = one company, one case or one city with no wider effect."),
    ("Horizon", "When the effect on NPCI arrives, not when the news came out. now = already happening or starts within a month; months = within a year; long term = later than a year."),
]


def _load_rows() -> list[dict]:
    return yaml.safe_load(ARTICLES_FILE.read_text(encoding="utf-8")) or []


def _save_rows(rows: list[dict]) -> None:
    head = ARTICLES_FILE.read_text(encoding="utf-8").split("\n- raw:", 1)[0].rstrip() + "\n"
    if not head.lstrip().startswith("#"):
        head = ""
    ARTICLES_FILE.write_text(head + yaml.safe_dump(rows, allow_unicode=True, sort_keys=False, width=200),
                             encoding="utf-8")


def _story_names(base: Path) -> dict[str, str]:
    """raw -> the news index's story title, a better first guess for the story group than the topic."""
    db = base / "news_index.db"
    if not db.exists():
        return {}
    con = sqlite3.connect(db)
    try:
        return {raw: title for raw, title in con.execute(
            "SELECT a.raw, s.title FROM articles a JOIN stories s ON s.id = a.story_id")}
    except sqlite3.Error:
        return {}
    finally:
        con.close()


def _npci_by_keywords(meta: dict) -> bool:
    return bool(meta.get("npci_business_lines") or meta.get("npci_entities"))


def add_npci_articles(rows: list[dict], base: Path, n: int, seed: int = 0) -> int:
    """About n more articles that matter for NPCI: half the model calls NPCI-relevant,
    half that only the crawler's NPCI keywords flag (to catch what the model misses)."""
    store = EntryStore(base / "wiki_entries.db")
    entries = {r: e for r, e in store.all().items() if (base / r).exists()}
    store.close()
    have = {r["raw"] for r in rows}
    rng = random.Random(seed)
    pool = sorted(r for r in entries if r not in have)
    rng.shuffle(pool)
    by_model = [r for r in pool if entries[r].get("npci_relevant")]
    by_keyword = [r for r in pool if not entries[r].get("npci_relevant")
                  and _npci_by_keywords(newsindex.read_article(base / r)[0])]
    picked = by_model[: n // 2]
    picked += by_keyword[: n - len(picked)]
    picked += [r for r in by_model if r not in picked][: n - len(picked)]
    for raw in picked:
        e = entries[raw]
        dest = ARTICLE_DIR / raw
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(base / raw, dest)
        row = {"raw": raw, "title": e.get("title"), "checked": False, "group": e.get("topic")}
        row.update({f: e.get(f) for f in CHOICES})
        if e.get("summary"):
            row["summary"] = e["summary"]
        rows.append(row)
    return len(picked)


def export(add: int = 0) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    cfg = config_mod.load(ROOT)
    base = cfg.path("output_dir")
    rows = _load_rows()
    if add:
        print(f"{add_npci_articles(rows, base, add)} NPCI-heavy articles added from {base}")
    # Nothing counts as checked until it is reviewed in this sheet (earlier
    # `checked: true` rows were never corrected, so they start over once).
    for r in rows:
        if not r.get("reviewed"):
            r["checked"] = False
    _save_rows(rows)
    stories = _story_names(base)
    entries = {}
    if (base / "wiki_entries.db").exists():
        store = EntryStore(base / "wiki_entries.db")
        entries = store.all()
        store.close()

    wb = Workbook()
    ws = wb.active
    ws.title = "Labels"
    font = Font(name="Arial", size=10)
    bold = Font(name="Arial", size=10, bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="1F3864")
    edit_fill = PatternFill("solid", fgColor="FFF2CC")
    grey = Font(name="Arial", size=9, color="808080")
    for c, (header, _, width) in enumerate(COLUMNS, 1):
        cell = ws.cell(row=1, column=c, value=header)
        cell.font, cell.fill = bold, head_fill
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        ws.column_dimensions[cell.column_letter].width = width
    ws.row_dimensions[1].height = 30
    ws.freeze_panes = "D2"

    for i, r in enumerate(rows, 2):
        e = entries.get(r["raw"], {})
        values = {
            "_n": i - 1,
            "_reviewed": "yes" if r.get("reviewed") else "",
            "_title": r.get("title") or e.get("title") or Path(r["raw"]).stem,
            "_source": e.get("source", ""),
            "_date": e.get("date", ""),
            "_summary": r.get("summary") or e.get("summary", ""),
            "group": r.get("group") if r.get("reviewed") or r.get("group") not in (None, e.get("topic")) else
            (stories.get(r["raw"]) or r.get("group") or e.get("topic") or ""),
            "notes": r.get("notes", ""),
            "raw": r["raw"],
        }
        for f in CHOICES:
            v = r.get(f)
            values[f] = "" if v is None else (str(v).lower() if isinstance(v, bool) else v)
        for c, (_, field, _) in enumerate(COLUMNS, 1):
            cell = ws.cell(row=i, column=c, value=values.get(field, ""))
            cell.font = font
            cell.alignment = Alignment(wrap_text=field in ("_title", "_summary", "group", "notes"), vertical="top")
            if field in CHOICES or field in ("group", "_reviewed", "notes"):
                cell.fill = edit_fill
            if field == "raw":
                cell.font = grey
            if field == "_title":
                cell.hyperlink = f"articles/{r['raw']}"
                cell.font = Font(name="Arial", size=10, color="0563C1", underline="single")
        ws.row_dimensions[i].height = 60

    last = len(rows) + 1
    for c, (_, field, _) in enumerate(COLUMNS, 1):
        options = ["yes"] if field == "_reviewed" else CHOICES.get(field)
        if options:
            dv = DataValidation(type="list", formula1='"' + ",".join(options) + '"', allow_blank=True)
            dv.error, dv.errorTitle = "Pick one of the listed values.", "Not a listed value"
            ws.add_data_validation(dv)
            letter = ws.cell(row=1, column=c).column_letter
            dv.add(f"{letter}2:{letter}{last}")
    ws.auto_filter.ref = f"A1:{ws.cell(row=1, column=len(COLUMNS)).column_letter}{last}"

    g = wb.create_sheet("Guide")
    g.column_dimensions["A"].width = 18
    g.column_dimensions["B"].width = 110
    for i, (a, b) in enumerate(GUIDE, 1):
        g.cell(row=i, column=1, value=a).font = Font(name="Arial", size=10, bold=True)
        cell = g.cell(row=i, column=2, value=b)
        cell.font, cell.alignment = font, Alignment(wrap_text=True, vertical="top")
    g.cell(row=len(GUIDE) + 2, column=1, value="Yellow cells").font = Font(name="Arial", size=10, bold=True)
    g.cell(row=len(GUIDE) + 2, column=2, value="are the ones to check and edit; the rest is for reading.").font = font
    g.cell(row=len(GUIDE) + 2, column=1).fill = edit_fill
    wb.save(SHEET_FILE)
    print(f"{len(rows)} articles in {SHEET_FILE}; all rows are unchecked until marked Reviewed = yes")


def _value(field: str, v):
    if v in (None, ""):
        return None
    v = str(v).strip()
    if field in ("npci_relevant", "is_scam", "is_law"):
        if v.lower() not in ("true", "false"):
            raise ValueError(f"{field} must be true or false, not {v!r}")
        return v.lower() == "true"
    if field in CHOICES and v not in CHOICES[field]:
        raise ValueError(f"{field} must be one of {CHOICES[field]}, not {v!r}")
    return v


def import_sheet() -> int:
    from openpyxl import load_workbook

    ws = load_workbook(SHEET_FILE, data_only=True)["Labels"]
    fields = [f for _, f, _ in COLUMNS]
    rows = {r["raw"]: r for r in _load_rows()}
    reviewed = problems = 0
    for n, line in enumerate(ws.iter_rows(min_row=2, values_only=True), 2):
        got = dict(zip(fields, line))
        raw = got.get("raw")
        if not raw or raw not in rows:
            continue
        row = rows[raw]
        ok = str(got.get("_reviewed") or "").strip().lower() == "yes"
        try:
            values = {f: _value(f, got.get(f)) for f in CHOICES}
        except ValueError as ex:
            print(f"row {n}: {ex}; left unchecked")
            problems += 1
            ok = False
            values = {}
        if values:
            if values.get("is_law") is False:
                values["law_status"] = "not applicable"
            row.update(values)
        if got.get("group"):
            row["group"] = str(got["group"]).strip()
        if got.get("notes"):
            row["notes"] = str(got["notes"]).strip()
        row["checked"] = row["reviewed"] = ok
        reviewed += ok
    _save_rows(list(rows.values()))
    print(f"{reviewed} of {len(rows)} articles reviewed and scored; {problems} rows with problems")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=("export", "import"))
    ap.add_argument("--add", type=int, default=0, help="with export: add this many NPCI-heavy articles")
    args = ap.parse_args(argv)
    if args.command == "export":
        if SHEET_FILE.exists():
            print(f"{SHEET_FILE} exists: run import first (your reviews are kept), then delete it and export again")
            return 1
        export(args.add)
        return 0
    return import_sheet()


if __name__ == "__main__":
    sys.exit(main())
