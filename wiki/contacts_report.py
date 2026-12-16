"""Markdown report of the saved articles that mention contacts.

    python contacts_report.py              today's articles (IST)
    python contacts_report.py 2026-12-08   one day
    python contacts_report.py --all        every saved article

Writes <output_dir>/articles_with_contacts_<day or all>.md: a contents list,
then per article its details, a contacts table and the article text.
Contacts are found again with the current rules in crawler/contacts.py, so
the report is up to date even for articles saved before a rule changed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crawler import contacts  # noqa: E402
from crawler.save import IST  # noqa: E402

LABEL = {"scam_reported": "Scam reported", "official": "Official", "private": "Private"}
ORDER = {"scam_reported": 0, "official": 1, "private": 2}


def output_dir() -> Path:
    """output_dir from config/settings.yml, read without a YAML library."""
    text = (ROOT / "config" / "settings.yml").read_text(encoding="utf-8")
    m = re.search(r'^output_dir:\s*["\']?([^"\'\n#]+)', text, re.M)
    out = Path(m.group(1).strip() if m else "./wiki_inbox")
    return out if out.is_absolute() else ROOT / out


def field(front: str, key: str) -> str:
    m = re.search(rf"^{key}: (.+)$", front, re.M)
    if not m:
        return ""
    v = m.group(1).strip()
    if len(v) > 1 and v[0] == v[-1] and v[0] in "'\"":
        v = v[1:-1].replace("''", "'") if v[0] == "'" else v[1:-1]
    return v


def cell(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "/")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("day", nargs="?", default=dt.datetime.now(IST).date().isoformat(),
                    help="YYYY-MM-DD (default today in IST)")
    ap.add_argument("--all", action="store_true", help="every saved article")
    ap.add_argument("--output-dir", type=Path, help="override output_dir from settings.yml")
    args = ap.parse_args()

    base = args.output_dir or output_dir()
    raw_root = base / "raw"
    if not raw_root.exists():
        print(f"no articles in {raw_root}")
        return 1
    if args.all:
        paths, tag = sorted(raw_root.rglob("*.md")), "all"
    else:
        try:
            dt.date.fromisoformat(args.day)
        except ValueError:
            print(f"invalid date {args.day!r}; expected YYYY-MM-DD")
            return 2
        y, m, d = args.day.split("-")
        day_dirs = [p for p in [raw_root / y / m / d, *raw_root.glob(f"*/{y}/{m}/{d}")] if p.is_dir()]
        if not day_dirs:
            print(f"no articles for {args.day} in {raw_root}")
            return 1
        paths = sorted({p for folder in day_dirs for p in folder.rglob("*.md")})
        tag = args.day

    items = []
    for p in paths:
        text = p.read_text(encoding="utf-8")
        m = re.match(r"---\r?\n(.*?)\r?\n---\r?\n(.*)", text, re.S)
        if not m:
            continue
        front, body = m.group(1), m.group(2).strip()
        found = contacts.extract(body, field(front, "source_domain"))
        if not found:
            continue
        items.append({"file": p.relative_to(base).as_posix(), "title": field(front, "title") or p.stem,
                      "source": field(front, "source"), "url": field(front, "url"),
                      "published": field(front, "published")[:16].replace("T", " "),
                      "status": field(front, "status"), "contacts": found,
                      "body": re.sub(r"^# .*\n+", "", body, count=1)})
    items.sort(key=lambda i: i["published"], reverse=True)

    total = sum(len(i["contacts"]) for i in items)
    by_cat = {k: sum(1 for i in items for c in i["contacts"] if c["category"] == k) for k in LABEL}
    out = [f"# Articles with contacts: {tag}", "",
           f"{len(items)} articles mention contacts: {total} in total "
           f"({by_cat['official']} official, {by_cat['scam_reported']} scam reported, "
           f"{by_cat['private']} private). Newest first.", "",
           "Scam identifiers are what the press reported, not verified.", "", "## Contents", ""]
    out += [f"{n}. [{i['title']}](#article-{n}) ({len(i['contacts'])})" for n, i in enumerate(items, 1)]
    for n, i in enumerate(items, 1):
        out += ["", "---", "", f'<a id="article-{n}"></a>', f"## {n}. {i['title']}", "",
                f"**Source:** {i['source']} · **Published:** {i['published']} · **Text:** {i['status']}  ",
                f"**Link:** {i['url']}  ", f"**File:** `{i['file']}`", "",
                "| Category | Type | Contact | Where it appears |", "|---|---|---|---|"]
        for c in sorted(i["contacts"], key=lambda c: ORDER.get(c["category"], 3)):
            out.append(f"| {LABEL.get(c['category'], c['category'])} | {c['type']} | `{cell(c['value'])}` | "
                       f"{cell(c.get('context', '')) or '_not kept_'} |")
        out += ["", "### Article text", "", i["body"]]
    dest = base / f"articles_with_contacts_{tag}.md"
    dest.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"{dest}: {len(items)} articles, {total} contacts "
          f"({by_cat['official']} official, {by_cat['scam_reported']} scam, {by_cat['private']} private)")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    sys.exit(main())
