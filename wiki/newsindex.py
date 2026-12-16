"""SQLite index of the news archive: full-text search, entity graph, stories.

Built and kept up to date by wiki_update.py (only new or changed articles
are processed on each run); read by wiki_query.py.

    <output_dir>/news_index.db
      articles      one row per article (facts from the front matter + model)
      places        where an article sits in the tree (domain, topic); an
                    article can sit in more than one place
      stories       articles about the same event, grouped automatically
      entities      organisations, people, products, laws (keywords.yml names
                    plus names the model reported), one row per matching key
                    (crawler/graph.py), so spelling variants share a node
      aliases       other keys for an entity (acronyms such as "GVMC")
      mentions      article <-> entity
      relations     subject -> relation -> object: one of the fixed relation
                    types in crawler/graph.py, plus the article's own wording
                    in `detail`
      links         article -> earlier article: "follows up", "reaction to",
                    "contradicts" (judged by the model), "same circular",
                    "same scam identifier", "rule moved on" (rules)
      sections      article text in passages (with offsets into the body)
      articles_fts, sections_fts   full-text search (SQLite FTS5, BM25)

Delete the file to rebuild it from scratch on the next wiki_update run.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
import sqlite3
from pathlib import Path

import yaml

from crawler.graph import RELATION_TYPES, SYMMETRIC, acronym_of, name_key, name_problem, normalise_relation, tidy_name
from crawler.taxonomy import FALLBACK_TOPIC, classify_domains

INDEX_VERSION = 4          # 2: relation types, name keys, aliases; 3: article links;
                           # 4: word stems in headline matching, stories joined when an article bridges them
LINK_TYPES = ("follows up", "reaction to", "contradicts")          # judged by the model
RULE_LINK_TYPES = ("same circular", "same scam identifier", "rule moved on")
# Circular / order numbers: "RBI/2025-26/123", "NPCI/2025-26/UPI/012",
# "SEBI/HO/MRD/P/CIR/2025/12", "DoR.MRG.REC.12/00-00-005/2025-26".
DOC_REF = re.compile(
    r"\b(?:RBI|NPCI|SEBI|IRDAI|PFRDA|IFSCA|IHMCL|NHAI|MeitY|DFS)(?:/[A-Za-z0-9.\-]+){2,}"
    r"|\b(?:DoR|DPSS|DoS|DCM|FED|FIDD|DEPR|DGBA|DoRR|CO)\.[A-Za-z0-9.]+(?:/[A-Za-z0-9.\-]+)+")
STORY_WINDOW_DAYS = 3
HUB_SHARE = 0.15          # an entity in more than 15% of articles is too common to link stories
ALWAYS_HUBS = {"npci", "rbi", "upi"}
STOP_WORDS = {
    "about", "after", "also", "and", "are", "any", "before", "between", "but", "can", "did", "does",
    "for", "from", "had", "has", "have", "how", "into", "its", "latest", "more", "new", "news", "not",
    "over", "said", "says", "that", "the", "their", "there", "these", "this", "through", "under", "was",
    "were", "what", "when", "where", "which", "who", "why", "will", "with", "would", "you", "your",
    "tell", "give", "show", "list", "happened", "happening", "any", "all", "been", "being", "than",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS articles (
  id TEXT PRIMARY KEY, raw TEXT UNIQUE, sig TEXT, title TEXT, date TEXT, source TEXT, url TEXT,
  topic TEXT, summary TEXT, why TEXT, npci_relevant INT, impact_type TEXT, size TEXT,
  global INT, is_law INT, is_scam INT, story_id INT, body_chars INT, law_status TEXT);
CREATE INDEX IF NOT EXISTS articles_date ON articles(date);
CREATE TABLE IF NOT EXISTS places (article_id TEXT, domain TEXT, topic TEXT,
  PRIMARY KEY (article_id, domain, topic));
CREATE TABLE IF NOT EXISTS stories (id INTEGER PRIMARY KEY, title TEXT, first_date TEXT, last_date TEXT);
CREATE TABLE IF NOT EXISTS entities (id INTEGER PRIMARY KEY, name TEXT UNIQUE COLLATE NOCASE, kind TEXT,
  key TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS aliases (key TEXT PRIMARY KEY, entity_id INT);
CREATE TABLE IF NOT EXISTS mentions (article_id TEXT, entity_id INT, source TEXT,
  PRIMARY KEY (article_id, entity_id));
CREATE INDEX IF NOT EXISTS mentions_entity ON mentions(entity_id);
CREATE TABLE IF NOT EXISTS relations (article_id TEXT, subject_id INT, relation TEXT, object_id INT,
  detail TEXT);
CREATE INDEX IF NOT EXISTS relations_subject ON relations(subject_id);
CREATE INDEX IF NOT EXISTS relations_object ON relations(object_id);
CREATE TABLE IF NOT EXISTS links (article_id TEXT, other_id TEXT, type TEXT, why TEXT, source TEXT,
  PRIMARY KEY (article_id, other_id, type));
CREATE INDEX IF NOT EXISTS links_other ON links(other_id);
CREATE TABLE IF NOT EXISTS sections (id TEXT PRIMARY KEY, article_id TEXT, n INT, title TEXT,
  start INT, end INT);
CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts USING fts5(
  title, summary, topic, why, names, article_id UNINDEXED, tokenize='porter unicode61 remove_diacritics 2');
CREATE VIRTUAL TABLE IF NOT EXISTS sections_fts USING fts5(
  title, text, article_id UNINDEXED, section_id UNINDEXED, tokenize='porter unicode61 remove_diacritics 2');
"""


# ---------- shared helpers (also used by wiki_update.py) ----------
def read_article(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8")
    m = re.match(r"---\r?\n(.*?)\r?\n---\r?\n(.*)", text, re.S)
    if not m:
        raise ValueError("no front matter")
    return yaml.safe_load(m.group(1)) or {}, m.group(2).strip()


def article_node_id(raw: str) -> str:
    return "article-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")[:60]


def clean(text) -> str:
    return " ".join(str(text or "").split())


# Headings of a legal text saved as one run of text (no line breaks): "2. Applicability These ...",
# "Inter - bank deposit (1) The deposits ...". Only common shapes; no document's wording is assumed.
_NUMBERED = re.compile(r"(?:^|(?<=[.:;)]) )(\d{1,2})\. (?=[A-Z])")
_CONNECTORS = {"of", "and", "for", "to", "the", "in", "on", "by", "with", "or", "a", "an", "under", "from"}
_STARTERS = {"These", "The", "This", "That", "Those", "In", "A", "An", "All", "Every", "Each", "For", "With",
             "Where", "Such", "Any", "No", "If", "Unless", "Provided", "It", "As", "At", "On", "Notwithstanding",
             "Subject", "Banks", "Rural", "RCBs", "An", "Reserve", "Words", "Nothing", "Following"}
_SUBHEAD = re.compile(r"(?<=[.:;] )([A-Z][A-Za-z\-/&,' ]{3,70}?) (?=\(1\) |The )")


