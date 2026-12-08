"""Turn newly crawled articles into wiki pages using a local Ollama model.

Run after crawl.py:   python wiki_update.py [--dry-run] [--max-files 40]

Layout under output_dir:  raw/YYYY/MM/DD/*.md  (evidence, never edited)
                          wiki/            (pages built by this script)

The model reads one article at a time and returns a small JSON record.
Records are kept in <output_dir>/.wiki_entries.json and the pages are
rebuilt from them, so a failed article is retried on the next run and a
repeated run never duplicates an entry. Don't edit wiki pages by hand.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import platform
import re
import sys
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from crawler import config as config_mod  # noqa: E402
from crawler import contacts as contacts_mod  # noqa: E402

PROMPT_FILE = ROOT / "prompts" / "local_article.md"
MARKER = "<!-- built by wiki_update.py: edits will be overwritten -->"
SIZE_ORDER = {"high": 0, "medium": 1, "low": 2}


def _choice(*values: str) -> dict:
    return {"type": "string", "enum": list(values)}


SCHEMA = {
    "type": "object",
    "properties": {
        "topic": {"type": "string"},
        "summary": {"type": "string"},
        "npci_relevant": {"type": "boolean"},
        "why": {"type": "string"},
        "impact_type": _choice("opportunity", "risk", "neutral-watch"),
        "size": _choice("high", "medium", "low"),
        "horizon": _choice("now", "months", "long term"),
        "business_lines": {"type": "array", "items": {"type": "string"}},
        "is_law": {"type": "boolean"},
        "law_status": _choice("proposed", "passed", "in force", "struck down", "not applicable"),
        "is_scam": {"type": "boolean"},
    },
}
SCHEMA["required"] = list(SCHEMA["properties"])


# ---------- reading ----------
def read_article(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8")
    m = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
    if not m:
        raise ValueError("no front matter")
    return yaml.safe_load(m.group(1)) or {}, m.group(2).strip()


def load_profile(settings: dict, name: str | None) -> tuple[str, dict]:
    """Hardware settings for the local model, from the `wiki:` block of settings.yml."""
    wiki = settings.get("wiki") or {}
    profiles = wiki.get("profiles") or {}
    name = name or wiki.get("profile") or "auto"
    if name == "auto":
        name = "mac_16gb" if platform.system() == "Darwin" else "rtx_5080"
    if name not in profiles:
        raise SystemExit(f"no wiki profile {name!r} in settings.yml; found: {', '.join(profiles) or 'none'}")
    return name, profiles[name]


def ask_model(url: str, model: str, num_ctx: int, system: str, user: str,
              think: bool | str = False) -> dict:
    res = requests.post(f"{url}/api/chat", timeout=600, json={
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "format": SCHEMA,
        "stream": False,
        "think": think,
        "options": {"temperature": 0.1, "num_ctx": num_ctx, "num_predict": 4000 if think else 800},   # reasoning counts too
    })
    res.raise_for_status()
    return json.loads(res.json()["message"]["content"])


def check(reply: dict) -> dict:
    """Reject replies that don't match the schema, so the article is retried."""
    for key, spec in SCHEMA["properties"].items():
        value = reply.get(key)
        kind = {"string": str, "boolean": bool, "array": list}[spec["type"]]
        if not isinstance(value, kind) or ("enum" in spec and value not in spec["enum"]):
            raise ValueError(f"bad value for {key!r}: {value!r}")
    if not slug(reply["topic"]) or not reply["summary"].strip():
        raise ValueError("empty topic or summary")
    return reply


def make_entry(rel: str, meta: dict, reply: dict, topics: list[str]) -> dict:
    topic = clean(reply["topic"])
    topic = next((t for t in topics if slug(t) == slug(topic)), topic)
    # Facts about the source come from the front matter, never from the model.
    return {
        **{k: reply[k] for k in SCHEMA["properties"]},
        "topic": topic,
        "date": str(meta.get("published") or "-".join(Path(rel).parts[1:-1]))[:10],
        "title": clean(str(meta.get("title") or Path(rel).stem)),
        "source": clean(str(meta.get("source") or "unknown")),
        "url": str(meta.get("url") or ""),
        "raw": rel,
        "partial": meta.get("status") == "partial",
        "global": meta.get("tier") == "global",
        "tier1": meta.get("tier") == "tier1",
        "entities": [str(e) for e in meta.get("npci_entities") or []],
    }


