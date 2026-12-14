"""Answer questions from the local news archive (graph RAG, all local).

    python wiki_query.py "What did RBI say about AI agents in payments?"
    python wiki_query.py --show-candidates "PhonePe IPO this week"

How an answer is found:
  1. Dates and names in the question: "this week", "since 1 December",
     "PhonePe", "RBI" ... (no model needed).
  2. Candidate articles, structure first:
       a. the entity graph: articles naming those organisations/people, the
          relations reported about them, and names one step away;
       b. a walk down the PageIndex tree, newest first: months are opened
          from the latest backwards (older ones only while more is needed),
          and inside a month the model chooses domain -> subject -> story;
          with dates in the question, only those days are read;
       c. only if those names find fewer than eight articles: full-text
          search (SQLite FTS5), also used if the model pick fails.
  3. The model picks up to eight articles from that title list.
     If the question names a date or period and nothing there is relevant,
     the most recent earlier articles are used instead, and the answer says so.
  4. A long article: the model chooses which sections to read. Full-text
     passage search is only used if that call fails. The model then answers,
     citing [1], [2] ...
About 8 model calls per question at most.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from crawler import config as config_mod  # noqa: E402
from crawler.entities import EntityFinder  # noqa: E402
import newsindex  # noqa: E402
import wiki_update  # noqa: E402

MAX_CHILDREN = 3          # branches the model may open at each tree level
MAX_TREE_CALLS = 8        # model calls spent walking the tree (years and months with
                          # three or fewer children open without a call)
MAX_SHORTLIST = 40        # candidates shown to the model for the final pick
OPENING_SECTIONS = 2              # always read the first pieces of a long document (scope, status, start date)
SECTIONS_PER_ARTICLE = 6          # pieces of one long document sent to the model (about 2,400 characters each)
MAX_CHARS_PER_ARTICLE = 16000     # the model is hosted locally: only its context window limits this

SELECT_SCHEMA = {
    "type": "object",
    "properties": {"selected_ids": {"type": "array", "items": {"type": "string"}}},
    "required": ["selected_ids"],
}
MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september",
     "october", "november", "december"], 1)}
MONTHS.update({m[:3]: i for m, i in list(MONTHS.items())})
MONTHS["sept"] = 9


# ---------- dates in the question ----------
def _month_range(year: int, month: int) -> tuple[dt.date, dt.date]:
    first = dt.date(year, month, 1)
    nxt = dt.date(year + (month == 12), month % 12 + 1, 1)
    return first, nxt - dt.timedelta(days=1)


def _one_date(text: str, today: dt.date) -> tuple[dt.date, dt.date] | None:
    """A single date or month written in text -> (first day, last day)."""
    t = text.lower()
    m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", t)
    if m:
        d = dt.date(int(m[1]), int(m[2]), int(m[3]))
        return d, d
    mon = "|".join(sorted(MONTHS, key=len, reverse=True))
    m = (re.search(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({mon})\.?(?:,?\s+(\d{{4}}))?\b", t)
         or re.search(rf"\b({mon})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?\b", t))
    if m:
        a, b, year = m.groups()
        day, month = (int(a), MONTHS[b]) if a.isdigit() else (int(b), MONTHS[a])
        year = int(year) if year else today.year
        try:
            d = dt.date(year, month, day)
        except ValueError:
            return None
        if d > today and not m.group(3):
            d = d.replace(year=year - 1)
        return d, d
    m = re.search(rf"\b({mon})\.?(?:\s+(\d{{4}}))?\b", t)
    if m and (m.group(1) != "may" or m.group(2)):   # "may" alone is usually a verb
        month = MONTHS[m.group(1)]
        year = int(m.group(2)) if m.group(2) else (today.year if month <= today.month else today.year - 1)
        return _month_range(year, month)
    return None


def parse_dates(question: str, today: dt.date | None = None) -> tuple[str, str] | None:
    """Time words in the question -> (from, to) as YYYY-MM-DD, or None."""
    today = today or dt.date.today()
    q = question.lower()
    rng = None
    if re.search(r"\btoday\b", q):
        rng = today, today
    elif re.search(r"\byesterday\b", q):
        rng = today - dt.timedelta(days=1), today - dt.timedelta(days=1)
    elif m := re.search(r"\b(?:last|past)\s+(\d{1,3})\s+days?\b", q):
        rng = today - dt.timedelta(days=int(m[1])), today
    elif m := re.search(r"\b(?:last|past)\s+(\d{1,2})\s+weeks?\b", q):
        rng = today - dt.timedelta(weeks=int(m[1])), today
    elif re.search(r"\b(?:this|past|last)\s+week\b", q):
        rng = today - dt.timedelta(days=7), today
    elif re.search(r"\bthis\s+month\b", q):
        rng = today.replace(day=1), today
    elif re.search(r"\b(?:last|previous)\s+month\b", q):
        prev = today.replace(day=1) - dt.timedelta(days=1)
        rng = _month_range(prev.year, prev.month)
    elif m := re.search(r"\b(?:since|after|from)\s+(.{3,30}?)(?:[?.,;]|\band\b|$)", q):
        start = _one_date(m[1], today)
        if start:
            rng = start[0], today
    if rng is None:
        rng = _one_date(q, today)
    return (str(rng[0]), str(rng[1])) if rng else None


# ---------- the model ----------
def _request_json(url: str, model: str, num_ctx: int, system: str, user: str,
                  think: bool | str, schema: dict, num_predict: int) -> dict:
    response = requests.post(f"{url}/api/chat", timeout=600, json={
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "format": schema,
        "stream": False,
        "think": think,
        "options": {**wiki_update.MODEL_OPTIONS, "num_ctx": num_ctx, "num_predict": num_predict},
    })
    response.raise_for_status()
    result = json.loads(response.json()["message"]["content"])
    if not isinstance(result, dict):
        raise ValueError("Ollama returned a non-object JSON response")
    return result


def make_chooser(url: str, model: str, num_ctx: int, think: bool | str):
    """chooser(question, parent, children, limit) -> child ids, best first.
    A bad reply is retried once; unknown ids are dropped; if the model
    still fails, the first `limit` children (already ranked) are used."""
    def choose(query: str, parent: dict, children: list[dict], limit: int) -> list[str]:
        if not children or limit <= 0:
            return []
        options = [{
            "id": c["id"], "kind": c.get("kind"),
            "title": str(c.get("title") or "")[:160],
            "summary": str(c.get("summary") or "")[:320],
            "date": c.get("date") or (c.get("date_range") or {}).get("to"),
            "articles": c.get("article_count"),
            "headline_only": c.get("partial") or None,
            "found_by": c.get("reasons") or None,
            "names": (c.get("entities") or [])[:8] or None,
        } for c in children]
        user = (f"Question: {query}\nCurrent node: {parent.get('title')} - {parent.get('summary', '')}\n"
                f"Choose up to {limit} ids most likely to contain evidence for answering the question, "
                "best first. Prefer the most recent items when several cover the same matter, and full "
                "articles over headline-only ones. "
                "Return an empty list if none are relevant. Use only these ids:\n"
                f"{json.dumps(options, ensure_ascii=False, default=str)}")
        system = ("You navigate an index of finance news. Select relevant items, not an answer. "
                  "Judge only from the titles, summaries, dates and names shown.")
        allowed = {c["id"] for c in children}
        for attempt in range(2):
            try:
                result = _request_json(url, model, num_ctx, system, user, think, SELECT_SCHEMA, 600)
                picked = [v for v in result.get("selected_ids") or [] if isinstance(v, str) and v in allowed]
                return list(dict.fromkeys(picked))[:limit]
            except (ValueError, KeyError, json.JSONDecodeError):
                if attempt:
                    break
        return [c["id"] for c in children[:limit]]
    return choose


def pick_articles(url: str, model: str, num_ctx: int, think, question: str,
                  articles: list[dict], limit: int) -> list[str] | None:
    """Up to `limit` article ids, best first. None if both model attempts fail.

    An empty list is a real answer: none of the titles are relevant.
    """
    if not articles or limit <= 0:
        return []
    options = [{
        "id": a["id"],
        "title": str(a.get("title") or "")[:160],
        "summary": str(a.get("summary") or "")[:320],
        "date": a.get("date"),
        "headline_only": a.get("partial") or None,
    } for a in articles]
    user = (f"Question: {question}\n"
            f"Choose up to {limit} ids that contain evidence for answering the question, "
            "best first. First take the items that directly answer what was asked: for a why or "
            "how question, the articles reporting the event itself and its cause come before "
            "later follow-ups. Use dates only to choose between items that answer it equally "
            "well, and then prefer the newer one, since news gets updated. Prefer full articles "
            "over headline-only ones. "
            "Return an empty list if none are relevant. Use only these ids:\n"
            f"{json.dumps(options, ensure_ascii=False, default=str)}")
    system = ("You choose news articles that can answer a question. Select relevant items, "
              "not an answer. Judge only from the titles, summaries and dates shown.")
    allowed = {a["id"] for a in articles}
    for _attempt in range(2):
        try:
            result = _request_json(url, model, num_ctx, system, user, think, SELECT_SCHEMA, 400)
            picked = [v for v in result.get("selected_ids") or [] if isinstance(v, str) and v in allowed]
            return list(dict.fromkeys(picked))[:limit]
        except (ValueError, KeyError, json.JSONDecodeError, requests.RequestException):
            continue
    return None


# ---------- finding evidence ----------
def _prune(node: dict, dates) -> dict | None:
    """Tree without branches outside the date range."""
    if not dates:
        return node
    if node.get("kind") == "article":
        return node if dates[0] <= (node.get("date") or "")[:10] <= dates[1] else None
    if (node.get("file") or node.get("files")) and not node.get("children"):   # not loaded yet
        span = node.get("date_range") or {}
        return node if not span or (str(span.get("from")) <= dates[1] and str(span.get("to")) >= dates[0]) else None
    kids = [k for k in (_prune(c, dates) for c in node.get("children") or []) if k]
    return dict(node, children=kids) if kids else None


def _newest_first(nodes: list[dict]) -> list[dict]:
    return sorted(nodes, key=lambda n: str((n.get("date_range") or {}).get("to") or n.get("date") or ""),
                  reverse=True)


def navigate_tree(root: dict, query: str, choose, max_articles: int = 6, max_calls: int = MAX_TREE_CALLS,
                  load=None) -> list[dict]:
    """Walk down the tree, letting the model choose branches; returns article
    nodes, newest first.

    Years and months are not chosen by the model: they are opened newest
    first, one month at a time, and an older month is opened only while
    fewer than `max_articles` have been found and model calls are left.
    News is often updated, so the latest coverage is always seen first.
    Inside a month the model chooses domains, subjects and stories.
    `load(node)` gives the children of a node kept in other files."""
    found: list[dict] = []
    calls = 0

    def children_of(node: dict) -> list[dict]:
        kids = node.get("children") or []
        if not kids and (node.get("file") or node.get("files")) and load:
            kids = load(node)
        return kids

    def walk_month(start: dict) -> None:
        nonlocal calls
        queue = [start]
        while queue and calls < max_calls and len(found) < max_articles:
            parent = queue.pop(0)
            children = children_of(parent)
            if not children:
                continue
            leaf_level = all(c.get("kind") == "article" for c in children)
            limit = max_articles - len(found) if leaf_level else MAX_CHILDREN
            if len(children) <= limit:
                picked = [c["id"] for c in _newest_first(children)]
            else:
                ranked = newsindex_rank(children, query)[:60]
                picked = choose(query, parent, ranked, limit)
                calls += 1
            by_id = {c["id"]: c for c in children}
            for cid in picked:
                child = by_id.get(cid)
                if child is None:
                    continue
                if child.get("kind") == "article":
                    if child["id"] not in {a["id"] for a in found}:
                        found.append(child)
                else:
                    queue.append(child)

    def walk_period(node: dict) -> None:
        for kid in _newest_first(children_of(node)):
            if calls >= max_calls or len(found) >= max_articles:
                return
            if kid.get("kind") in ("root", "year"):
                walk_period(kid)
            else:
                walk_month(kid)

    if root.get("kind") in ("root", "year"):
        walk_period(root)
    else:
        walk_month(root)
    return found[:max_articles]


def newsindex_rank(nodes: list[dict], query: str) -> list[dict]:
    """Cheap word-overlap ranking so the model sees the likeliest nodes first."""
    q = newsindex._stems(query)

    def overlap(n):
        text = " ".join(str(n.get(k) or "") for k in ("title", "summary")) + " " + " ".join(n.get("entities") or [])
        return len(q & newsindex._stems(text))
    newest = sorted(nodes, key=lambda n: str((n.get("date_range") or {}).get("to") or n.get("date") or ""),
                    reverse=True)
    return sorted(newest, key=overlap, reverse=True)   # stable: newest first among equals


def gather(idx: newsindex.NewsIndex, tree: dict | None, question: str, dates, choose,
           use_tree: bool = True, enough: int = 8, load=None) -> tuple[dict[str, dict], list[dict], list[dict]]:
    """Candidate articles (id -> article with reasons), names in the
    question, and graph facts about them. The graph and the tree come first;
    full-text search is only a fallback when they find fewer than `enough`."""
    names = idx.entities_in(question)
    # Very common names (RBI, NPCI, UPI ...) match half the archive; use the
    # specific ones when the question has any.
    specific = [e for e in names if not e.get("hub")] or names
    weight = 1.0 if any(not e.get("hub") for e in names) else 0.3
    ids = [e["id"] for e in specific]
    cands: dict[str, dict] = {}

    def add(article: dict, reason: str, score: float):
        c = cands.setdefault(article["id"], {**article, "reasons": [], "score": 0.0})
        if reason not in c["reasons"]:
            c["reasons"].append(reason)
        c["score"] += score

    # Articles that name the question's entities. Titles that share the
    # question's words come first, then newer ones, and only then the cap.
    # This is not a search of the rest of the archive.
    named = idx.entity_articles(ids, dates, limit=None, newest=True)
    for a in rank_named(named, question):
        overlap = len(newsindex._stems(question) & newsindex._stems(a.get("title") or ""))
        add(a, "names: " + ", ".join(e["name"] for e in specific[:3]), weight + overlap)
    facts = idx.relations_about(ids, dates, limit=30)
    if use_tree and tree:
        pruned = _prune(tree["root"], dates)
        if pruned:
            for node in navigate_tree(pruned, question, choose, load=load):
                a = idx.article(node["id"])
                if a:
                    add(a, "PageIndex tree", 1.0)
    # A follow-up is noted only when it already names the question's
    # entities, so an unrelated story cannot enter the list by score.
    for link in idx.links_of(list(cands)):
        if link["article_id"] in cands and link["other_id"] in cands:
            add(cands[link["article_id"]], f"linked article: {link['type']}", 0.0)
    if len(cands) < enough:
        for rank, a in enumerate(idx.search(question, [e["name"] for e in names], dates, limit=25)):
            add(a, "keyword search (fallback)", 0.6 / (1 + rank * 0.15))
    return cands, names, facts


def rank_named(articles: list[dict], question: str, limit: int = MAX_SHORTLIST) -> list[dict]:
    """Articles that already name the question's entities: more question words
    in the title first, then newer. Not a search of the rest of the archive."""
    words = newsindex._stems(question)      # 'suspended' also finds 'suspends', 'suspension'
    ranked = sorted(articles, key=lambda a: (
        len(words & newsindex._stems(a.get("title") or "")),
        str(a.get("date") or ""),
    ), reverse=True)
    return ranked[:limit]


def shortlist(cands: dict[str, dict], limit: int = MAX_SHORTLIST) -> list[dict]:
    """Best candidates first: several independent reasons, full text, and
    recent. News gets updated, so newer articles get a bonus over older ones
    and win ties."""
    newest = max((str(c.get("date") or "")[:10] for c in cands.values()), default="")

    def recency(c) -> float:
        try:
            age = (dt.date.fromisoformat(newest) - dt.date.fromisoformat(str(c.get("date"))[:10])).days
        except ValueError:
            return 0.0
        return 0.4 if age <= 3 else 0.25 if age <= 14 else 0.1 if age <= 60 else 0.0

    out = sorted(cands.values(), key=lambda c: str(c.get("date") or ""), reverse=True)   # ties: newest first
    out.sort(key=lambda c: -(c["score"] + 0.3 * (len(c["reasons"]) - 1) - 0.15 * c.get("partial", 0) + recency(c)))
    return out[:limit]


def _sections_of(idx, article_id: str) -> list[dict]:
    return [dict(r) for r in idx.db.execute(
        "SELECT * FROM sections WHERE article_id = ? ORDER BY n", (article_id,))]


# Headings as they appear in a document saved as one run of text. No document's own wording
# is assumed: only common shapes of a heading.
_DASHES = "\u2013\u2014:-"
_HEADING = re.compile(
    r"\b[A-Z]{3,}\s+[A-Z0-9]{1,4}\s*:\s*[A-Z][A-Z ,&/'-]{3,60}"                    # PART D: LIFECYCLE ... / CHAPTER 3: FEES
    rf"|\b[A-Z][a-z]+\s+(?:[IVXLC]{{1,6}}|\d{{1,3}}[A-Z]?)\s*[{_DASHES}]\s*[A-Z][^.\d]{{3,70}}"   # Chapter IV - Fees / Annex 2: Forms
    r"|(?<!\w)[A-Z]\. [A-Z][A-Za-z ,&/'-]{3,60}(?=\s+\d+\.)")                      # B. Contractual ... 115. (a lettered heading before a numbered paragraph)


def section_hint(body: str, start: int, end: int) -> str:
    """A few words saying what a section is about, for the model that picks sections.
    A long document saved without line breaks is cut into equal pieces that all carry
    the document's title, so the title cannot tell them apart. The headings inside
    the piece, or else its opening words, can."""
    text = " ".join(body[start:end].split())
    heads = list(dict.fromkeys(h.strip(" -") for h in _HEADING.findall(text)))
    hint = "; ".join(heads)[:220]
    return (f"{hint} | begins: " if hint else "begins: ") + text[:90]


def read_evidence(idx, base: Path, article: dict, question: str, names: list[str], budget: int,
                  url: str | None = None, model: str | None = None, num_ctx: int = 0,
                  think: bool | str = False) -> str:
    """The article text, up to `budget` characters. A long article: the model
    chooses sections. Passage search is used only if that call fails."""
    meta, body = newsindex.read_article(base / article["raw"])
    if len(body) <= budget:
        return body
    rows = _sections_of(idx, article["id"])
    # How many pieces fit. A long document always opens with its scope and status (is it
    # voluntary, who it covers, when it starts), so the first pieces are always read and the
    # model chooses the rest.
    avg = max(1, sum(int(r["end"]) - int(r["start"]) for r in rows) // len(rows)) if rows else 1
    fit = max(1, min(SECTIONS_PER_ARTICLE, budget // avg))
    opening = rows[:OPENING_SECTIONS if fit >= 5 else 1 if fit >= 3 else 0]
    rest, want = rows[len(opening):], fit - len(opening)
    chosen: list[dict] = []
    if url and model and rest and want > 0:
        distinct = len({r["title"] for r in rows}) > 1      # else every piece carries the document's title
        picked = pick_articles(url, model, num_ctx, think, question, [
            {"id": r["id"], "title": (r["title"] if distinct and r["title"] else f"Section {r['n']} of {len(rows)}"),
             "summary": section_hint(body, int(r["start"]), int(r["end"])), "date": None}
            for r in rest], want)
        if picked:
            by_id = {r["id"]: r for r in rest}
            chosen = [by_id[i] for i in picked if i in by_id]
        elif picked is None:
            chosen = idx.best_sections(article["id"], question, names, want + len(opening))
    elif want > 0:
        chosen = idx.best_sections(article["id"], question, names, want + len(opening))
    taken = {r["n"] for r in opening}
    chosen = [s for s in chosen if s["n"] not in taken][:want]
    secs = sorted(opening + chosen, key=lambda s: s["n"])      # document order
    parts, left = [], budget
    for s in secs:
        if left <= 0:
            break
        start, end = int(s["start"]), int(s["end"])
        if not (0 <= start <= end <= len(body)):
            continue  # article file changed since it was indexed
        text = body[start:end].strip()[:left]
        if text:
            parts.append(f"Section: {s['title']}\n{text}")
            left -= len(text)
    return "\n\n".join(parts) or body[:budget]


def answer_query(url: str, model: str, num_ctx: int, think, question: str,
                 material: list[str], facts: list[str], note: str = "") -> str:
    graph = ("Relations reported in these articles, and links between them (may be imprecise):\n"
             + "\n".join(facts) + "\n\n") if facts else ""
    graph = (f"Note: {note}\n\n" if note else "") + graph
    response = requests.post(f"{url}/api/chat", timeout=600, json={
        "model": model,
        "messages": [
            {"role": "system", "content": (
                "Answer the user's question using only the supplied news evidence. "
                "Cite factual claims with bracketed source numbers such as [1]. "
                "A source marked OFFICIAL is the regulator or government text. When the question "
                "asks what a circular, direction, or rule changed, answer from those official texts: "
                "name the earlier instrument, what the later one changed, and the date it takes effect "
                "when the text gives that date. A news report may supply a figure only when no official "
                "text in the evidence states it, and the citation must be the news report. "
                "Do not write a Sources list. Stop when the answer is complete. Do not repeat a sentence. "
                "If evidence is insufficient or headline-only, say so explicitly. "
                "Read every source before answering, not only the longest one. For a question about "
                "what changed or what was decided, cover each distinct change the sources report "
                "(limits, deadlines, start dates, who is covered, what was dropped), not just one "
                "part of it, and say when it takes effect. A change only one source states is still "
                "included: say it comes from that source alone. Do not say a rule is new or changed "
                "unless a source says what it was before. Say what the sources do not cover. "
                "Keep the strength of the source's own wording: where a source says \"should\", write "
                "\"should\"; where it says \"may\" or \"as appropriate\", keep that; write \"must\" or "
                "\"required\" only when the source does. "
                "Open with one sentence saying what the main source is and its status as the evidence "
                "states it: final or draft, binding or voluntary, who it applies to, when it takes "
                "effect. Leave out any of these the evidence does not state. "
                "Include conditions such as \"where appropriate\" or "
                "\"proportionate to\" when they limit a point. "
                "Write plain text for a terminal: short paragraphs, and simple lines starting with "
                "'- ' for lists. No headings, no bold, no numbered lists, no tables.")},
            {"role": "user", "content": f"Question: {question}\n\n{graph}Evidence:\n\n" + "\n\n".join(material)},
        ],
        "stream": False,
        "think": think,
        "options": {**wiki_update.MODEL_OPTIONS, "num_ctx": num_ctx, "num_predict": 1600 if not think else 4000},   # with think on, reasoning counts too
    })
    response.raise_for_status()
    text = response.json()["message"]["content"]
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Ollama returned an empty answer")
    return scrub_citations(_cut_source_list(text.strip()), material)


def _cut_source_list(answer: str) -> str:
    """The program prints the source list. Drop one the model started itself."""
    kept = []
    for line in answer.splitlines():
        if re.match(r"\s*sources\s*:?\s*$", line, re.I):
            break
        kept.append(line)
    return "\n".join(kept).strip()


_OBLIGE = re.compile(r"\b(must|shall)\b", re.I)


def _soften_must(sent: str, sources: list[str]) -> str:
    """'Must' in an answer is a claim that something is binding. If none of the cited texts
    says must or shall, the source was 'should' or 'may', so write 'should'."""
    if not _OBLIGE.search(sent) or any(_OBLIGE.search(s) for s in sources):
        return sent
    return _OBLIGE.sub(lambda m: "Should" if m.group(0)[0].isupper() else "should", sent)


def scrub_citations(answer: str, materials: list[str]) -> str:
    """Drop a sentence whose cited source does not contain its names and figures.
    An uncited sentence is kept only when those bits appear in some source."""
    kept: list[tuple[str, str]] = []                  # (whitespace before it, sentence)
    parts = re.split(r"(?<=[.!?])(\s+)", answer.strip())
    for i in range(0, len(parts), 2):
        sent = parts[i]
        gap = parts[i - 1] if i else ""
        if not sent.strip():
            continue
        cites = [int(n) for n in re.findall(r"\[(\d+)\]", sent)]
        if cites:
            sources = [materials[n - 1] for n in cites if 1 <= n <= len(materials)]
            # A figure may sit in only one of the cited texts. Keep the sentence
            # when every name and figure appears in at least one of them.
            if len(sources) != len(cites) or wiki_update._ungrounded(sent, "\n".join(sources)):
                continue
        elif wiki_update._ungrounded(sent, "\n".join(materials)):
            continue
        else:
            sources = materials
        sent = _soften_must(sent, sources)
        kept.append((gap, sent.strip()))
    # Keep the model's own line breaks (list items, paragraphs); other gaps become a space.
    text = "".join((gap if "\n" in gap else " ") * bool(n) + sent for n, (gap, sent) in enumerate(kept))
    return text or "The articles do not support a specific figure or name for this."


def load_tree(tree_dir: Path) -> dict | None:
    """The tree's top level (one node per year); the rest loads when opened."""
    try:
        tree = json.loads((tree_dir / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if tree.get("format") != wiki_update.PAGEINDEX_FORMAT:
        return None                                   # older layout: run wiki_update to rebuild
    return {"root": tree["node"]}


def make_loader(tree_dir: Path, dates):
    """load(node) -> its children, read from the tree's files only when the
    walk opens the node. A month's topic gathers its stories from the day
    files it appears in (only the days inside the question's dates)."""
    cache: dict[str, dict] = {}

    def read(rel: str) -> dict | None:
        if rel not in cache:
            try:
                cache[rel] = json.loads((tree_dir / rel).read_text(encoding="utf-8"))["node"]
            except (OSError, ValueError, KeyError):
                cache[rel] = None
        return cache[rel]

    def load(node: dict) -> list[dict]:
        if node.get("files"):
            stories: dict[str, dict] = {}
            for rel, day in zip(node["files"], node.get("days") or [None] * len(node["files"])):
                if dates and day and day != "undated" and not (dates[0] <= day <= dates[1]):
                    continue
                for d in (read(rel) or {}).get("children") or []:
                    if d.get("title") != node.get("domain"):
                        continue
                    for line in d.get("children") or []:          # the day's topics: business lines
                        for st in line.get("children") or []:
                            arts = [a for a in st.get("children") or [] if a.get("topic") == node.get("title")]
                            if not arts:
                                continue
                            key = st["id"].split("story-", 1)[-1].split("-")[-1]   # one story across days
                            have = stories.setdefault(key, dict(st, id=f"story-{key}", children=[]))
                            seen = {a["id"] for a in have["children"]}
                            have["children"] += [a for a in arts if a["id"] not in seen]
                            have["article_count"] = len(have["children"])
            out = sorted(stories.values(), key=lambda st: max((a.get("date") or "" for a in st["children"]), default=""),
                         reverse=True)
            return [x for x in ((_prune(st, dates) if dates else st) for st in out) if x]
        data = read(node["file"]) if node.get("file") else None
        data = _prune(data, dates) if (data and dates) else data
        return (data or {}).get("children") or []
    return load


# ---------- run ----------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("query", nargs="+", help="question to answer from the local news archive")
    parser.add_argument("--profile", help="hardware profile from config/settings.yml")
    parser.add_argument("--model", help="Ollama model override")
    parser.add_argument("--url", help="Ollama URL override")
    parser.add_argument("--output-dir", type=Path, help="override output_dir from settings.yml")
    parser.add_argument("--max-articles", type=int, default=8, help="articles to read (default 8)")
    parser.add_argument("--from", dest="date_from", help="only articles from this date (YYYY-MM-DD)")
    parser.add_argument("--to", dest="date_to", help="only articles up to this date (YYYY-MM-DD)")
    parser.add_argument("--no-tree", action="store_true", help="skip the tree walk (fewer model calls)")
    parser.add_argument("--show-candidates", action="store_true", help="list the shortlist and stop")
    args = parser.parse_args(argv)
    if args.max_articles < 1:
        parser.error("--max-articles must be at least 1")

    cfg = config_mod.load(ROOT)
    profile_name, profile = wiki_update.load_profile(cfg.settings, args.profile)
    model, url = args.model or profile["model"], args.url or profile["url"]
    think, num_ctx = profile.get("think", False), profile["num_ctx"]
    base = args.output_dir or cfg.path("output_dir")
    db_path, tree_dir = base / "news_index.db", base / "wiki" / "pageindex"
    if not db_path.exists():
        print("The news index is missing; run run_wiki_update.bat first.", file=sys.stderr)
        return 1
    question = " ".join(args.query)
    dates = parse_dates(question)
    if args.date_from or args.date_to:
        dates = (args.date_from or "0000-01-01", args.date_to or "9999-12-31")
    tree = load_tree(tree_dir)

    idx = newsindex.NewsIndex(db_path, EntityFinder(cfg))
    choose = make_chooser(url, model, num_ctx, think)
    try:
        use_tree = not (args.no_tree or args.show_candidates)

        def find(period):
            """Candidates for the question in `period`, and the articles the
            model chose to read. Full-text search runs only when fewer than
            eight articles name the question's entities, or the pick fails."""
            cands, names, facts = gather(idx, tree, question, period, choose, use_tree=use_tree,
                                         enough=args.max_articles, load=make_loader(tree_dir, period))
            short = shortlist(cands)
            if not short or args.show_candidates:
                return cands, names, facts, short, short[:args.max_articles]
            picked = pick_articles(url, model, num_ctx, think, question, short, args.max_articles)
            if picked is None:
                if not any("keyword search" in r for c in cands.values() for r in c["reasons"]):
                    for rank, a in enumerate(idx.search(
                            question, [e["name"] for e in names], period, limit=25)):
                        c = cands.setdefault(a["id"], {**a, "reasons": [], "score": 0.0})
                        if "keyword search (fallback)" not in c["reasons"]:
                            c["reasons"].append("keyword search (fallback)")
                        c["score"] += 0.6 / (1 + rank * 0.15)
                    short = shortlist(cands)
                chosen = short[:args.max_articles]
            else:
                by_id = {c["id"]: c for c in short}
                chosen = [by_id[i] for i in picked if i in by_id]
            return cands, names, facts, short, chosen

        cands, names, facts, short, chosen = find(dates)
        note = ""
        if dates and not chosen and dates[0] > "0001":
            # Nothing relevant on the dates asked about: the most recent earlier
            # coverage instead (newest first), and the answer says so.
            asked = dates[0] if dates[0] == dates[1] else f"{dates[0]} to {dates[1]}"
            earlier = ("0000-01-01", str(dt.date.fromisoformat(dates[0][:10]) - dt.timedelta(days=1)))
            print(f"Nothing relevant for {asked}; looking at earlier articles, newest first.")
            cands, names, facts, short, chosen = find(earlier)
            if chosen:
                note = (f"Nothing about this was found for {asked}. The sources below are the most recent "
                        f"earlier articles; say so at the start of the answer.")
            dates = earlier if chosen else dates
        print(f"Profile {profile_name}. Dates: {dates[0] + ' to ' + dates[1] if dates else 'any'}. "
              f"Names: {', '.join(e['name'] for e in names) or 'none'}. {len(cands)} candidates.\n")
        if args.show_candidates:
            for c in short:
                print(f"- {c['date']} {c['title'][:90]}{' (headline only)' if c['partial'] else ''}\n"
                      f"    {'; '.join(c['reasons'])}")
            return 0
        if not chosen:
            print("The news archive has nothing that matches this question"
                  + (" in that period or before it." if dates else "."))
            return 1
        # Newest first, so [1] is the latest word on the matter.
        chosen = sorted(chosen, key=lambda c: str(c.get("date") or ""), reverse=True)   # same day: rank order

        name_list = [e["name"] for e in names]
        # Evidence may fill about 60% of the context window (num_ctx tokens, about 3.3 characters
        # each) shared between the articles; the rest is for the question, relations and answer.
        budget = max(1500, min(MAX_CHARS_PER_ARTICLE, (num_ctx * 2) // max(len(chosen), 1)))
        material, numbers = [], {}
        for n, c in enumerate(chosen, 1):
            numbers[c["id"]] = n
            text = read_evidence(idx, base, c, question, name_list, budget, url, model, num_ctx, think)
            official = " | OFFICIAL" if re.search(
                r"\brbi\b|sebi|npci|ministry|gazette|notification|press release|pib|reserve bank",
                str(c.get("source") or ""), re.I) else ""
            material.append(f"[{n}] {c['title']} | {c['date']} | {c['source']}{official}"
                            f"{' | HEADLINE ONLY' if c['partial'] else ''} | URL: {c['url']}\n{text}")
        partial_ids = {c["id"] for c in chosen if c.get("partial")}
        rel_lines = []
        for r in idx.relations_in(list(numbers)):
            n = numbers.get(r["article_id"])
            if not n or r["article_id"] in partial_ids:
                continue
            src = material[n - 1]
            if not (wiki_update._name_in(r.get("subject") or "", src)
                    and wiki_update._name_in(r.get("object") or "", src)):
                continue
            detail = r.get("detail") or ""
            if detail and wiki_update._ungrounded(detail, src):
                detail = ""
            rel_lines.append(f"- {r['subject']} {r['relation']} {r['object']}"
                             + (f" ({detail})" if detail else "") + f" [{n}]")
            if len(rel_lines) >= 25:
                break
        rel_lines += [f"- [{numbers[x['article_id']]}] {x['type']} [{numbers[x['other_id']]}]"
                      + (f": {x['why']}" if x.get("why") else "")
                      for x in idx.links_of(list(numbers))
                      if x["article_id"] in numbers and x["other_id"] in numbers][:15]
        print(answer_query(url, model, num_ctx, think, question, material, rel_lines, note))
        print("\nSources:")
        for c in chosen:
            print(f"[{numbers[c['id']]}] {c['date']} - {c['title']} - {c['source']} - {c['raw']}")
            print(f"    found by: {'; '.join(c['reasons'])}")
            if c.get("url"):
                print(f"    {c['url']}")
        return 0
    except requests.RequestException as ex:
        print(f"Ollama request failed at {url}: {ex}", file=sys.stderr)
        return 1
    except (ValueError, KeyError, OSError) as ex:
        print(f"Could not answer query: {ex}", file=sys.stderr)
        return 1
    finally:
        idx.close()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