def _numbered_title(text: str, pos: int) -> str:
    """The heading after "N. " at `pos`: everything up to the paragraph's first bracket, or up to a word
    that opens a sentence ("These", "The" ...). Empty if no end is found within a short heading's length."""
    upto = re.match(r"([A-Za-z0-9,/&'\- ]{3,90}?) \((?:\d+|[ivx]+|[a-z])\) ", text[pos:pos + 120])
    if upto:        # "6. Prudential exposure limits under Core Segment (1) ..."
        return upto.group(1).strip()
    words = []
    for w in text[pos:pos + 140].split(" ")[:10]:
        bare = w.strip(".,;:")
        if bare in ("-", "\u2013", "\u2014"):
            words.append(bare)
            continue
        if not bare or "(" in bare or any(ch.isdigit() for ch in bare):
            break
        if bare in _STARTERS:      # the sentence starts here: a paragraph with no heading at all if nothing came before
            return " ".join(words).rstrip(" -\u2013\u2014")
        words.append(bare)
    return ""


def heading_sections(body: str, raw: str, max_chars: int = 2400) -> list[dict]:
    """Sections of a long text that has no line breaks, cut at its own headings: numbered paragraphs
    ("3. Definitions") in sequence, and unnumbered sub-headings that open a paragraph "(1)". Each section
    is titled with its heading. A section longer than `max_chars` is cut into parts. Returns [] when the
    text has fewer than three such headings (the caller then cuts equal pieces)."""
    marks: list[tuple[int, str]] = []
    prev, last = 0, 0
    for m in _NUMBERED.finditer(body):
        n = int(m.group(1))
        # in sequence: the first number is 1 to 3, then the next one (or one skipped by an odd layout)
        if not (prev + 1 <= n <= prev + 2 if prev else n <= 3) or m.start(1) < last:
            continue
        title = _numbered_title(body, m.end())
        if not title:
            continue
        marks.append((m.start(1), f"{n}. {title}"))
        prev, last = n, m.start(1)
    numbered = list(marks)
    for m in _SUBHEAD.finditer(body):
        title = m.group(1).strip()
        if any(0 <= m.start(1) - pos <= 6 for pos, _ in numbered):      # the same heading, already found by number
            continue
        if "." in title or not 2 <= len(title.split()) <= 9 or title.split()[0] in _STARTERS:
            continue
        parent = ""
        for pos, t in numbered:
            if pos < m.start(1):
                parent = t
        marks.append((m.start(1), f"{parent}: {title}" if parent else title))
    if len(marks) < 3:
        return []
    marks.sort()
    bounds = [(0, "Introduction")] + marks if marks[0][0] > 200 else marks
    cuts = [(a, b) for (a, _), (b, _) in zip(bounds, bounds[1:])] + [(bounds[-1][0], len(body))]
    pieces: list[list] = []
    for (start, end), (_, title) in zip(cuts, bounds):
        if pieces and end - start < 150:            # a stub (a bare heading): joins the section before it
            pieces[-1][1] = end
        else:
            pieces.append([start, end, title])
    out = []
    for start, end, title in pieces:
        offset, part = start, 1
        while offset < end:
            limit = min(offset + max_chars, end)
            if limit < end:
                boundary = body.rfind(" ", offset + max_chars // 2, limit)
                limit = boundary if boundary > offset else limit
            text = re.sub(r"\s+", " ", body[offset:limit].strip())
            out.append({"id": f"section-{article_node_id(raw)}-{len(out) + 1}", "kind": "content_section",
                        "title": title if part == 1 else f"{title} (part {part})",
                        "summary": " ".join(re.split(r"(?<=[.!?])\s+", text)[:2])[:400],
                        "start": offset, "end": limit, "text_chars": limit - offset})
            offset, part = limit, part + 1
    return out


def article_content_sections(body: str, raw: str, max_chars: int = 2400) -> list[dict]:
    """Split an article into passages of at most `max_chars`, following its
    headings and paragraphs, with character offsets into the body."""
    max_chars = max(200, max_chars)
    if max((len(x) for x in re.split(r"\n[ \t]*\n", body)), default=0) > 2 * max_chars:   # mostly one run of text
        found = heading_sections(body, raw, max_chars)
        if found:
            return found
    blocks = []
    heading = "Article body"
    for match in re.finditer(r"\S.*?(?=\n[ \t]*\n|\Z)", body, re.S):
        text = match.group(0).rstrip()
        start = match.start()
        heading_match = re.match(r"^#{1,6}\s+([^\n]+)", text)
        if heading_match:
            heading = clean(heading_match.group(1).strip("# "))
            first_line_end = text.find("\n")
            if first_line_end < 0:
                continue
            rest = text[first_line_end + 1:]
            content = rest.lstrip("\r\n")
            if not content:
                continue
            start += first_line_end + 1 + len(rest) - len(content)
            text = content
        offset = 0
        while offset < len(text):
            limit = min(offset + max_chars, len(text))
            if limit < len(text):
                boundary = max(text.rfind(" ", offset, limit), text.rfind("\n", offset, limit))
                if boundary > offset + max_chars // 2:
                    limit = boundary
            blocks.append((heading, start + offset, start + limit, text[offset:limit]))
            offset = limit

    sections: list[dict] = []
    parts: dict[str, int] = {}
    cur = None
    for block_heading, start, end, text in blocks:
        if cur and (block_heading != cur["heading"] or cur["chars"] + len(text) > max_chars):
            sections.append(cur)
            cur = None
        if not cur:
            cur = {"heading": block_heading, "start": start, "end": end, "chars": 0}
        cur["end"] = end
        cur["chars"] += len(text)
    if cur:
        sections.append(cur)
    out = []
    for i, sec in enumerate(sections, 1):
        parts[sec["heading"]] = parts.get(sec["heading"], 0) + 1
        part = parts[sec["heading"]]
        text = re.sub(r"\s+", " ", body[sec["start"]:sec["end"]].strip())
        out.append({
            "id": f"section-{article_node_id(raw)}-{i}",
            "kind": "content_section",
            "title": sec["heading"] if part == 1 else f"{sec['heading']} (part {part})",
            "summary": " ".join(re.split(r"(?<=[.!?])\s+", text)[:2])[:400],
            "start": sec["start"], "end": sec["end"], "text_chars": sec["end"] - sec["start"],
        })
    if not out and body.strip():
        out.append({"id": f"section-{article_node_id(raw)}-1", "kind": "content_section",
                    "title": "Article body", "summary": clean(body)[:400], "start": 0, "end": len(body),
                    "text_chars": len(body)})
    return out


def places_for(entry: dict) -> list[tuple[str, str]]:
    """(domain, topic) pairs for the tree: up to two domains, two topics each."""
    domains = classify_domains(
        title=str(entry.get("title") or ""),
        topic=str(entry.get("topic") or ""),
        business_lines=entry.get("business_lines") or (),
        is_scam=bool(entry.get("is_scam")),
        is_law=bool(entry.get("is_law")),
        is_global=bool(entry.get("global")),
    )
    lines = [clean(x) for x in entry.get("business_lines") or [] if clean(x)][:2]
    out = []
    for d in domains:
        topics = lines if (lines and d != "Global Finance") else [FALLBACK_TOPIC[d]]
        out.extend((d, t) for t in topics)
    return out


def _tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", str(text).lower()) if len(w) > 2 and w not in STOP_WORDS}


def stem(word: str) -> str:
    """A crude stem, enough for headlines: 'suspended', 'suspends' and
    'suspension' -> 'suspen'; 'stocks' -> 'stock'. Plural s off, then the
    first six letters."""
    if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    return word[:6]


def _stems(text: str) -> set[str]:
    return {stem(w) for w in _tokens(text)}


def fts_query(text: str, names: list[str] = ()) -> str:
    """Question -> FTS5 query: any of its words, with entity names as phrases."""
    words = [w for w in re.findall(r"[A-Za-z0-9]+", text) if len(w) > 1 and w.lower() not in STOP_WORDS]
    quote = lambda t: '"' + str(t).replace('"', '""') + '"'
    terms = [quote(n) for n in names if n] + [quote(w) for w in dict.fromkeys(words)]
    return " OR ".join(dict.fromkeys(terms))


def day_of(date) -> str:
    """'2026-12-08T10:00' -> '2026-12-08'; no usable date -> 'undated'."""
    d = str(date or "")
    return d[:10] if re.match(r"\d{4}-\d{2}-\d{2}", d) else "undated"


def day_parts(day: str) -> tuple[str, str, str]:
    """'2026-12-08' -> ('2026', '12', '08'); 'undated' -> three times 'undated'."""
    return tuple(day.split("-")) if day != "undated" else ("undated",) * 3


def period_title(period: str) -> str:
    """'2026' / '2026-12' / '2026-12-08' -> '2026' / 'December 2026' / '8 December 2026'."""
    try:
        if len(period) == 10:
            d = dt.date.fromisoformat(period)
            return f"{d.day} {d:%B %Y}"
        if len(period) == 7:
            return dt.date.fromisoformat(period + "-01").strftime("%B %Y")
    except ValueError:
        pass
    return "Undated articles" if period == "undated" else period


def doc_refs(text: str) -> list[str]:
    """Circular and order numbers quoted in an article."""
    out = []
    for m in DOC_REF.finditer(text):
        ref = m.group(0).rstrip(".-/")
        if len(ref) >= 10 and re.search(r"\d", ref) and ref not in out:
            out.append(ref)
    return out[:10]


def identifier_key(value: str) -> str:
    """Phone numbers by their last 10 digits; UPI IDs, emails, sites in lower case."""
    v = str(value).strip().lower()
    digits = re.sub(r"\D", "", v)
    if len(digits) >= 10 and re.fullmatch(r"[\d\s+()\-.]+", v):
        return "phone:" + digits[-10:]
    return "id:" + re.sub(r"^(https?://)?(www\.)?", "", v).rstrip("/")


def _entry_sig(e: dict) -> str:
    # Links are added to the index directly; changing them doesn't redo the article.
    core = {k: v for k, v in e.items() if k not in ("links", "links_checked")}
    return hashlib.sha1(json.dumps(core, sort_keys=True, default=str).encode()).hexdigest()[:16]


# ---------- the index ----------
class NewsIndex:
    def __init__(self, path: Path, finder=None):
        self.path = Path(path)
        self.finder = finder
        self.touched_days: set[str] = set()
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        version = None
        try:
            row = self.db.execute("SELECT value FROM meta WHERE key='version'").fetchone()
            version = int(row[0]) if row else None
        except sqlite3.DatabaseError:
            pass
        if version not in (None, INDEX_VERSION):   # older layout: start again
            self.db.close()
            self.path.unlink()
            self.db = sqlite3.connect(self.path)
            self.db.row_factory = sqlite3.Row
        try:
            self.db.executescript(SCHEMA)
        except sqlite3.OperationalError as e:
            if "fts5" in str(e).lower():
                raise RuntimeError("this Python's SQLite has no full-text search (FTS5); install Python "
                                   "from python.org, which includes it") from e
            raise
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('version', ?)", (str(INDEX_VERSION),))
        self.db.commit()

    def close(self):
        self.db.close()

    # ----- writing -----
    def _entity_id(self, name: str, kind: str, key: str | None = None) -> int:
        """The node for this name: one row per matching key, so "KFin
        Technologies Limited" and "KFin Technologies" are the same node."""
        name = clean(name)[:120]
        key = key or name_key(name) or name.lower()
        for sql in ("SELECT id FROM entities WHERE key = ?", "SELECT entity_id FROM aliases WHERE key = ?",
                    "SELECT id FROM entities WHERE name = ?"):
            row = self.db.execute(sql, (key if "key" in sql else name,)).fetchone()
            if row and self.db.execute("SELECT 1 FROM entities WHERE id = ?", (row[0],)).fetchone():
                return row[0]
        return self.db.execute("INSERT INTO entities (name, kind, key) VALUES (?, ?, ?)",
                               (name, kind, key)).lastrowid

    def _known(self, name: str) -> tuple[str, str] | None:
        """Model-written name -> (canonical name, kind), or None if it is not
        a name at all ("Rs 2,000", "fintech firms", "Aug 1, 2026")."""
        name = clean(name)
        if len(name) < 2 or len(name) > 120:
            return None
        if self.finder:
            for candidate in (name, tidy_name(name)):
                e = self.finder.resolve(candidate)
                if e:
                    return e.name, e.kind
        if name_problem(name):
            return None
        return tidy_name(name), "named"

    def _merge(self, from_id: int, into_id: int) -> None:
        """Fold one node into another (an acronym into its full name)."""
        if from_id == into_id:
            return
        key = self.db.execute("SELECT key FROM entities WHERE id = ?", (from_id,)).fetchone()
        self.db.execute("UPDATE OR IGNORE mentions SET entity_id = ? WHERE entity_id = ?", (into_id, from_id))
        self.db.execute("DELETE FROM mentions WHERE entity_id = ?", (from_id,))
        self.db.execute("UPDATE relations SET subject_id = ? WHERE subject_id = ?", (into_id, from_id))
        self.db.execute("UPDATE relations SET object_id = ? WHERE object_id = ?", (into_id, from_id))
        self.db.execute("DELETE FROM relations WHERE subject_id = object_id")
        self.db.execute("UPDATE aliases SET entity_id = ? WHERE entity_id = ?", (into_id, from_id))
        self.db.execute("DELETE FROM entities WHERE id = ?", (from_id,))
        if key and key[0]:
            self.db.execute("INSERT OR REPLACE INTO aliases VALUES (?, ?)", (key[0], into_id))
        self._hub_cache = None

    def _link_acronyms(self, ids: list[int]) -> dict[int, int]:
        """An article naming both "GVMC" and "Greater Visakhapatnam Municipal
        Corporation" shows they are one thing: merge them for good."""
        rows = {i: self.db.execute("SELECT name, kind FROM entities WHERE id = ?", (i,)).fetchone() for i in ids}
        moved: dict[int, int] = {}
        for short_id, (short, short_kind) in rows.items():
            for long_id, (long, long_kind) in rows.items():
                if short_id == long_id or short_id in moved or long_id in moved or not acronym_of(short, long):
                    continue
                if short_kind == "named":
                    self._merge(short_id, long_id)
                    moved[short_id] = long_id
                elif long_kind == "named":           # "NHAI" is a known name: keep it
                    self._merge(long_id, short_id)
                    moved[long_id] = short_id
        return moved

    def _remove(self, aid: str) -> None:
        for table in ("places", "mentions", "relations", "sections", "links"):
            self.db.execute(f"DELETE FROM {table} WHERE article_id = ?", (aid,))
        self.db.execute("DELETE FROM articles_fts WHERE article_id = ?", (aid,))
        self.db.execute("DELETE FROM sections_fts WHERE article_id = ?", (aid,))
        self.db.execute("DELETE FROM articles WHERE id = ?", (aid,))

    def update(self, base: Path, entries: dict[str, dict]) -> dict:
        """Bring the index in line with the wiki entries (rel path -> entry)."""
        have = {r["raw"]: (r["id"], r["sig"]) for r in self.db.execute("SELECT id, raw, sig FROM articles")}
        sigs = {rel: _entry_sig(e) for rel, e in entries.items()}
        gone = [aid for raw, (aid, _) in have.items() if raw not in entries]
        todo = [rel for rel in entries if rel not in have or have[rel][1] != sigs[rel]]
        # Days whose part of the tree changed (the wiki rewrites only those).
        self.touched_days = {day_of(entries[rel].get("date")) for rel in todo}
        for aid in gone:
            row = self.db.execute("SELECT date FROM articles WHERE id = ?", (aid,)).fetchone()
            self.touched_days.add(day_of(row[0] if row else ""))
            self._remove(aid)
        todo.sort(key=lambda rel: (str(entries[rel].get("date") or ""), rel))
        added = unreadable = 0
        self._hub_cache = None
        self._title_df = {}
        for e in entries.values():
            for t in _stems(e.get("title", "")):
                self._title_df[t] = self._title_df.get(t, 0) + 1
        self._n_titles = max(1, len(entries))
        for rel in todo:
            if added % 50 == 0:
                self._hub_cache = None      # refresh the common-entity list now and then
            path = base / rel
            try:
                meta, body = read_article(path)
            except (ValueError, OSError, yaml.YAMLError):
                unreadable += 1
                continue
            self._add(rel, entries[rel], meta, body, sigs[rel])
            added += 1
        self._clean_stories()
        self._hub_cache = None
        if added or gone:
            self._rule_links()
        self.db.commit()
        return {"added": added, "removed": len(gone), "total": self.count(), "unreadable": unreadable}

    def _add(self, rel: str, e: dict, meta: dict, body: str, sig: str) -> None:
        aid = article_node_id(rel)
        self._remove(aid)
        title = clean(e.get("title") or meta.get("title") or Path(rel).stem)
        text = f"{title}\n{e.get('summary', '')}\n{body}"
        # Circular numbers and scam identifiers are nodes too: two articles
        # quoting the same circular, or the same fraudster's UPI ID, are linked.
        found_extra: dict[int, str] = {}
        for ref in doc_refs(text):
            found_extra[self._entity_id(ref, "circular", "doc:" + re.sub(r"\s+", "", ref).upper())] = "text"
        for c in meta.get("contacts") or []:
            if isinstance(c, dict) and c.get("category") == "scam_reported" and c.get("value"):
                found_extra[self._entity_id(str(c["value"]), "scam identifier", identifier_key(c["value"]))] = "text"
        # Entities: keywords.yml names found in the text, NPCI companies from
        # the crawler, and names the model reported.
        found: dict[int, str] = {}
        for ent in (self.finder.find(text) if self.finder else []):
            found.setdefault(self._entity_id(ent.name, ent.kind), "text")
        for name in e.get("entities") or []:
            found.setdefault(self._entity_id(*(self._known(name) or (name, "npci group"))), "crawler")
        for name in e.get("organisations") or []:
            known = self._known(name)
            if known:
                found.setdefault(self._entity_id(*known), "model")
        relations = []
        for r in e.get("relations") or []:
            if not isinstance(r, dict):
                continue
            subj, obj = self._known(r.get("subject", "")), self._known(r.get("object", ""))
            wording = clean(r.get("relation", "")).lower()[:60]
            if not (subj and obj and wording):
                continue
            verb, swap = normalise_relation(wording)
            detail = clean(r.get("detail") or (wording if wording != verb else ""))[:80]
            s_id, o_id = self._entity_id(*subj), self._entity_id(*obj)
            if swap or (verb in SYMMETRIC and subj[0].lower() > obj[0].lower()):
                s_id, o_id = o_id, s_id
            if s_id != o_id:
                found.setdefault(s_id, "model")
                found.setdefault(o_id, "model")
                relations.append([aid, s_id, verb, o_id, detail])
        moved = self._link_acronyms(list(found))
        if moved:
            found = {moved.get(i, i): src for i, src in found.items()}
            for r in relations:
                r[1], r[3] = moved.get(r[1], r[1]), moved.get(r[3], r[3])
            relations = [r for r in relations if r[1] != r[3]]
        relations = list({(r[1], r[2], r[3]): tuple(r) for r in relations}.values())
        for i, src in found_extra.items():
            found.setdefault(i, src)
        names = [self.db.execute("SELECT name FROM entities WHERE id=?", (i,)).fetchone()[0] for i in found]

        story_id = self._story_for(title, str(e.get("date") or ""), str(e.get("topic") or ""), set(found))
        self.db.execute(
            "INSERT INTO articles (id, raw, sig, title, date, source, url, topic, summary, why, npci_relevant, "
            "impact_type, size, global, is_law, is_scam, story_id, body_chars, law_status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (aid, rel, sig, title, str(e.get("date") or ""), clean(e.get("source") or "unknown"),
             str(e.get("url") or ""), clean(e.get("topic")), clean(e.get("summary")), clean(e.get("why")),
             int(bool(e.get("npci_relevant"))), e.get("impact_type"), e.get("size"),
             int(bool(e.get("global"))), int(bool(e.get("is_law"))),
             int(bool(e.get("is_scam"))), story_id, len(body), str(e.get("law_status") or "")))
        for link in e.get("links") or []:
            if isinstance(link, dict) and link.get("raw") and link.get("type") in LINK_TYPES:
                self.db.execute("INSERT OR IGNORE INTO links VALUES (?,?,?,?,?)",
                                (aid, article_node_id(link["raw"]), link["type"], clean(link.get("why"))[:200], "model"))
        self.db.executemany("INSERT OR IGNORE INTO places VALUES (?,?,?)",
                            [(aid, d, t) for d, t in places_for(e)])
        self.db.executemany("INSERT OR IGNORE INTO mentions VALUES (?,?,?)",
                            [(aid, i, src) for i, src in found.items()])
        self.db.executemany("INSERT INTO relations VALUES (?,?,?,?,?)", relations)
        self.db.execute("INSERT INTO articles_fts VALUES (?,?,?,?,?,?)",
                        (title, clean(e.get("summary")), clean(e.get("topic")), clean(e.get("why")),
                         " ; ".join(names), aid))
        self._add_sections(aid, rel, body)

    def _add_sections(self, aid: str, rel: str, body: str) -> None:
        for i, sec in enumerate(article_content_sections(body, rel), 1):
            sid = f"{aid}-{i}"
            self.db.execute("INSERT INTO sections VALUES (?,?,?,?,?,?)",
                            (sid, aid, i, sec["title"], sec["start"], sec["end"]))
            self.db.execute("INSERT INTO sections_fts VALUES (?,?,?,?)",
                            (sec["title"], body[sec["start"]:sec["end"]], aid, sid))

    def rebuild_sections(self, base: Path) -> int:
        """Cut every indexed article into sections again with the current splitter. Nothing else in the
        index (entities, relations, links, tree) is touched. Returns how many articles were done."""
        done = 0
        for r in self.db.execute("SELECT id, raw FROM articles").fetchall():
            try:
                _meta, body = read_article(base / r["raw"])
            except (ValueError, OSError, yaml.YAMLError):
                continue
            self.db.execute("DELETE FROM sections WHERE article_id = ?", (r["id"],))
            self.db.execute("DELETE FROM sections_fts WHERE article_id = ?", (r["id"],))
            self._add_sections(r["id"], r["raw"], body)
            done += 1
        self.db.commit()
        return done

    # ----- links between articles -----
    def _rule_links(self) -> None:
        """Links that need no model: the same circular number or scam
        identifier in two articles, and a rule moving on (proposed -> in force)."""
        self.db.execute("DELETE FROM links WHERE source = 'rule'")
        pairs = []
        for kind, ltype in (("circular", "same circular"), ("scam identifier", "same scam identifier")):
            for ent in self.db.execute("SELECT id, name FROM entities WHERE kind = ?", (kind,)).fetchall():
                arts = self.db.execute(
                    "SELECT a.id, a.date FROM mentions m JOIN articles a ON a.id = m.article_id "
                    "WHERE m.entity_id = ? ORDER BY a.date, a.id LIMIT 30", (ent["id"],)).fetchall()
                for i, later in enumerate(arts):
                    for earlier in arts[:i]:
                        pairs.append((later["id"], earlier["id"], ltype, ent["name"], "rule"))
        # The same circular, or the same model topic, reported again further
        # along: proposed -> passed -> in force. Compared within groups only.
        # (A shared law name alone is too broad: every RBI penalty order cites
        # the Banking Regulation Act.)
        order = {"proposed": 0, "passed": 1, "in force": 2, "struck down": 3}
        laws = self.db.execute(
            "SELECT id, date, topic, law_status FROM articles WHERE is_law = 1 ORDER BY date, id").fetchall()
        laws = [r for r in laws if r["law_status"] in order]
        groups: dict[str, list] = {}
        for r in laws:
            if r["topic"]:
                groups.setdefault("t:" + r["topic"].lower(), []).append(r)
        law_ids = {r["id"]: r for r in laws}
        for r in self.db.execute("SELECT m.article_id, m.entity_id FROM mentions m JOIN entities e "
                                 "ON e.id = m.entity_id WHERE e.kind = 'circular'"):
            if r[0] in law_ids:
                groups.setdefault(f"e:{r[1]}", []).append(law_ids[r[0]])
        for members in groups.values():
            members = sorted(members, key=lambda r: (r["date"], r["id"]))[-50:]
            for i, later in enumerate(members):
                for earlier in members[:i]:
                    if order[later["law_status"]] > order[earlier["law_status"]] and later["date"] > earlier["date"]:
                        pairs.append((later["id"], earlier["id"], "rule moved on",
                                      f"{earlier['law_status']} -> {later['law_status']}", "rule"))
        self.db.executemany("INSERT OR IGNORE INTO links VALUES (?,?,?,?,?)", pairs)

    def link_candidates(self, aid: str, limit: int = 15) -> list[dict]:
        """Earlier articles (any age) that might be linked to this one,
        found through the tree and the graph only: the same topic, the same
        uncommon names (rarer names count more), or names the graph already
        connects. Articles of the same story are left out: they already are
        one event."""
        a = self.article(aid)
        if not a or not a.get("date"):
            return []
        try:
            dt.date.fromisoformat(a["date"][:10])      # an article without a usable date is not linked
        except ValueError:
            return []
        hubs = self._hubs()
        mine = {r[0] for r in self.db.execute("SELECT entity_id FROM mentions WHERE article_id = ?", (aid,))}
        specific = mine - hubs
        scores: dict[str, float] = {}

        def bump(other: str, by: float):
            if other != aid:
                scores[other] = scores.get(other, 0.0) + by

        window = "(a.date < ? OR (a.date = ? AND a.id < ?))"
        args = [a["date"], a["date"], aid]
        window += " AND a.story_id != ?"
        args.append(a["story_id"])
        for r in self.db.execute(f"SELECT a.id FROM articles a WHERE {window} AND a.topic = ?", [*args, a["topic"]]):
            bump(r[0], 2.0)
        if specific:
            marks = ",".join("?" * len(specific))
            df = {r[0]: r[1] for r in self.db.execute(
                f"SELECT entity_id, COUNT(*) FROM mentions WHERE entity_id IN ({marks}) GROUP BY entity_id",
                list(specific))}
            for r in self.db.execute(
                    f"SELECT a.id, m.entity_id FROM mentions m JOIN articles a ON a.id = m.article_id "
                    f"WHERE m.entity_id IN ({marks}) AND {window}", [*specific, *args]):
                bump(r[0], 3.2 / (1 + math.log(1 + df.get(r[1], 1))))   # 1.5 for a name in 2 articles
            linked = {n["id"] for n in self.neighbours(list(specific), limit=10)} - mine
            if linked:
                marks = ",".join("?" * len(linked))
                for r in self.db.execute(
                        f"SELECT DISTINCT a.id FROM mentions m JOIN articles a ON a.id = m.article_id "
                        f"WHERE m.entity_id IN ({marks}) AND {window}", [*linked, *args]):
                    bump(r[0], 0.5)
        best = [i for i, sc in sorted(scores.items(), key=lambda x: (-x[1], x[0])) if sc >= 1.5][:limit]
        return [self.article(i) for i in best]

    def add_links(self, aid: str, links: list[tuple[str, str, str]]) -> None:
        """Model-judged links (other article id, type, why) for one article."""
        self.db.execute("DELETE FROM links WHERE article_id = ? AND source = 'model'", (aid,))
        self.db.executemany("INSERT OR IGNORE INTO links VALUES (?,?,?,?,?)",
                            [(aid, o, t, clean(w)[:200], "model") for o, t, w in links if t in LINK_TYPES])
        self.db.commit()

    def links_of(self, article_ids: list[str]) -> list[dict]:
        """Links touching these articles, in either direction."""
        if not article_ids:
            return []
        marks = ",".join("?" * len(article_ids))
        rows = self.db.execute(
            f"SELECT l.*, a.title, a.date, o.title other_title, o.date other_date FROM links l "
            f"JOIN articles a ON a.id = l.article_id JOIN articles o ON o.id = l.other_id "
            f"WHERE l.article_id IN ({marks}) OR l.other_id IN ({marks}) ORDER BY a.date DESC",
            [*article_ids, *article_ids]).fetchall()
        return [dict(r) for r in rows]

    def _hubs(self) -> set[int]:
        """Entities too common to say two articles are about the same story."""
        if getattr(self, "_hub_cache", None) is not None:
            return self._hub_cache
        total = self.count() or 1
        rows = self.db.execute("SELECT e.id, e.name, COUNT(*) n FROM mentions m JOIN entities e ON e.id = m.entity_id "
                               "GROUP BY e.id").fetchall()
        self._hub_cache = {r["id"] for r in rows
                           if r["name"].lower() in ALWAYS_HUBS or (total >= 20 and r["n"] / total > HUB_SHARE)}
        return self._hub_cache

    def _story_for(self, title: str, date: str, topic: str, entity_ids: set[int]) -> int:
        """Join the story this article continues, or start a new one.

        Headlines are compared word by word, each word weighted by how rare
        it is in all headlines (IDF), so "Navi raises $100m" headlines match
        each other while "X IPO allotment status: check online" headlines
        for different companies do not. A shared uncommon name (Apple Pay,
        PayPak) or the same model topic lowers the bar."""
        toks = _stems(title)
        n = getattr(self, "_n_titles", 0) or max(1, self.count())
        df = getattr(self, "_title_df", None) or {}
        idf = lambda t: math.log((n + 1) / (df.get(t, 0) + 0.5))
        hubs = self._hubs()
        specific = entity_ids - hubs
        rare_limit = max(2, 0.05 * max(n, self.count()))
        try:
            day = dt.date.fromisoformat(date[:10])
            lo = str(day - dt.timedelta(days=STORY_WINDOW_DAYS))
            hi = str(day + dt.timedelta(days=STORY_WINDOW_DAYS))
        except ValueError:
            lo, hi = "0000", "9999"
        # Fetch all candidate stories' members and shared rare entities in batched
        # queries instead of querying per story / per entity (avoids N+1 queries).
        story_members: dict[int, list] = {}
        for m in self.db.execute(
            "SELECT a.story_id, a.id, a.title, a.topic FROM articles a "
            "JOIN stories s ON s.id = a.story_id "
            "WHERE s.last_date >= ? AND s.first_date <= ?",
            (lo, hi),
        ):
            story_members.setdefault(m["story_id"], []).append(m)

        story_rare: dict[int, set[int]] = {}
        if story_members and specific:
            marks = ",".join("?" * len(specific))
            entity_df = dict(self.db.execute(
                f"SELECT entity_id, COUNT(*) FROM mentions WHERE entity_id IN ({marks}) GROUP BY entity_id",
                list(specific),
            ).fetchall())
            rare_specific = [e for e in specific if entity_df.get(e, 0) <= rare_limit]
            if rare_specific:
                rmarks = ",".join("?" * len(rare_specific))
                for sid, eid in self.db.execute(
                    f"SELECT DISTINCT a.story_id, m.entity_id FROM mentions m "
                    f"JOIN articles a ON a.id = m.article_id "
                    f"JOIN stories s ON s.id = a.story_id "
                    f"WHERE s.last_date >= ? AND s.first_date <= ? AND m.entity_id IN ({rmarks})",
                    [lo, hi, *rare_specific],
                ):
                    story_rare.setdefault(sid, set()).add(eid)

        best, best_score, matching = None, 0.0, []
        for sid, members in story_members.items():
            sim = 0.0
            for m in members:
                other = _stems(m["title"])
                union = sum(idf(t) for t in toks | other)
                if union:
                    sim = max(sim, sum(idf(t) for t in toks & other) / union)
            same_topic = bool(topic) and any(slug(m["topic"]) == slug(topic) for m in members)
            other_topic = bool(topic) and not same_topic and all(m["topic"] for m in members)
            rare_shared = story_rare.get(sid, set())
            if same_topic:              # the model put both on one topic page
                ok = sim >= 0.15 or bool(rare_shared)
            elif other_topic:           # ... or on different ones
                ok = sim >= 0.6 or (sim >= 0.35 and bool(rare_shared))
            else:
                ok = sim >= 0.35 or (sim >= 0.2 and bool(rare_shared))
            if ok:
                matching.append(sid)
                score = sim + 0.1 * len(rare_shared) + 0.1 * same_topic
                if score > best_score:
                    best, best_score = sid, score
        if best is not None:
            # This article continues more than one story: they were one story
            # all along (it came in pieces), so join them.
            others = [sid for sid in matching if sid != best]
            if others:
                marks = ",".join("?" * len(others))
                self.touched_days |= {day_of(r[0]) for r in self.db.execute(
                    f"SELECT date FROM articles WHERE story_id IN ({marks})", others)}
                self.db.execute(f"UPDATE articles SET story_id = ? WHERE story_id IN ({marks})", [best, *others])
                span = self.db.execute(f"SELECT MIN(first_date), MAX(last_date) FROM stories WHERE id IN ({marks})",
                                       others).fetchone()
                self.db.execute(f"DELETE FROM stories WHERE id IN ({marks})", others)
                self.db.execute("UPDATE stories SET first_date = MIN(first_date, ?), last_date = MAX(last_date, ?) "
                                "WHERE id = ?", (span[0] or "9999", span[1] or "0000", best))
            self.db.execute("UPDATE stories SET first_date = MIN(first_date, ?), last_date = MAX(last_date, ?) "
                            "WHERE id = ?", (date or "9999", date or "0000", best))
            return best
        return self.db.execute("INSERT INTO stories (title, first_date, last_date) VALUES (?,?,?)",
                               (title, date or "9999", date or "0000")).lastrowid

    def _clean_stories(self) -> None:
        self.db.execute("DELETE FROM stories WHERE id NOT IN (SELECT DISTINCT story_id FROM articles)")
        self.db.execute("DELETE FROM entities WHERE id NOT IN (SELECT entity_id FROM mentions) "
                        "AND id NOT IN (SELECT subject_id FROM relations) AND id NOT IN (SELECT object_id FROM relations)")
        self.db.execute("DELETE FROM aliases WHERE entity_id NOT IN (SELECT id FROM entities)")

    # ----- reading -----
    def count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM articles").fetchone()[0]

    def article(self, aid: str) -> dict | None:
        row = self.db.execute("SELECT * FROM articles WHERE id = ?", (aid,)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _date_sql(dates, column="a.date") -> tuple[str, list]:
        if not dates:
            return "", []
        return f" AND {column} BETWEEN ? AND ?", [str(dates[0]), str(dates[1])]

    def search(self, question: str, names: list[str] = (), dates=None, limit: int = 30) -> list[dict]:
        """Full-text search over titles/summaries and article passages,
        merged with reciprocal rank fusion. Best-matching passages included."""
        q = fts_query(question, names)
        if not q:
            return []
        dsql, dargs = self._date_sql(dates)
        ranked: dict[str, float] = {}
        # Articles containing every word of the question rank first.
        q_all = q.replace(" OR ", " AND ")
        if " AND " in q_all:
            rows = self.db.execute(
                f"SELECT f.article_id FROM articles_fts f JOIN articles a ON a.id = f.article_id "
                f"WHERE articles_fts MATCH ?{dsql} ORDER BY bm25(articles_fts, 8, 4, 4, 2, 6) LIMIT ?",
                [q_all, *dargs, limit]).fetchall()
            rows += self.db.execute(
                f"SELECT f.article_id FROM sections_fts f JOIN articles a ON a.id = f.article_id "
                f"WHERE sections_fts MATCH ?{dsql} ORDER BY bm25(sections_fts, 2, 1) LIMIT ?",
                [q_all, *dargs, limit * 3]).fetchall()
            for r in rows:
                if r[0] not in ranked:
                    ranked[r[0]] = 2 / (60 + len(ranked))
        art = self.db.execute(
            f"SELECT f.article_id FROM articles_fts f JOIN articles a ON a.id = f.article_id "
            f"WHERE articles_fts MATCH ?{dsql} ORDER BY bm25(articles_fts, 8, 4, 4, 2, 6) LIMIT ?",
            [q, *dargs, limit * 2]).fetchall()
        for rank, r in enumerate(art):
            ranked[r[0]] = ranked.get(r[0], 0) + 1 / (60 + rank)
        secs = self.db.execute(
            f"SELECT f.article_id, f.section_id FROM sections_fts f JOIN articles a ON a.id = f.article_id "
            f"WHERE sections_fts MATCH ?{dsql} ORDER BY bm25(sections_fts, 2, 1) LIMIT ?",
            [q, *dargs, limit * 6]).fetchall()
        best_sections: dict[str, list[str]] = {}
        seen_rank = 0
        for r in secs:
            if r[0] not in best_sections:
                ranked[r[0]] = ranked.get(r[0], 0) + 1 / (60 + seen_rank)
                seen_rank += 1
            best_sections.setdefault(r[0], []).append(r[1])
        out = []
        for aid, score in sorted(ranked.items(), key=lambda x: -x[1])[:limit]:
            a = self.article(aid)
            if a:
                a["score"] = score
                a["sections"] = best_sections.get(aid, [])[:3]
                out.append(a)
        return out

    def entities_in(self, text: str) -> list[dict]:
        """Known entities named in a question (keywords.yml names + any name in the index)."""
        ids = []
        if self.finder:
            for e in self.finder.find(text):
                row = self.db.execute("SELECT id FROM entities WHERE name = ?", (e.name,)).fetchone()
                if row:
                    ids.append(row[0])
        low = f" {text.lower()} "
        for r in self.db.execute("SELECT id, name FROM entities WHERE kind IN ('named', 'circular', 'scam identifier') "
                                 "AND length(name) >= 4 "
                                 "UNION ALL SELECT entity_id, key FROM aliases WHERE length(key) >= 3"):
            if re.search(rf"(?<!\w){re.escape(r['name'].lower())}(?!\w)", low) and r["id"] not in ids \
                    and self.db.execute("SELECT 1 FROM entities WHERE id = ?", (r["id"],)).fetchone():
                ids.append(r["id"])
        hubs = self._hubs()
        return [dict(r, hub=i in hubs) for i in ids
                for r in [self.db.execute("SELECT * FROM entities WHERE id=?", (i,)).fetchone()]]

    def entity_articles(self, entity_ids: list[int], dates=None, limit: int | None = 15,
                        newest: bool = False) -> list[dict]:
        """Articles naming these entities. By mention count, unless `newest`.
        `limit` None returns every match."""
        if not entity_ids:
            return []
        dsql, dargs = self._date_sql(dates)
        marks = ",".join("?" * len(entity_ids))
        order = "a.date DESC, a.id" if newest else "hits DESC, a.date DESC"
        sql = (f"SELECT a.*, COUNT(*) hits FROM mentions m JOIN articles a ON a.id = m.article_id "
               f"WHERE m.entity_id IN ({marks}){dsql} GROUP BY a.id ORDER BY {order}")
        args: list = [*entity_ids, *dargs]
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        rows = self.db.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def relations_about(self, entity_ids: list[int], dates=None, limit: int = 30) -> list[dict]:
        """Relations with one of these entities on either side (the graph's direct links)."""
        if not entity_ids:
            return []
        dsql, dargs = self._date_sql(dates)
        marks = ",".join("?" * len(entity_ids))
        rows = self.db.execute(
            f"SELECT r.article_id, s.name subject, r.relation, o.name object, r.detail, a.date, a.title "
            f"FROM relations r JOIN entities s ON s.id = r.subject_id JOIN entities o ON o.id = r.object_id "
            f"JOIN articles a ON a.id = r.article_id "
            f"WHERE (r.subject_id IN ({marks}) OR r.object_id IN ({marks})){dsql} ORDER BY a.date DESC LIMIT ?",
            [*entity_ids, *entity_ids, *dargs, limit]).fetchall()
        return [dict(r) for r in rows]

    def relations_in(self, article_ids: list[str]) -> list[dict]:
        if not article_ids:
            return []
        marks = ",".join("?" * len(article_ids))
        rows = self.db.execute(
            f"SELECT r.article_id, s.name subject, r.relation, o.name object, r.detail FROM relations r "
            f"JOIN entities s ON s.id = r.subject_id JOIN entities o ON o.id = r.object_id "
            f"WHERE r.article_id IN ({marks})", article_ids).fetchall()
        return [dict(r) for r in rows]

    def neighbours(self, entity_ids: list[int], limit: int = 8) -> list[dict]:
        """Entities one step away: linked by a relation, or named together in
        at least two articles. Very common entities are left out."""
        if not entity_ids:
            return []
        hubs = self._hubs()
        marks = ",".join("?" * len(entity_ids))
        scores: dict[int, float] = {}
        for r in self.db.execute(
                f"SELECT subject_id a, object_id b FROM relations WHERE subject_id IN ({marks}) OR object_id IN ({marks})",
                [*entity_ids, *entity_ids]):
            other = r["b"] if r["a"] in entity_ids else r["a"]
            scores[other] = scores.get(other, 0) + 2
        for r in self.db.execute(
                f"SELECT m2.entity_id other, COUNT(*) n FROM mentions m1 JOIN mentions m2 "
                f"ON m1.article_id = m2.article_id AND m2.entity_id NOT IN ({marks}) "
                f"WHERE m1.entity_id IN ({marks}) GROUP BY m2.entity_id HAVING n >= 2",
                [*entity_ids, *entity_ids]):
            scores[r["other"]] = scores.get(r["other"], 0) + r["n"]
        best = [i for i, _ in sorted(scores.items(), key=lambda x: -x[1]) if i not in hubs and i not in entity_ids]
        return [dict(self.db.execute("SELECT * FROM entities WHERE id=?", (i,)).fetchone()) for i in best[:limit]]

    def best_sections(self, aid: str, question: str, names: list[str] = (), n: int = 3) -> list[dict]:
        """The article's passages that best match the question (or its first ones)."""
        q = fts_query(question, names)
        rows = []
        if q:
            rows = self.db.execute(
                "SELECT s.* FROM sections_fts f JOIN sections s ON s.id = f.section_id "
                "WHERE sections_fts MATCH ? AND f.article_id = ? ORDER BY bm25(sections_fts, 2, 1) LIMIT ?",
                (q, aid, n)).fetchall()
        if not rows:
            rows = self.db.execute("SELECT * FROM sections WHERE article_id = ? ORDER BY n LIMIT ?", (aid, n)).fetchall()
        return sorted((dict(r) for r in rows), key=lambda r: r["n"])

    # ----- outputs for the wiki -----
    _DAY_SQL = ("CASE WHEN date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*' "
                "THEN substr(date, 1, 10) ELSE 'undated' END")

    def day_counts(self) -> dict[str, dict]:
        """day -> {"articles": n, "topics": {topic: n}, "from": .., "to": ..}."""
        out: dict[str, dict] = {}
        for r in self.db.execute(f"SELECT {self._DAY_SQL} d, topic, COUNT(*) n FROM articles GROUP BY d, topic"):
            day = out.setdefault(r["d"], {"articles": 0, "topics": {}})
            day["articles"] += r["n"]
            day["topics"][r["topic"]] = r["n"]
        return out

    def day_node(self, day: str) -> dict:
        """One day of the PageIndex tree: day -> domain -> topic -> story -> article."""
        tree = self.build_tree(day=day)["root"]
        return {"id": f"day-{day}", "kind": "day", "title": period_title(day), "summary": tree["summary"],
                "article_count": tree["article_count"],
                "date_range": {"from": day, "to": day} if day != "undated" else None,
                "children": tree["children"]}

    def month_outline(self, month: str) -> list[dict]:
        """A month's domains and, under each, its subjects (the model's topics,
        kept free of duplicates by wiki_update), without the stories: each
        subject says on which days it appears, so only those day files need
        opening."""
        rows = self.db.execute(
            f"SELECT DISTINCT p.domain, a.topic, {self._DAY_SQL.replace('date', 'a.date')} d, a.id, a.title, a.date "
            f"FROM places p JOIN articles a ON a.id = p.article_id "
            f"WHERE {self._DAY_SQL.replace('date', 'a.date')} LIKE ? ORDER BY a.date DESC",
            (f"{month}%" if month != "undated" else "undated",)).fetchall()
        domains: dict[str, dict[str, dict]] = {}
        for r in rows:
            t = domains.setdefault(r["domain"], {}).setdefault(r["topic"], {"days": {}, "titles": []})
            t["days"][r["d"]] = t["days"].get(r["d"], 0) + 1
            if len(t["titles"]) < 3 and r["title"][:90] not in t["titles"]:
                t["titles"].append(r["title"][:90])     # newest headlines; keeps month files small
        out = []
        for d, topics in sorted(domains.items()):
            kids = []
            for t, info in sorted(topics.items(), key=lambda x: -sum(x[1]["days"].values())):
                days = sorted(info["days"])
                n = sum(info["days"].values())
                kids.append({
                    "id": f"{month}-topic-{slug(d)}-{slug(t)}", "kind": "topic", "title": t, "domain": d,
                    "summary": f"{n} article(s) on {len(days)} day(s): " + " | ".join(info["titles"]),
                    "article_count": n,
                    "date_range": {"from": days[0], "to": days[-1]} if days[0] != "undated" else None,
                    "days": days,
                    "files": ["/".join(day_parts(x)) + ".json" for x in days],
                })
            total = sum(k["article_count"] for k in kids)
            out.append({"id": f"{month}-domain-{slug(d)}", "kind": "domain", "title": d,
                        "summary": f"{total} articles: " + ", ".join(f"{k['title']} ({k['article_count']})"
                                                                    for k in kids[:12]),
                        "article_count": total, "children": kids})
        return out

    def build_tree(self, dates=None, day: str | None = None) -> dict:
        """PageIndex tree: domain -> topic -> story -> article (for one day if
        `day` is given). An article can appear under more than one domain or
        topic. No passages here: those come from the articles."""
        dsql, dargs = self._date_sql(dates)
        pre = f"{day}-" if day else ""
        if day:
            dsql += f" AND {self._DAY_SQL.replace('date', 'a.date')} = ?"
            dargs = [*dargs, day]
        rows = self.db.execute(
            f"SELECT p.domain, p.topic AS place_topic, a.* FROM places p JOIN articles a ON a.id = p.article_id "
            f"WHERE 1=1{dsql} ORDER BY p.domain, p.topic, a.story_id, a.date DESC", dargs).fetchall()
        stories = {r["id"]: dict(r) for r in self.db.execute("SELECT * FROM stories")}
        ents: dict[str, list[str]] = {}
        for r in self.db.execute("SELECT m.article_id, e.name FROM mentions m JOIN entities e ON e.id = m.entity_id"):
            ents.setdefault(r[0], []).append(r[1])
        links: dict[str, list[dict]] = {}
        for r in self.db.execute("SELECT l.* FROM links l JOIN articles o ON o.id = l.other_id"):
            links.setdefault(r["article_id"], []).append({"type": r["type"], "to": r["other_id"], "why": r["why"]})
            links.setdefault(r["other_id"], []).append({"type": f"{r['type']} (from)", "to": r["article_id"],
                                                        "why": r["why"]})
        tree: dict[str, dict[str, dict[int, list[dict]]]] = {}
        for r in rows:
            tree.setdefault(r["domain"], {}).setdefault(r["place_topic"], {}).setdefault(r["story_id"], []).append(dict(r))

        def span(items):
            ds = sorted(i["date"] for i in items if i.get("date"))
            return {"from": ds[0], "to": ds[-1]} if ds else None

        domains = []
        for d, topics in sorted(tree.items()):
            topic_nodes = []
            all_d = {a["id"] for t in topics.values() for s in t.values() for a in s}
            for t, sts in sorted(topics.items()):
                story_nodes = []
                for sid, arts in sorted(sts.items(), key=lambda x: max(a["date"] for a in x[1]), reverse=True):
                    st = stories.get(sid, {"title": arts[0]["title"]})
                    story_nodes.append({
                        "id": f"{pre}story-{slug(d)}-{slug(t)}-{sid}", "kind": "story", "title": clean(st["title"]),
                        "summary": f"{len(arts)} article(s): " + " | ".join(a["title"] for a in arts[:4]),
                        "date_range": span(arts), "article_count": len(arts),
                        "children": [{
                            "id": a["id"], "kind": "article", "title": a["title"], "summary": a["summary"],
                            "date": a["date"], "source": a["source"], "url": a["url"], "raw": a["raw"],
                            "topic": a["topic"],
                            "entities": ents.get(a["id"], [])[:12],
                            "links": links.get(a["id"], [])[:8],
                        } for a in arts],
                    })
                n_t = len({a["id"] for s in sts.values() for a in s})
                topic_nodes.append({
                    "id": f"{pre}topic-{slug(d)}-{slug(t)}", "kind": "topic", "title": t,
                    "summary": f"{len(story_nodes)} stories, {n_t} articles: "
                               + ", ".join(s["title"][:60] for s in story_nodes[:10]),
                    "date_range": span([a for s in sts.values() for a in s]), "article_count": n_t,
                    "children": story_nodes,
                })
            domains.append({
                "id": f"{pre}domain-{slug(d)}", "kind": "domain", "title": d,
                "summary": f"{len(all_d)} articles: " + ", ".join(
                    f"{n['title']} ({n['article_count']})" for n in sorted(topic_nodes, key=lambda n: -n["article_count"])[:12]),
                "date_range": span([a for t in topics.values() for s in t.values() for a in s]),
                "article_count": len(all_d), "children": topic_nodes,
            })
        total = len({r["id"] for r in rows})
        return {"format": "finance-news-pageindex-v2", "generated_by": "wiki_update.py",
                "root": {"id": "news-root", "kind": "root", "title": "Finance and fintech news",
                         "summary": f"{total} articles; navigate by domain, topic, story, then article.",
                         "article_count": total, "children": domains}}

    def entity_graph(self, min_articles: int = 1) -> dict:
        """Entities and how they connect: model-reported relations, and
        names that appear together in at least two articles."""
        nodes = [dict(r) for r in self.db.execute(
            "SELECT e.id, e.name, e.kind, COUNT(m.article_id) articles, MAX(a.date) last_seen "
            "FROM entities e JOIN mentions m ON m.entity_id = e.id JOIN articles a ON a.id = m.article_id "
            "GROUP BY e.id HAVING articles >= ? ORDER BY articles DESC", (min_articles,))]
        rel = [dict(r) for r in self.db.execute(
            "SELECT s.name source, r.relation, o.name target, COUNT(*) articles, MAX(a.date) last_seen, "
            "GROUP_CONCAT(a.raw, '|') raws, GROUP_CONCAT(r.detail, '|') details "
            "FROM relations r JOIN entities s ON s.id = r.subject_id "
            "JOIN entities o ON o.id = r.object_id JOIN articles a ON a.id = r.article_id "
            "GROUP BY s.id, r.relation, o.id ORDER BY articles DESC, last_seen DESC")]
        hubs = self._hubs()
        co = [dict(r) for r in self.db.execute(
            "SELECT e1.name source, e2.name target, COUNT(*) articles FROM mentions m1 "
            "JOIN mentions m2 ON m1.article_id = m2.article_id AND m1.entity_id < m2.entity_id "
            "JOIN entities e1 ON e1.id = m1.entity_id JOIN entities e2 ON e2.id = m2.entity_id "
            f"WHERE m1.entity_id NOT IN ({','.join(map(str, hubs)) or 0}) "
            f"AND m2.entity_id NOT IN ({','.join(map(str, hubs)) or 0}) "
            "GROUP BY m1.entity_id, m2.entity_id HAVING articles >= 2 ORDER BY articles DESC LIMIT 500")]
        for r in rel:
            r["raws"] = sorted(set((r.get("raws") or "").split("|")))[:10]
            r["details"] = [d for d in dict.fromkeys((r.get("details") or "").split("|")) if d][:5]
        return {"format": "finance-news-entity-graph-v2", "generated_by": "wiki_update.py",
                "relation_types": RELATION_TYPES,
                "nodes": nodes, "relations": rel, "co_mentions": co}