# ---------- writing ----------
def clean(text: str) -> str:
    """One line, safe inside a table cell or link label."""
    return " ".join(str(text).split()).replace("|", "/").replace("[", "(").replace("]", ")")


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:70].strip("-")


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def links(e: dict, up: str = "") -> str:
    """Source link and raw file link; `up` leads from the page back to wiki/."""
    web = f"[{e['source']}]({e['url']})" if e["url"] else e["source"]
    return f"{web}, [raw](<{up}../{e['raw']}>)"


def topic_link(e: dict) -> str:
    return f"[{e['topic']}](topics/{slug(e['topic'])}.md)"


def bullet(e: dict, up: str = "", with_topic: bool = False) -> str:
    note = " (headline only)" if e["partial"] else ""
    topic = f" Topic: {topic_link(e)}." if with_topic else ""
    why = f" *For NPCI:* {clean(e['why'])}" if e["npci_relevant"] and e["why"].strip() else ""
    return (f"- **{e['date']}** {e['title']}{note}: {clean(e['summary'])}{why}{topic} "
            f"({links(e, up)})")


# ---------- contacts ----------
CONTACT_PAGES = (("official", "contacts/official-contacts", "Official contacts",
                  "Helplines, grievance and nodal officers, press and investor contacts "
                  "mentioned in the news."),
                 ("scam_reported", "contacts/scam-identifiers", "Scam identifiers",
                  "Phone numbers, emails, UPI IDs and websites that a news story says were "
                  "used in a scam. Reported by the press, not verified."))


def gather_contacts(base: Path, rels: list[str]) -> tuple[list[dict], int]:
    """Contacts from every article: the crawler's `contacts:` front matter, or
    found in the text for articles saved before contacts were added."""
    rows, private = [], 0
    for rel in rels:
        try:
            meta, body = read_article(base / rel)
        except (ValueError, OSError, yaml.YAMLError):
            continue
        items = meta.get("contacts")
        if items is None:
            items = contacts_mod.extract(body, str(meta.get("source_domain") or ""))
        for c in items or []:
            if c.get("category") == "private":
                private += 1
                continue
            rows.append({**c, "raw": rel, "url": str(meta.get("url") or ""),
                         "source": clean(str(meta.get("source") or "unknown")),
                         "title": clean(str(meta.get("title") or Path(rel).stem)),
                         "date": str(meta.get("published") or "-".join(Path(rel).parts[1:-1]))[:10]})
    return rows, private


def group_contacts(rows: list[dict], category: str) -> list[dict]:
    """One record per identifier, newest sighting first."""
    groups: dict[str, dict] = {}
    for c in sorted((c for c in rows if c["category"] == category),
                    key=lambda c: (c["date"], c["raw"]), reverse=True):
        key = f"{c['type']}:{c['value'].lower()}"
        g = groups.setdefault(key, {"value": c["value"], "type": c["type"], "context": c.get("context", ""),
                                    "first": c["date"], "last": c["date"], "seen": []})
        g["first"] = min(g["first"], c["date"])
        g["seen"].append(c)
    return sorted(groups.values(), key=lambda g: (g["last"], len(g["seen"])), reverse=True)


def contact_files(rows: list[dict], private: int) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    pages, csvs = {}, {}
    for category, path, title, intro in CONTACT_PAGES:
        groups = group_contacts(rows, category)
        table = [intro, "", f"{len(groups)} identifiers. Spreadsheet: [{Path(path).name}.csv](<{Path(path).name}.csv>)", "",
                 "| Identifier | Type | Articles | First seen | Last seen | Latest context | Sources |",
                 "|---|---|---|---|---|---|---|"]
        for g in groups:
            srcs = "; ".join(links(c, "../") for c in g["seen"][:3])
            table.append(f"| `{clean(g['value'])}` | {g['type']} | {len(g['seen'])} | {g['first']} | "
                         f"{g['last']} | {clean(g['context'])} | {srcs} |")
        if category == "scam_reported" and private:
            table += ["", f"_{private} contact details of private individuals were found and masked; "
                          "they are not listed._"]
        pages[f"{path}.md"] = (title, "\n".join(table))
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")  # Windows adds \r itself when saving
        w.writerow(["identifier", "type", "articles", "first_seen", "last_seen", "latest_context", "article_urls"])
        for g in groups:
            w.writerow([g["value"], g["type"], len(g["seen"]), g["first"], g["last"], g["context"],
                        " ".join(dict.fromkeys(c["url"] for c in g["seen"] if c["url"]))])
        csvs[f"{path}.csv"] = buf.getvalue()
    return pages, csvs


def build_pages(entries: list[dict], contact_pages: dict | None = None) -> dict[str, str]:
    newest = sorted(entries, key=lambda e: (e["date"], e["raw"]), reverse=True)
    pages: dict[str, tuple[str, str]] = dict(contact_pages or {})

    topics: dict[str, list[dict]] = {}
    for e in newest:
        topics.setdefault(slug(e["topic"]), []).append(e)
    for key, items in topics.items():
        pages[f"topics/{key}.md"] = (items[0]["topic"], "\n".join(bullet(e, "../") for e in items))

    week = str(dt.date.today() - dt.timedelta(days=7))
    for name, title, is_global in (("this-week.md", "This week in payments", False),
                                   ("this-week-global.md", "This week in global finance", True)):
        items = [e for e in newest if e["global"] == is_global and e["date"] >= week]
        items.sort(key=lambda e: (not (e["npci_relevant"] and e["size"] == "high"), not e["tier1"]))
        pages[name] = (title, "\n".join(bullet(e, with_topic=True) for e in items))

    rows = ["| Date | What happened | Business lines | Type | Size | Horizon | Why | Sources |",
            "|---|---|---|---|---|---|---|---|"]
    for e in sorted((e for e in newest if e["npci_relevant"]),
                    key=lambda e: (e["date"], -SIZE_ORDER[e["size"]]), reverse=True):
        lines = ", ".join(clean(x) for x in e["business_lines"])
        rows.append(f"| {e['date']} | {clean(e['summary'])} ({topic_link(e)}) | {lines} | "
                    f"{e['impact_type']} | {e['size']} | {e['horizon']} | {clean(e['why'])} | {links(e)} |")
    pages["npci-impact-register.md"] = ("NPCI impact register", "\n".join(rows))

    pages["laws-and-enforcement.md"] = ("Laws and enforcement tracker", "\n".join(
        f"{bullet(e, with_topic=True)} Status: {e['law_status']}." for e in newest if e["is_law"]))
    pages["scam-and-fraud-patterns.md"] = ("Scam and fraud patterns", "\n".join(
        bullet(e, with_topic=True) for e in newest if e["is_scam"]))

    for name in sorted({n for e in newest for n in e["entities"]}):
        pages[f"companies/{slug(name)}.md"] = (name, "\n".join(
            bullet(e, "../", with_topic=True) for e in newest if name in e["entities"]))

    index = "\n".join(f"- [{title}](<{path}>)" for path, (title, _) in sorted(pages.items()))
    pages["index.md"] = ("Index", index)
    return {path: f"{MARKER}\n# {title}\n\n{body or '_Nothing yet._'}\n"
            for path, (title, body) in pages.items()}


def write_wiki(wiki: Path, entries: list[dict], contacts: tuple[list[dict], int] = ([], 0)) -> int:
    contact_pages, csvs = contact_files(*contacts)
    pages = build_pages(entries, contact_pages)
    for rel in pages:
        path = wiki / rel
        if path.exists() and not path.read_text(encoding="utf-8").startswith(MARKER):
            raise RuntimeError(f"{path} was not built by this script; move it away first")
    for rel, text in pages.items():
        write_atomic(wiki / rel, text)
    for rel, text in csvs.items():
        write_atomic(wiki / rel, text)
    return len(pages)


# ---------- run ----------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="list new articles, do nothing")
    ap.add_argument("--profile", help="hardware profile in settings.yml (default: wiki.profile)")
    ap.add_argument("--max-files", type=int, help="articles per run (overrides the profile)")
    ap.add_argument("--model", help="Ollama model (overrides the profile)")
    ap.add_argument("--url", help="Ollama address (overrides the profile)")
    ap.add_argument("--output-dir", type=Path, help="override output_dir from settings.yml")
    args = ap.parse_args(argv)

    cfg = config_mod.load(ROOT)
    name, profile = load_profile(cfg.settings, args.profile)
    model = args.model or profile["model"]
    url = args.url or profile["url"]
    max_files = args.max_files or profile["max_files"]
    print(f"profile {name}: {model}, context {profile['num_ctx']}")
    base = args.output_dir or cfg.path("output_dir")
    entries_file = base / ".wiki_entries.json"
    entries = json.loads(entries_file.read_text(encoding="utf-8")) if entries_file.exists() else {}
    # An article re-fetched with --refetch-partial is saved under a new name;
    # forget the entry of the file it replaced.
    gone = [rel for rel in entries if not (base / rel).exists()]
    for rel in gone:
        del entries[rel]
    if gone and not args.dry_run:
        print(f"{len(gone)} wiki entries dropped (their article file was replaced or removed)")
        write_atomic(entries_file, json.dumps(entries, ensure_ascii=False, indent=1))
    old_state = base / ".wiki_state.json"      # articles already handled by the Claude version
    done = set(json.loads(old_state.read_text())) if old_state.exists() else set()

    found = sorted(p.relative_to(base).as_posix() for p in (base / "raw").rglob("*.md"))
    new = sorted(r for r in found if r not in entries and r not in {d.replace("\\", "/") for d in done})
    print(f"{len(new)} new articles")
    batch = new[:max_files]
    if args.dry_run:
        for rel in batch:
            print("  ", rel)
        return 0

    # The schema is also spelled out, for models that don't enforce `format`.
    system = f"{PROMPT_FILE.read_text(encoding='utf-8')}\nSchema:\n{json.dumps(SCHEMA)}"
    saved = failed = 0
    for i, rel in enumerate(batch, 1):
        try:
            meta, body = read_article(base / rel)
            topics = list(dict.fromkeys(e["topic"] for e in reversed(list(entries.values()))))
            hints = {k: meta.get(k) for k in ("title", "source", "status", "npci_business_lines", "impact_areas")}
            user = (f"Existing topics: {json.dumps(topics[:80])}\n\n"
                    f"Article details (keyword hints, may be wrong): {json.dumps(hints, default=str)}\n\n"
                    f"<article>\n{body[:profile['max_chars']]}\n</article>")
            reply = check(ask_model(url, model, profile['num_ctx'], system, user,
                                    profile.get('think', False)))
        except requests.ConnectionError:
            print(f"cannot reach Ollama at {url}; is it running?", file=sys.stderr)
            failed += 1
            break
        except requests.HTTPError as ex:
            print(f"Ollama error: {ex.response.text.strip()}", file=sys.stderr)
            failed += 1
            break
        except (requests.RequestException, ValueError, KeyError, yaml.YAMLError, OSError) as ex:
            print(f"[{i}/{len(batch)}] FAILED {rel}: {ex}", file=sys.stderr)
            failed += 1
            continue
        entries[rel] = make_entry(rel, meta, reply, topics)
        write_atomic(entries_file, json.dumps(entries, ensure_ascii=False, indent=1))
        saved += 1
        print(f"[{i}/{len(batch)}] {rel} -> {entries[rel]['topic']}", flush=True)

    contacts = gather_contacts(base, found)
    if entries or contacts[0]:
        pages = write_wiki(base / "wiki", list(entries.values()), contacts)
        with open(base / "wiki" / "log.md", "a", encoding="utf-8") as f:
            f.write(f"- {dt.datetime.now():%Y-%m-%d %H:%M} {model}: "
                    f"{saved} added, {failed} failed, {pages} pages\n")
    print(f"{saved} added, {failed} failed, {len(new) - saved} remain; "
          f"{len(contacts[0])} contacts listed, {contacts[1]} private ones masked")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")   # Windows consoles and non-ASCII topics
    sys.exit(main())
