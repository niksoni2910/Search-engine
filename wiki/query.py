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
          if the question asks for news of a date ("this week",
          "since 1 December", "news in March"), only those days are read;
       c. only if those names find fewer than eight articles: full-text
          search (SQLite FTS5), also used if the model pick fails.
  3. The model picks up to eight articles from that title list.
     If the question asks for news of a date or period and nothing there is relevant,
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
import math
import re
import sys
import time
from collections import deque
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crawler import config as config_mod  # noqa: E402
from crawler import logs  # noqa: E402
from crawler.entities import EntityFinder  # noqa: E402
from wiki import guardrails, meaning, newsindex, replycache  # noqa: E402
from wiki import update as wiki_update  # noqa: E402
from wiki.clarify import (brief, clarification, clarification_text, clean_terms, complete_question, covers,  # noqa: E402,F401
                          rewrite_terms, similar_stories)
from wiki.model import TIMEOUT, request_json as _request_json  # noqa: E402
from wiki.typewriter import Typewriter  # noqa: E402

QLOG = logs.get("questions")

MAX_CHILDREN = 3          # branches the model may open at each tree level
MAX_TREE_CALLS = 4        # model calls spent walking the tree (years and months with
                          # three or fewer children open without a call)
MAX_SHORTLIST = 25        # candidates shown to the model for the final pick
MAX_SUBJECTS = 8          # subjects the model may open in a month, chosen across all areas at once
SUBJECTS_SHOWN = 100      # subjects it chooses them from
TREE_PLACES = 5           # of those, kept for what the tree walk found, however name matches score
TITLE_POINTS_CAP = 2.0    # most points shared title words can add, so they don't drown the other signals
OPENING_CHARS = 4800              # always read the start of a long document (scope, status, start date)
SECTION_CHARS_PER_ARTICLE = 40000  # most text of one long document sent to the model, whatever size its sections are
MODEL_PICKS_SECTIONS = True      # True: one more model call per long document to choose its sections (slower)
MAX_CHARS_PER_ARTICLE = 40000     # the model is hosted locally: in practice its context window (num_ctx * 2 characters, shared) limits this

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


def _span(first: str, last: str, today: dt.date) -> tuple[dt.date, dt.date] | None:
    """"5 and 8 December", "1 December to 8 December": the first date may leave out the month."""
    end = _one_date(last, today)
    if not end:
        return None
    start = _one_date(first, today)
    if not start and re.fullmatch(r"\s*\d{1,2}(?:st|nd|rd|th)?\s*", first):
        mon = "|".join(sorted(MONTHS, key=len, reverse=True))
        tail = re.search(rf"\b(?:{mon})\b\.?(?:,?\s+\d{{4}})?", last.lower())
        start = _one_date(f"{first.strip()} {tail.group(0)}", today) if tail else None
    if not start or start[0] > end[1]:
        return None
    return start[0], end[1]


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
    elif m := re.search(r"\b(?:between|from)\s+(.{1,22}?)\s+(?:and|to|till|until|through)\s+(.{3,30}?)(?:[?.,;]|$)", q):
        rng = _span(m[1], m[2], today)
    elif m := re.search(r"\b(before|until|till|up to)\s+(.{3,30}?)(?:[?.,;]|\band\b|$)", q):
        end = _one_date(m[2], today)
        if end:       # everything up to it: the start is the "no lower limit" date used for earlier coverage
            rng = dt.date(1, 1, 1), (end[0] - dt.timedelta(days=1) if m[1] == "before" else end[1])
    elif m := re.search(r"\b(?:since|after|from)\s+(.{3,30}?)(?:[?.,;]|\band\b|$)", q):
        start = _one_date(m[1], today)
        if start:
            rng = start[0], today
    if rng is None:
        rng = _one_date(q, today)
    if not rng:
        return None
    return ("0000-01-01" if rng[0].year == 1 else str(rng[0])), str(rng[1])   # 0000-01-01: no lower limit


def publication_dates(question: str, today: dt.date | None = None) -> tuple[str, str] | None:
    """The parse_dates() range, only when the wording is about when the news came out.

    A data month, a due date or a start date is not the publication date ("trade deficit in October" is
    published in November), so filtering on it would drop the right articles. Such dates stay in the
    question for the model to read, and nothing is filtered."""
    today = today or dt.date.today()
    rng = parse_dates(question, today)
    if rng is None or rng[0] > str(today):
        return None
    q = question.lower()
    mon = "|".join(sorted(MONTHS, key=len, reverse=True))
    date = rf"(?:the\s+)?(?:\d{{4}}-\d\d-\d\d|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{mon})\b|(?:{mon})\b)"
    news = r"(?:news|headlines|coverage|articles?|stories|updates)"
    if (re.search(r"\b(?:today|yesterday)\b|\b(?:this|past|last)\s+(?:week|month)\b|\bprevious\s+month\b"
                  r"|\b(?:last|past)\s+\d{1,3}\s+(?:days?|weeks?)\b", q)
            or re.search(rf"\bsince\s+{date}", q)
            or re.search(rf"\b(?:{news}|published|reported|happened)\s+(?:between\s+.{{1,20}}?\s+and|from\s+.{{1,20}}?\s+(?:to|till|until)"
                         rf"|(?:before|until|till))\s+{date}", q)
            or re.search(rf"\b(?:{news}|published|reported|happened)\s+(?:in|on|from|since|after|during|dated)\s+{date}", q)
            or re.search(rf"(?:{date})(?:,?\s+\d{{4}})?(?:'s)?\s+{news}\b", q)):
        return rng
    return None


# ---------- the model ----------
SUMMARY_CHARS = 160           # of each option's summary shown to the model that chooses


def option_lines(options: list[dict], summary_chars: int = SUMMARY_CHARS) -> str:
    """The options to choose from, one plain line each: "id | date | title | summary | extras". Empty
    fields are left out. Far fewer tokens than a JSON object per option, so the model reads less."""
    def clean_(v) -> str:
        return " ".join(str(v).replace("|", "/").split())

    lines = []
    for o in options:
        parts = [o["id"], str(o.get("date") or "-"), clean_(o.get("title") or "")]
        if o.get("summary"):
            parts.append(clean_(o["summary"])[:summary_chars])
        if o.get("kind") and o["kind"] != "article":
            parts.append(f"{o['kind']}, {o['articles']} articles" if o.get("articles") else str(o["kind"]))
        if o.get("linked"):
            parts.append("linked: " + clean_("; ".join(map(str, o["linked"]))))
        lines.append(" | ".join(parts))
    return "\n".join(lines)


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
        } for c in children]
        user = (f"Question: {query}\nCurrent node: {parent.get('title')} - {parent.get('summary', '')}\n"
                f"Choose up to {limit} ids most likely to contain evidence for answering the question, "
                "best first. Prefer the most recent items when several cover the same matter. "
                "Return an empty list if none are relevant. Use only these ids:\n"
                f"{option_lines(options)}")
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
                  articles: list[dict], limit: int, links: dict[str, list[str]] | None = None,
                  extra: str = "", summary_chars: int = SUMMARY_CHARS) -> list[str] | None:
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
        "linked": (links or {}).get(a["id"]) or None,
    } for a in articles]
    user = (f"Question: {question}\n"
            f"Choose up to {limit} ids that contain evidence for answering the question, "
            "best first. If the question compares versions, periods or stages (a draft and its final "
            "text, an earlier and a later report, before and after), choose one item for each side, "
            "even when their titles are alike; an item's linked field names the listed item it follows "
            "up or updates. First take the items that directly answer what was asked: for a why or "
            "how question, the articles reporting the event itself and its cause come before "
            "later follow-ups. Use dates only to choose between items that answer it equally "
            "well, and then prefer the newer one, since news gets updated. "
            f"{extra}"
            "Return an empty list if none are relevant. Use only these ids:\n"
            f"{option_lines(options, summary_chars)}")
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


def _subjects(areas: list[dict]) -> list[dict]:
    """A month's subjects from all its areas, one node per subject. An area is too broad to choose by: it
    holds hundreds of subjects and only its biggest few fit in its summary."""
    merged: dict[str, dict] = {}
    for area in areas:
        for t in area.get("children") or []:
            have = merged.get(t.get("title"))
            if have is None:
                merged[t.get("title")] = dict(t, domains=[t.get("domain")])
                continue
            days = dict(zip(have.get("days") or [], have.get("files") or []))
            days.update(zip(t.get("days") or [], t.get("files") or []))
            have["days"], have["files"] = sorted(days), [days[d] for d in sorted(days)]
            have["domains"] = have["domains"] + [t.get("domain")]
    return list(merged.values())


def _rank_subjects(nodes: list[dict], query: str) -> list[dict]:
    """Subjects whose name or headlines hold more of the question's telling words first, then newer."""
    texts = [f"{n.get('title') or ''} {n.get('summary') or ''}" for n in nodes]
    weights = word_weights(texts)
    scored = [(title_overlap(query, t, weights), str((n.get("date_range") or {}).get("to") or ""), i)
              for i, (n, t) in enumerate(zip(nodes, texts))]
    return [nodes[i] for _, _, i in sorted(scored, reverse=True)]


def navigate_tree(root: dict, query: str, choose, max_articles: int = 6, max_calls: int = MAX_TREE_CALLS,
                  load=None) -> list[dict]:
    """Walk down the tree, letting the model choose branches; returns article
    nodes, newest first.

    Years and months are not chosen by the model: they are opened newest
    first, one month at a time, and an older month is opened only while
    fewer than `max_articles` have been found and model calls are left.
    News is often updated, so the latest coverage is always seen first.
    Inside a month the model chooses subjects, from all areas at once, then stories. Once its
    calls are used up, the branches already chosen are still opened; where
    one has too many children, the ones sharing most words are taken.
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
        while queue and len(found) < max_articles:
            parent = queue.pop(0)
            children = children_of(parent)
            if not children:
                continue
            by_subject = parent.get("kind") == "month" and all(
                c.get("kind") == "domain" and all(t.get("kind") == "topic" for t in c.get("children") or [])
                and c.get("children") for c in children)
            if by_subject:
                children = _subjects(children)
            rank = _rank_subjects if by_subject else newsindex_rank
            most, shown = (MAX_SUBJECTS, SUBJECTS_SHOWN) if by_subject else (MAX_CHILDREN, 60)
            leaf_level = all(c.get("kind") == "article" for c in children)
            limit = max_articles - len(found) if leaf_level else most
            if len(children) <= limit:
                picked = [c["id"] for c in _newest_first(children)]
            elif calls >= max_calls:
                picked = [c["id"] for c in rank(children, query)[:limit]]
            else:
                ranked = rank(children, query)[:shown]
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
           use_tree: bool = True, enough: int = 8, load=None, extra_terms: list[str] = ()) -> tuple[dict[str, dict], list[dict], list[dict]]:
    """Candidate articles (id -> article with reasons), names in the
    question, and graph facts about them. The graph and the tree come first;
    full-text search is only a fallback: when they find fewer than `enough`, or when fewer than two
    candidates have a title sharing three words with the question."""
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
    weights = word_weights([r["title"] for r in idx.db.execute("SELECT title FROM articles")])
    for a in rank_named(named, question, weights=weights):
        points = min(TITLE_POINTS_CAP, title_overlap(question, a.get("title"), weights))
        add(a, "names: " + ", ".join(e["name"] for e in specific[:3]), weight + points)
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
    if len(cands) < enough or not _titles_match(cands.values(), question):
        for rank, a in enumerate(idx.search(question, [e["name"] for e in names], dates, limit=25)):
            add(a, "keyword search (fallback)", 0.6 / (1 + rank * 0.15))
    if extra_terms:
        # The rewrite's terms are searched on their own, always, and score below a name or a title match.
        for rank, a in enumerate(idx.search(" ".join(extra_terms), [], dates, limit=15)):
            add(a, "rewrite terms: " + ", ".join(extra_terms[:3]), 0.4 / (1 + rank * 0.15))
    return cands, names, facts


def _titles_match(candidates, question: str, need: int = 3, count: int = 2) -> bool:
    """True if at least `count` candidates have a title sharing `need` words with the question. With fewer,
    the names found (often just "RBI" or "India") led to the wrong articles, or to only one of several
    reports the question compares, and keyword search is used."""
    words = newsindex._stems(question)
    return sum(len(words & newsindex._stems(c.get("title") or "")) >= need for c in candidates) >= count


def wider_pick(idx, url: str, model: str, num_ctx: int, think, question: str, names: list[dict], dates,
               limit: int, seen: set[str]) -> list[dict]:
    """A second look before "Not found": search the whole text and let the model pick again. The names in a
    question are often common ones, so newer articles naming them can crowd the right ones off the first list.
    `seen`: ids already read and found not to cover the question."""
    hits = idx.search(question, [e["name"] for e in names], dates, limit=MAX_SHORTLIST + len(seen))
    pool = [{**a, "reasons": ["wider search"], "score": 0.0} for a in hits if a["id"] not in seen][:MAX_SHORTLIST]
    if not pool:
        return []
    picked = pick_articles(url, model, num_ctx, think, question, pool, limit, link_hints(idx, pool))
    by_id = {c["id"]: c for c in pool}
    return [by_id[i] for i in picked or [] if i in by_id]


def link_hints(idx, pool: list[dict]) -> dict[str, list[str]]:
    """For each listed article, the other listed articles it is linked to ("rule moved on <id>")."""
    ids = {c["id"] for c in pool}
    hints: dict[str, list[str]] = {}
    for link in idx.links_of(list(ids)):
        a, b = link["article_id"], link["other_id"]
        if a in ids and b in ids:
            hints.setdefault(a, []).append(f"{link['type']} {b}")
            hints.setdefault(b, []).append(f"{link['type']} (older/newer) {a}")
    return hints


def add_linked(links: list[dict], chosen: list[dict], pool: list[dict], question: str,
               limit: int, extra: int = 2) -> list[dict]:
    """The chosen articles plus up to `extra` candidates linked to them (the other end of a
    follow-up chain), those whose title and summary share most words with the question first.
    The total stays within `limit`."""
    have = {c["id"] for c in chosen}
    by_id = {c["id"]: c for c in pool}
    found: dict[str, dict] = {}
    for link in links:
        for a, b in ((link["article_id"], link["other_id"]), (link["other_id"], link["article_id"])):
            if a in have and b not in have and b in by_id:
                found[b] = by_id[b]
    words = newsindex._stems(question)
    ranked = sorted(found.values(), key=lambda c: (
        len(words & newsindex._stems(f"{c.get('title') or ''} {c.get('summary') or ''}")),
        str(c.get("date") or "")), reverse=True)
    room = max(0, min(extra, limit - len(chosen)))
    out = list(chosen)
    for c in ranked[:room]:
        c.setdefault("reasons", []).append("linked to a chosen article")
        out.append(c)
    return out


_MONTH_NAMES = ("january", "february", "march", "april", "may", "june", "july", "august", "september",
                "october", "november", "december")


def _only_dates_and_numbers(words) -> bool:
    """True if every word is a number, a month, a roman numeral or "series"/"quarter": the words that tell
    two reports of one kind apart (another month, another series). A word like "repeal" is not one."""
    return all(re.search(r"\d", w) or re.fullmatch(r"[ivx]+", w) or w in ("serie", "series", "quarter", "quart")
               or (len(w) >= 3 and any(m.startswith(w) for m in _MONTH_NAMES)) for w in words)


def add_siblings(chosen: list[dict], pool: list[dict], question: str, limit: int,
                 extra: int = 2, need: int = 3, similar: float = 0.6) -> list[dict]:
    """The chosen articles plus up to `extra` candidates whose titles are the same as a chosen one except
    for numbers, dates or months (the same report for another month, the same notice for another series)
    and that also share `need` words with the question. A small model asked to compare or list such items tends to take only one."""
    have = {c["id"] for c in chosen}
    words = newsindex._stems(question)
    found: dict[str, dict] = {}
    for c in chosen:
        base = newsindex._stems(c.get("title") or "")
        for o in pool:
            if o["id"] in have or o["id"] in found:
                continue
            t = newsindex._stems(o.get("title") or "")
            if (base and t and len(base & t) / len(base | t) >= similar and len(words & t) >= need
                    and _only_dates_and_numbers(base ^ t)):
                found[o["id"]] = o
    ranked = sorted(found.values(), key=lambda c: str(c.get("date") or ""), reverse=True)
    out = list(chosen)
    for o in ranked[:max(0, min(extra, limit - len(chosen)))]:
        o.setdefault("reasons", []).append("similar title to a chosen article")
        out.append(o)
    return out


def word_weights(titles: list[str]) -> dict[str, float]:
    """Word -> how telling it is, from near 0 (in almost every title) to near 1 (in one title)."""
    counts: dict[str, int] = {}
    for title in titles:
        for w in newsindex._stems(title or ""):
            counts[w] = counts.get(w, 0) + 1
    top = math.log(len(titles) + 1) or 1.0
    return {w: math.log((len(titles) + 1) / (n + 1)) / top for w, n in counts.items()}


def title_overlap(question: str, title, weights: dict[str, float] | None = None) -> float:
    """The question words found in a title, rare ones counting for more (1 each without `weights`)."""
    shared = newsindex._stems(question) & newsindex._stems(title or "")
    return sum((weights or {}).get(w, 1.0) for w in shared)


def rank_named(articles: list[dict], question: str, limit: int = MAX_SHORTLIST,
               weights: dict[str, float] | None = None) -> list[dict]:
    """Articles that already name the question's entities: more telling question words
    in the title first, then newer. Not a search of the rest of the archive."""
    ranked = sorted(articles, key=lambda a: (
        title_overlap(question, a.get("title"), weights),
        str(a.get("date") or ""),
    ), reverse=True)
    return ranked[:limit]


def shortlist(cands: dict[str, dict], limit: int = MAX_SHORTLIST) -> list[dict]:
    """Best candidates first: several independent reasons, full text, and
    recent. News gets updated, so newer articles get a bonus over older ones
    and win ties. Up to TREE_PLACES of the tree walk's finds keep a place: the model chose them by reading,
    and they must not all be pushed out by articles that merely name the same thing."""
    newest = max((str(c.get("date") or "")[:10] for c in cands.values()), default="")

    def recency(c) -> float:
        try:
            age = (dt.date.fromisoformat(newest) - dt.date.fromisoformat(str(c.get("date"))[:10])).days
        except ValueError:
            return 0.0
        return 0.4 if age <= 3 else 0.25 if age <= 14 else 0.1 if age <= 60 else 0.0

    out = sorted(cands.values(), key=lambda c: str(c.get("date") or ""), reverse=True)   # ties: newest first
    out.sort(key=lambda c: -(c["score"] + 0.3 * (len(c["reasons"]) - 1) + recency(c)))
    top, rest = out[:limit], out[limit:]
    walked = lambda c: "PageIndex tree" in c["reasons"]
    kept = [c for c in rest if walked(c)][:max(0, min(TREE_PLACES, limit) - sum(map(walked, top)))]
    if kept:                                  # they take the places of the lowest others
        dropped = {c["id"] for c in [c for c in top if not walked(c)][-len(kept):]}
        top = [c for c in top if c["id"] not in dropped] + kept
    return top


_RECENT = re.compile(r"\b(most recent|latest|newest|recent)\b", re.I)


def recent_first(short: list[dict], question: str, need: int = 3, take: int = 3) -> list[dict]:
    """A question about the "most recent" or "latest" reports: of the candidates whose titles resemble
    the question (the same kind of report), put the newest few first, so the model that chooses
    articles sees them at the top whatever else matched."""
    if not _RECENT.search(question):
        return short
    words = newsindex._stems(question)
    like = [c for c in short if len(words & newsindex._stems(c.get("title") or "")) >= need]
    if len(like) < 2:
        return short
    top = sorted(like, key=lambda c: str(c.get("date") or ""), reverse=True)[:take]
    ids = {c["id"] for c in top}
    return top + [c for c in short if c["id"] not in ids]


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


SECTION_GUIDE = ("The items are sections of one document, not articles. Choose the section that itself "
                 "states the rule, figure, date or fact asked about, and a section that says what changed or "
                 "when it applies. Do not choose a table of limits, thresholds or amounts by size or category "
                 "unless the question asks for those amounts. ")


def section_hint(body: str, start: int, end: int) -> str:
    """A few words saying what a section is about, for the model that picks sections.
    A long document saved without line breaks is cut into equal pieces that all carry
    the document's title, so the title cannot tell them apart. The headings inside
    the piece, or else its opening words, can."""
    text = " ".join(body[start:end].split())
    heads = list(dict.fromkeys(h.strip(" -") for h in _HEADING.findall(text)))
    hint = "; ".join(heads)[:220]
    first = re.split(r"(?<=[.;:])\s", text, maxsplit=1)[0]
    return (f"{hint} | begins: " if hint else "begins: ") + (first if 40 <= len(first) <= 200 else text[:140])


def split_budget(total: int, sizes: list, floor: int = 1500, cap: int = MAX_CHARS_PER_ARTICLE) -> list[int]:
    """Characters each article may use. A short article gets all it has; what it does not need goes
    to the longer ones (equal shares of what is left). `sizes` are text lengths (None = unknown, long)."""
    order = sorted(range(len(sizes)), key=lambda i: sizes[i] if sizes[i] else cap)
    out, left, n = [0] * len(sizes), total, len(sizes)
    for i in order:
        size = sizes[i] or cap
        share = left // n
        out[i] = max(floor, min(cap, size if size <= share else share))
        left -= min(out[i], size)
        n -= 1
    return out


def without_title_words(question: str, title: str) -> str:
    """The question without the words of the document's own title. They match every section of
    that document equally and push the opening section above the passage that answers the question."""
    own = newsindex._stems(title)
    return " ".join(w for w in re.findall(r"[A-Za-z0-9'-]+", question) if not (newsindex._stems(w) & own))


def key_sentences(body: str, question: str, title: str, k: int = 3, min_words: int = 2) -> list[str]:
    """The k sentences of a long document that best match the question, in document order.
    Only the question's words that are not in the document's own title count (the title's words
    are in every heading and would win), and a sentence needs at least `min_words` of them."""
    specific = newsindex._stems(question) - newsindex._stems(title)
    scored = []
    for i, sent in enumerate(re.split(r"(?<=[.;:])\s+|\s*\|\s*", " ".join(body.split()))):
        sent = sent.strip()
        if 25 <= len(sent) <= 400:
            n = len(specific & newsindex._stems(sent))
            if n >= min_words:
                scored.append((n, -len(sent), i, sent))
    best = sorted(scored, reverse=True)[:k]
    return [x[3] for x in sorted(best, key=lambda x: x[2])]


LEAN = False                  # True (--lean): leave out the workarounds that were added for a small model:
                              # the issue-date and changed-value prompt lines, the section guide, sibling
                              # articles and the "most recent" ordering. For judging whether a larger model needs them.
ISSUE_AND_CHANGE_RULES = (
    "When the question asks when something was issued, published or announced, give that date for "
    "each version or document the question mentions (a draft and its final text, an earlier and a "
    "later report), from the source's heading line or its own date line, not the date the rule "
    "takes effect. When it asks how a limit, figure or rule changed, state the earlier value and "
    "the new value, each as the sources write it and with what it applies to, not only that it "
    "changed. ")
SENTENCE_HELPERS = False      # False: only the model chooses what to read inside a long document.
                              # True: also read the best-matching passage, list the best-matching sentences
                              # first, and cut each long document down to quoted sentences (no model call)
NOTES_MIN_CHARS = 2500        # a document's evidence longer than this is cut down for the question first
NOTES_BY_MODEL = False        # False: quote the best-matching sentences as written (no model call, nothing invented)
                              # True: the model writes the notes (slower; it can write what the document does not say)


def quoted_notes(body: str, question: str, title: str, k: int = 5, opening: int = 500) -> str:
    """A long document cut down to what the question needs, without a model: the sentences that best match
    the question, quoted as written, and the document's opening (its number, date and status). "" if no
    sentence matches, and the caller keeps the document's text."""
    keys = key_sentences(body, question, title, k=k)
    if not keys:
        return ""
    return ("Quoted as written in this document (the sentences that best match the question):\n"
            + "\n".join(f"- {x}" for x in keys)
            + f"\n\nThe document opens: {' '.join(body.split())[:opening]}")


def extract_notes(url: str, model: str, num_ctx: int, think, question: str, title: str, date: str,
                  text: str) -> str:
    """Notes on one long document: what it says that bears on the question, quoted exactly. Reading one
    document at a time with a narrow task is easier for a small model than comparing several at once.
    Returns "" if the call fails (the caller then keeps the document's own text)."""
    try:
        response = replycache.post(f"{url}/api/chat", timeout=TIMEOUT, body={
            "model": model,
            "messages": [
                {"role": "system", "content": (
                    "You read one document and write notes for a question. Use only the document text. "
                    "Write up to 6 short lines starting with '- ', each a statement from the text that bears "
                    "on the question, keeping figures, limits, percentages, dates and conditions exactly as "
                    "written, and saying what each applies to. Do not compare with other documents and do not "
                    "add anything the text does not say. If the text says nothing about the question, write "
                    "'- Nothing relevant.'")},
                {"role": "user", "content": f"Question: {question}\n\nDocument: {title} ({date})\n\n{text}"}],
            "stream": False, "think": think,
            "options": {**wiki_update.MODEL_OPTIONS, "num_ctx": num_ctx, "num_predict": 450}})
        response.raise_for_status()
        out = response.json()["message"]["content"]
    except (requests.RequestException, KeyError, ValueError):
        return ""
    return out.strip() if isinstance(out, str) and "- " in out else ""


SECTION_HINT_CHARS = 220


def section_plan(idx, article: dict, body: str, budget: int) -> tuple[list[dict], list[dict], list[dict], int]:
    """(all sections, the opening ones always read, the rest to choose from, how many to choose)."""
    rows = _sections_of(idx, article["id"])
    # How many pieces fit. A long document always opens with its scope and status (is it
    # voluntary, who it covers, when it starts), so the first pieces are always read and the
    # model chooses the rest.
    avg = max(1, sum(int(r["end"]) - int(r["start"]) for r in rows) // len(rows)) if rows else 1
    fit = max(1, min(SECTION_CHARS_PER_ARTICLE, budget) // avg)
    opening, size = [], 0
    for r in rows:                      # the first pieces, up to OPENING_CHARS, if there is room for more than them
        if size >= OPENING_CHARS or (size + int(r["end"]) - int(r["start"]) > fit * avg // 2 and opening):
            break
        opening.append(r)
        size += int(r["end"]) - int(r["start"])
    if fit < 3:
        opening = []
    return rows, opening, rows[len(opening):], fit - len(opening)


def section_options(rows: list[dict], rest: list[dict], body: str) -> list[dict]:
    distinct = len({r["title"] for r in rows}) > 1      # else every piece carries the document's title
    return [{"id": r["id"], "title": (r["title"] if distinct and r["title"] else f"Section {r['n']} of {len(rows)}"),
             "summary": section_hint(body, int(r["start"]), int(r["end"])), "date": None} for r in rest]


def pick_sections_together(idx, base: Path, articles: list[dict], budgets: list[int], url: str, model: str,
                           num_ctx: int, think, question: str) -> dict[str, list[str] | None]:
    """One model call that chooses the sections of every long document, instead of one call each.
    Returns article id -> chosen section ids (None: fall back to passage search). Empty when fewer
    than two documents need a choice; read_evidence then asks for that one itself."""
    if not MODEL_PICKS_SECTIONS:
        return {}
    plans = []
    for article, budget in zip(articles, budgets):
        body = newsindex.read_article(base / article["raw"])[1]
        if len(body) <= budget:
            continue
        rows, _, rest, want = section_plan(idx, article, body, budget)
        if rest and want > 0:
            plans.append((article, rows, rest, want, body))
    if len(plans) < 2:
        return {}
    options, legend, limits, owner = [], [], [], {}
    for k, (article, rows, rest, want, body) in enumerate(plans):
        letter = chr(ord("A") + k)
        legend.append(f"{letter} is \"{str(article.get('title') or '')[:120]}\" ({article.get('date')})")
        limits.append(f"up to {want} from document {letter}")
        for o in section_options(rows, rest, body):
            owner[o["id"]] = article["id"]
            options.append({**o, "title": f"Document {letter}: {o['title']}"})
    extra = (("" if LEAN else SECTION_GUIDE)
             + f"The sections come from {len(plans)} documents: {'; '.join(legend)}. Choose {', '.join(limits)}. ")
    picked = pick_articles(url, model, num_ctx, think, question, options, sum(p[3] for p in plans),
                           extra=extra, summary_chars=SECTION_HINT_CHARS)
    result: dict[str, list[str] | None] = {}
    for article, _, _, want, _ in plans:
        mine = [i for i in picked or [] if owner.get(i) == article["id"]][:want]
        result[article["id"]] = mine or None        # nothing chosen for a document: passage search
    return result


def read_evidence(idx, base: Path, article: dict, question: str, names: list[str], budget: int,
                  url: str | None = None, model: str | None = None, num_ctx: int = 0,
                  think: bool | str = False, picks: dict | None = None) -> str:
    """The article text, up to `budget` characters. `picks`: sections already chosen for this and
    other documents in one call (pick_sections_together). A long article: the model
    chooses sections. Passage search is used only if that call fails."""
    meta, body = newsindex.read_article(base / article["raw"])
    if len(body) <= budget:
        return body
    rows, opening, rest, want = section_plan(idx, article, body, budget)
    chosen: list[dict] = []
    if MODEL_PICKS_SECTIONS and url and model and rest and want > 0:
        if picks and article["id"] in picks:
            picked = picks[article["id"]]
        else:
            picked = pick_articles(url, model, num_ctx, think, question, section_options(rows, rest, body), want,
                                   extra="" if LEAN else SECTION_GUIDE, summary_chars=SECTION_HINT_CHARS)
        if picked:
            by_id = {r["id"]: r for r in rest}
            chosen = [by_id[i] for i in picked if i in by_id]
        elif picked is None:
            chosen = idx.best_sections(article["id"], question, names, want + len(opening))
    elif want > 0:
        chosen = idx.best_sections(article["id"], question, names, want + len(opening))
    taken = {r["n"] for r in opening}
    if want > 0 and SENTENCE_HELPERS:
        # The passage whose words match the question best is always read; the model's picks fill the rest.
        specific = without_title_words(question, str(article.get("title") or "")) or question
        best = [s for s in idx.best_sections(article["id"], specific, [], min(2, want)) if s["n"] not in taken]
        chosen = best + [s for s in chosen if s["n"] not in {b["n"] for b in best}]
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
    text = "\n\n".join(parts) or body[:budget]
    # The sentences that best match the question come first, wherever in the document they are.
    keys = key_sentences(body, question, str(article.get("title") or "")) if SENTENCE_HELPERS else []
    if keys:
        text = "Most relevant sentences of this document:\n" + "\n".join(f"- {k}" for k in keys) + "\n\n" + text
    return text


def _answer_body(model: str, num_ctx: int, think, question: str,
                 material: list[str], facts: list[str], note: str = "") -> dict:
    """The chat request that asks the model for the answer."""
    graph = ("Relations reported in these articles, and links between them (may be imprecise):\n"
             + "\n".join(facts) + "\n\n") if facts else ""
    graph = (f"Note: {note}\n\n" if note else "") + graph
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": (
                "Answer the user's question using only the supplied news evidence. "
                + guardrails.DATA_RULE + guardrails.SCOPE_RULE +
                "Cite factual claims with bracketed source numbers such as [1]. "
                "A source marked OFFICIAL is the regulator or government text. When the question "
                "asks what a circular, direction, or rule changed, answer from those official texts: "
                "name the earlier instrument, what the later one changed, and the date it takes effect "
                "when the text gives that date. A news report may supply a figure only when no official "
                "text in the evidence states it, and the citation must be the news report. "
                + ("" if LEAN else ISSUE_AND_CHANGE_RULES) +
                "Do not write a Sources list. Stop when the answer is complete. Do not repeat a sentence. "
                "If evidence is insufficient, say so explicitly. "
                "A source may begin with \"Most relevant sentences of this document\": they were chosen "
                "because they match the question's words, so look there first for the figure or fact asked "
                "about, and take it from the passage that says that, not from a similar-looking table. "
                "Read every source before answering, not only the longest one. For a question about "
                "what changed or what was decided, cover each distinct change the sources report "
                "(limits, deadlines, start dates, who is covered, what was dropped), not just one "
                "part of it, and say when it takes effect. A change only one source states is still "
                "included: say it comes from that source alone. Do not say a rule is new or changed "
                "unless a source says what it was before. Keep what a source calls proposed, draft, planned, "
                "expected, likely or reported apart from what it calls decided, final or in force: say "
                "\"proposed\", \"expected\" or \"reported\" for the first, and never describe such an item as "
                "decided or in force unless a source says so. Say what the sources do not cover. "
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
            {"role": "user", "content": f"Question: {question}\n\n{graph}Evidence:\n\n" + "\n\n".join(map(guardrails.fence, material))},
        ],
        "stream": False,
        "think": think,
        "options": {**wiki_update.MODEL_OPTIONS, "num_ctx": num_ctx, "num_predict": 1600 if not think else 4000},   # with think on, reasoning counts too
    }


def answer_query(url: str, model: str, num_ctx: int, think, question: str,
                 material: list[str], facts: list[str], note: str = "", check: list[str] | None = None,
                 judge: meaning.Judge | None = None) -> str:
    response = replycache.post(f"{url}/api/chat", timeout=TIMEOUT,
                               body=_answer_body(model, num_ctx, think, question, material, facts, note))
    response.raise_for_status()
    text = response.json()["message"]["content"]
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Ollama returned an empty answer")
    # A sentence is kept when its names and figures are in the cited source. `check` is the whole evidence
    # read from each source; `material` (what the model saw) can be a shorter version of it.
    return guardrails.strip_output(scrub_citations(_cut_source_list(text.strip()), check or material, judge))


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


def _trigrams(text: str) -> set[tuple[str, ...]]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return set(zip(words, words[1:], words[2:]))


def _supporting_sources(sent: str, materials: list[str]) -> list[int]:
    """The source number that holds every name and figure of the sentence, or else two that do so
    together (a sentence comparing a draft with a final text, one report with another). Several may
    match by chance, so the one, or the pair, worded most like the sentence is taken. Empty if none."""
    words = _trigrams(sent)
    shared = [len(words & _trigrams(m)) for m in materials]
    ones = [n for n, m in enumerate(materials, 1) if not wiki_update._ungrounded(sent, m)]
    if ones:
        return [max(ones, key=lambda n: shared[n - 1])]
    pairs = [(a, b) for a in range(1, len(materials) + 1) for b in range(a + 1, len(materials) + 1)
             if not wiki_update._ungrounded(sent, materials[a - 1] + "\n" + materials[b - 1])]
    if not pairs:
        return []
    return list(max(pairs, key=lambda p: len(words & (_trigrams(materials[p[0] - 1]) | _trigrams(materials[p[1] - 1])))))


def _left_out(sentence: str, source: str) -> None:
    QLOG.info("left out, not in its source %s: %s", wiki_update.ungrounded_bits(sentence, source), sentence.strip())


def _check_sentence(sent: str, materials: list[str]) -> str | None:
    """One sentence of an answer, kept (re-cited if the model numbered the wrong source) or None when its
    names and figures are not in its cited source. An uncited sentence needs them in some source."""
    cites = [int(n) for n in re.findall(r"\[(\d+)\]", sent)]
    if cites:
        sources = [materials[n - 1] for n in cites if 1 <= n <= len(materials)]
        # A figure may sit in only one of the cited texts. Keep the sentence
        # when every name and figure appears in at least one of them.
        if len(sources) != len(cites) or wiki_update._ungrounded(sent, "\n".join(sources)):
            # The model may have written the right thing and numbered the wrong source.
            right = _supporting_sources(sent, materials)
            if not right:
                _left_out(sent, "\n".join(sources or materials))
                return None
            sent = re.sub(r"\s*\[\d+\](?:\s*\[\d+\])*", "\x00", sent)
            sent = sent.replace("\x00", " " + "".join(f"[{n}]" for n in right), 1).replace("\x00", "")
            sources = [materials[n - 1] for n in right]
    elif wiki_update._ungrounded(sent, "\n".join(materials)):
        _left_out(sent, "\n".join(materials))
        return None
    else:
        sources = materials
    return _soften_must(sent, sources).strip()


NO_FIGURES = "The articles do not support a specific figure or name for this."


def scrub_citations(answer: str, materials: list[str], judge: meaning.Judge | None = None) -> str:
    """Drop a sentence whose cited source does not contain its names and figures.
    An uncited sentence is kept only when those bits appear in some source. With a `judge`, a sentence
    whose cited source says otherwise is dropped too."""
    checked = []                                      # (whitespace before it, sentence, verdict to come)
    parts = re.split(f"({wiki_update.STATEMENT_GAP})", answer.strip())
    for i in range(0, len(parts), 2):
        sent = parts[i]
        gap = parts[i - 1] if i else ""
        if not sent.strip():
            continue
        sent = _check_sentence(sent, materials)
        if sent is not None:
            checked.append((gap, sent, judge.start(sent, materials, parts[i - 2] if i else "") if judge else None))
    kept = []
    for gap, sent, verdict in checked:
        if judge and judge.stops(verdict):
            QLOG.info("left out, the cited source says otherwise: %s", sent.strip())
        else:
            kept.append((gap, sent))
    # Keep the model's own line breaks (list items, paragraphs); other gaps become a space.
    text = "".join((gap if "\n" in gap else " ") * bool(n) + sent for n, (gap, sent) in enumerate(kept))
    return text or NO_FIGURES


def _header_start(text: str, partial: bool = False) -> int:
    """Where a "Sources:" line the model wrote begins, or -1. The last line counts only with `partial`
    (it may still be growing: "Sources" could become "Sources of funds")."""
    pos, lines = 0, text.split("\n")
    for n, line in enumerate(lines):
        if (partial or n < len(lines) - 1) and re.match(r"\s*sources\s*:?\s*$", line, re.I):
            return pos
        pos += len(line) + 1
    return -1


_HEADER_PREFIX = re.compile(r"\s*s(o(u(r(c(e(s)?)?)?)?)?)?\s*:?\s*$", re.I)


def answer_events(url: str, model: str, num_ctx: int, think, question: str,
                  material: list[str], facts: list[str], note: str = "", check: list[str] | None = None,
                  judge: meaning.Judge | None = None):
    """The answer as it is written, for a terminal that can correct what it showed. Yields
      ("raw", text)         text to show now, as it arrives (not checked yet);
      ("fix", raw, final)   a sentence is complete: `raw` is the text shown for it (with the whitespace before
                            it), `final` what it should read after the check ("" when it is dropped).
    Every sentence goes through the same check as `scrub_citations`, so what is left on screen is exactly the
    text `answer_query` returns. Whitespace at the end and a "Sources:" line the model starts are never shown."""
    sources = check or material
    full, buf, gap, shown, echoed = "", "", "", 0, 0
    started = stopped = False
    waiting: deque = deque()        # complete sentences whose verdict may still be coming, in order
    previous = ""

    def take(raw: str, sent: str, before: str) -> None:
        nonlocal previous
        good = _check_sentence(sent, sources) if sent.strip() else None
        waiting.append((raw, good, before, judge.start(good, sources, previous) if judge and good is not None else None))
        previous = sent if sent.strip() else previous

    def settle(everything: bool = False):
        nonlocal shown
        while waiting and (everything or waiting[0][3] is None or waiting[0][3].done()):
            raw, sent, before, verdict = waiting.popleft()
            final = ""
            stopped_by_source = sent is not None and bool(judge) and judge.stops(verdict)
            if stopped_by_source:
                QLOG.info("left out, the cited source says otherwise: %s", sent.strip())
            if sent is not None and not stopped_by_source:
                final = ((before if "\n" in before else " ") if shown else "") + guardrails.strip_output(sent)
                shown += 1
            if raw or final:
                yield ("fix", raw, final)

    def echo(end: bool = False):
        nonlocal echoed
        if stopped:
            return
        cut = _header_start(full, partial=end)
        limit = len(full) if cut < 0 else cut
        if cut < 0 and not end and _HEADER_PREFIX.match(full[full.rfind("\n") + 1:]):
            limit = full.rfind("\n") + 1                # might be the start of a "Sources:" line: wait
        limit = len(full[:limit].rstrip())              # whitespace waits for the text after it
        if limit > echoed:
            yield ("raw", full[echoed:limit])
            echoed = limit

    for delta in replycache.stream(f"{url}/api/chat", timeout=TIMEOUT,
                                   body=_answer_body(model, num_ctx, think, question, material, facts, note)):
        if not started:
            delta = delta.lstrip()
            started = bool(delta)
        if not delta:
            continue
        full += delta
        buf += delta
        yield from echo()
        yield from settle()
        parts = re.split(f"({wiki_update.STATEMENT_GAP})", buf)
        # the whitespace after a sentence is final only once text follows it (a blank line may still be arriving)
        keep = 1 if parts[-1] else 3
        if len(parts) <= keep:
            continue
        buf, parts = "".join(parts[-keep:]), parts[:-keep] + [""]
        for i in range(0, len(parts) - 1, 2):
            sent, after = parts[i], parts[i + 1]
            raw = gap + sent
            cut = _header_start(sent, partial=True)
            if cut >= 0:                                 # the model started a source list: stop there
                raw = (gap + sent[:cut]).rstrip() if sent[:cut].strip() else ""
                sent, stopped = _cut_source_list(sent), True
            take(raw, sent, gap)
            gap = after
            if stopped:
                break
        yield from settle(everything=stopped)
        if stopped:
            break
    if not started:
        raise ValueError("Ollama returned an empty answer")
    if not stopped:
        yield from echo(end=True)
        cut = _header_start(buf, partial=True)
        last, raw = buf, gap + buf.rstrip()
        if cut >= 0:
            last, raw = _cut_source_list(buf), ((gap + buf[:cut]).rstrip() if buf[:cut].strip() else "")
        take(raw, last, gap)
        yield from settle(everything=True)
    if not shown:
        yield ("fix", "", NO_FIGURES)


def answer_stream(url: str, model: str, num_ctx: int, think, question: str,
                  material: list[str], facts: list[str], note: str = "", check: list[str] | None = None,
                  judge: meaning.Judge | None = None):
    """`answer_query` a sentence at a time, for output that cannot be corrected (a pipe, a file): yields each
    checked sentence once it is complete, with the whitespace before it, and nothing that failed the check."""
    for event in answer_events(url, model, num_ctx, think, question, material, facts, note, check, judge):
        if event[0] == "fix" and event[2]:
            yield event[2]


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
                    if d.get("title") not in (node.get("domains") or [node.get("domain")]):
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
_STAGE = "start"
_TIMES: dict[str, list[float]] = {}


def _timed_post(real):
    def post(*a, **k):
        t0 = time.monotonic()
        try:
            return real(*a, **k)
        finally:
            _TIMES.setdefault(_STAGE, []).append(time.monotonic() - t0)
    return post


def _stage(name: str) -> None:
    global _STAGE
    _STAGE = name


READ_AS = "Read as: "
LAST: dict = {}     # the latest question as it was understood, and its checked answer: what a conversation remembers


def clean_history(data) -> list[dict]:
    """Earlier exchanges ({"question", "answer", "sources"}), with personal numbers in the questions masked."""
    return [{**t, "question": guardrails.mask_question(str(t["question"]))[0]}
            for t in (data if isinstance(data, list) else []) if isinstance(t, dict) and t.get("question")]


def main(argv: list[str] | None = None, history: list[dict] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("query", nargs="+", help="question to answer from the local news archive")
    parser.add_argument("--profile", help="hardware profile from config/settings.yml")
    parser.add_argument("--model", help="Ollama model override")
    parser.add_argument("--num-ctx", type=int, help="context window in tokens, instead of the profile's (more evidence is read)")
    parser.add_argument("--url", help="Ollama URL override")
    parser.add_argument("--output-dir", type=Path, help="override output_dir from settings.yml")
    parser.add_argument("--max-articles", type=int, default=8, help="articles to read (default 8)")
    parser.add_argument("--from", dest="date_from", help="only articles from this date (YYYY-MM-DD)")
    parser.add_argument("--to", dest="date_to", help="only articles up to this date (YYYY-MM-DD)")
    parser.add_argument("--lean", action="store_true",
                        help="leave out the workarounds added for a small model (to test a larger one without them)")
    parser.add_argument("--no-tree", action="store_true", help="skip the tree walk (fewer model calls)")
    parser.add_argument("--show-candidates", action="store_true", help="list the shortlist and stop")
    parser.add_argument("--no-notes", dest="notes", action="store_false",
                        help="do not take notes from each long document first (quicker, less accurate)")
    parser.add_argument("--show-notes", action="store_true",
                        help="print the notes taken from each long document to stderr (for checking an answer)")
    parser.add_argument("--timing", action="store_true", help="print the model calls and seconds of each stage")
    parser.add_argument("--no-cache", action="store_true", help="ask the model again instead of reusing saved replies")
    parser.add_argument("--about", help="read only this article (id) and the ones linked to it, as chosen by the user")
    parser.add_argument("--no-judge", action="store_true",
                        help="skip the model's check that the articles are about what the question asks")
    parser.add_argument("--no-meaning", action="store_true",
                        help="skip the check that each cited source says what the sentence says")
    parser.add_argument("--no-clarify", action="store_true", help="when the archive does not clearly cover the question, say so without asking what was meant")
    parser.add_argument("--clarify-json", action="store_true", help="print the question to ask as one JSON line (for ask.py)")
    parser.add_argument("--stream", action=argparse.BooleanOptionalAction, default=None,
                        help="show the answer as it is written, a checked sentence at a time "
                             "(default: on when printing to a terminal)")
    parser.add_argument("--rewrite", action="store_true",
                        help="first ask the model for other words the articles may use (one more model call; terms are only added)")
    parser.add_argument("--history-stdin", action="store_true",
                        help="read the earlier exchanges as JSON from stdin, so that a follow-up question is understood")
    args = parser.parse_args(argv)
    LAST.clear()
    if args.history_stdin:
        try:
            history = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        except ValueError:
            print("Warning: the earlier questions could not be read.", file=sys.stderr)
    if args.max_articles < 1:
        parser.error("--max-articles must be at least 1")

    if args.timing:
        requests.post = _timed_post(requests.post)
    globals()["LEAN"] = bool(args.lean)
    started = time.monotonic()
    cfg = config_mod.load(ROOT)
    profile_name, profile = wiki_update.load_profile(cfg.settings, args.profile)
    model, url = args.model or profile["model"], args.url or profile["url"]
    think, num_ctx = profile.get("think", False), args.num_ctx or profile["num_ctx"]
    answer_think = profile.get("answer_think", think)   # the answer may reason when picking articles need not
    base = args.output_dir or cfg.path("output_dir")
    db_path, tree_dir = base / "news_index.db", base / "wiki" / "pageindex"
    if not db_path.exists():
        print("The news index is missing; run run_wiki_update.bat first.", file=sys.stderr)
        return 1
    question, private = guardrails.mask_question(" ".join(args.query))
    if private:
        print(f"Warning: removed from the question before use: {', '.join(private)}.", file=sys.stderr)
    history = clean_history(history)
    if history and not args.about:
        replycache.use(None if args.no_cache else base / "wiki" / "reply_cache.db", url, model)
        _stage("0 follow-up")
        meant = complete_question(url, model, num_ctx, question, history)
        if meant != question:
            question = meant
            print(f"{READ_AS}{question}", flush=True)
    LAST["question"] = question
    QLOG.info("asked (%s): %s", profile_name, question)
    outcome = "no answer"
    dates = publication_dates(question)
    if args.date_from or args.date_to:
        dates = (args.date_from or "0000-01-01", args.date_to or "9999-12-31")
    tree = load_tree(tree_dir)
    extra: list[str] = []

    judge = None
    idx = newsindex.NewsIndex(db_path, EntityFinder(cfg))
    choose = make_chooser(url, model, num_ctx, think)
    replycache.use(None if args.no_cache else base / "wiki" / "reply_cache.db", url, model)
    try:
        if args.rewrite:
            _stage("0 rewrite")
            extra = rewrite_terms(url, model, num_ctx, question)
            if extra:
                print("Also searching: " + ", ".join(extra), file=sys.stderr)
        use_tree = not (args.no_tree or args.show_candidates)

        def find(period):
            """Candidates for the question in `period`, and the articles the
            model chose to read. Full-text search runs only when fewer than
            eight articles name the question's entities, or the pick fails."""
            cands, names, facts = gather(idx, tree, question, period, choose, use_tree=use_tree,
                                         enough=args.max_articles, load=make_loader(tree_dir, period),
                                         extra_terms=extra)
            short = shortlist(cands) if LEAN else recent_first(shortlist(cands), question)
            if not short or args.show_candidates:
                return cands, names, facts, short, short[:args.max_articles]
            hints = link_hints(idx, short)
            _stage("2 article pick")
            picked = pick_articles(url, model, num_ctx, think, question, short, args.max_articles, hints)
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
            if chosen:
                chosen = add_linked(idx.links_of([c["id"] for c in chosen]), chosen, short, question,
                                    args.max_articles)
                if not LEAN:
                    chosen = add_siblings(chosen, short, question, args.max_articles)
            return cands, names, facts, short, chosen

        _stage("1 tree walk")
        note = ""
        if args.about:
            art = idx.article(args.about)
            if not art:
                print(f"No article with id {args.about}.", file=sys.stderr)
                return 1
            chosen = [{**art, "reasons": ["chosen by you"]}]
            for link in idx.links_of([art["id"]]):
                other = idx.article(link["other_id"] if link["article_id"] == art["id"] else link["article_id"])
                if other and len(chosen) < 3 and other["id"] not in {c["id"] for c in chosen}:
                    chosen.append({**other, "reasons": ["linked to the article you chose"]})
            cands, names, facts, short = {c["id"]: c for c in chosen}, idx.entities_in(question), [], chosen
        else:
            cands, names, facts, short, chosen = find(dates)
        if not args.about and dates and not chosen and dates[0] > "0001":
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
        QLOG.info("dates: %s; names: %s; %d candidates", " to ".join(dates) if dates else "any",
                  ", ".join(e["name"] for e in names) or "none", len(cands))
        if args.show_candidates:
            outcome = "listed the candidates"
            for c in short:
                print(f"- {c['date']} {c['title'][:90]}\n"
                      f"    {'; '.join(c['reasons'])}")
            return 0
        name_list = [e["name"] for e in names]

        def read(picked):
            """The picked articles, newest first ([1] is the latest word on the matter), and their evidence."""
            picked = sorted(picked, key=lambda c: str(c.get("date") or ""), reverse=True)   # same day: rank order
            # Evidence may fill about 60% of the context window (num_ctx tokens, about 3.3 characters
            # each) shared between the articles; the rest is for the question, relations and answer.
            _stage("3 sections")
            # An article whose text tries to instruct the model is left out of the evidence.
            safe = []
            for c in picked:
                hits = guardrails.injection_hits(newsindex.read_article(base / c["raw"])[1])
                if hits:
                    print(f"Warning: left out {c['raw']}: it contains text aimed at a model: {hits[0]!r}",
                          file=sys.stderr)
                else:
                    safe.append(c)
            budgets = split_budget(num_ctx * 2, [c.get("body_chars") for c in safe])
            numbers, heads, texts = {}, [], []
            picks = pick_sections_together(idx, base, safe, budgets, url, model, num_ctx, think, question)
            for n, c in enumerate(safe, 1):
                numbers[c["id"]] = n
                texts.append(read_evidence(idx, base, c, question, name_list, budgets[n - 1], url, model, num_ctx,
                                           think, picks))
                official = " | OFFICIAL" if guardrails.official_url(c.get("url")) else ""
                heads.append(f"[{n}] {c['title']} | {c['date']} | {c['source']}{official} | URL: {c['url']}")
            return safe, numbers, heads, texts

        def off_topic(picked, texts) -> bool:
            if args.about:
                return False
            if not picked or guardrails.weak_evidence(
                    question, [f"{c.get('title') or ''} {t}" for c, t in zip(picked, texts)]):
                return True
            if args.no_judge:
                return False
            _stage("3 coverage")    # the words match: does the model agree it is the same subject?
            return not covers(url, model, num_ctx, question, [brief(c, t) for c, t in zip(picked, texts)])

        evidence = read(chosen) if chosen else None
        weak = not evidence or off_topic(evidence[0], evidence[3])
        if weak and not args.about:
            QLOG.info("the first articles do not cover it; searching the full text")
            wider = wider_pick(idx, url, model, num_ctx, think, question, names, dates, args.max_articles,
                               {c["id"] for c in chosen})
            if wider:
                again = read(wider)
                if not off_topic(again[0], again[3]):
                    evidence, weak = again, False
        if not evidence:
            outcome = "nothing matches"
            print("The news archive has nothing that matches this question"
                  + (" in that period or before it." if dates else "."))
            return 1
        chosen, numbers, heads, texts = evidence
        for c in chosen:
            QLOG.info("read [%s] %s | found by: %s", numbers[c["id"]], c["raw"], "; ".join(c["reasons"]))
        full_texts = list(texts)
        long_docs = [i for i, t in enumerate(texts) if len(t) > NOTES_MIN_CHARS]
        if args.notes and SENTENCE_HELPERS and len(long_docs) >= 2:
            # Several long documents to read together: each is first cut down to what the question needs.
            _stage("3 notes")
            for i in long_docs:
                if NOTES_BY_MODEL:
                    notes = extract_notes(url, model, num_ctx, think, question, chosen[i]["title"],
                                          str(chosen[i]["date"]), texts[i])
                else:
                    notes = quoted_notes(newsindex.read_article(base / chosen[i]["raw"])[1], question,
                                         str(chosen[i].get("title") or ""))
                if args.show_notes:
                    print(f"\n[notes for [{i + 1}] {chosen[i]['title'][:70]}]\n{notes or '(none: text kept)'}",
                          file=sys.stderr)
                if notes:
                    texts[i] = notes if not NOTES_BY_MODEL else (
                        "Notes from the full text of this document, taken for the question "
                        "(quoted as the document words them):\n" + notes)
        material = [f"{h}\n{t}" for h, t in zip(heads, texts)]
        check = [f"{h}\n{f}\n{t}" if f != t else f"{h}\n{t}" for h, f, t in zip(heads, full_texts, texts)]
        rel_lines = []
        for r in idx.relations_in(list(numbers)):
            n = numbers.get(r["article_id"])
            if not n:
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
        if weak:
            clar = None if args.no_clarify else clarification(
                url, model, num_ctx, question, names, similar_stories(url, model, num_ctx, question, short))
            outcome = "not found, asked what was meant" if clar else "not found"
            if clar and args.clarify_json:
                print("@@clarify " + json.dumps(clar))
                return 0
            print(guardrails.NOT_FOUND)
            if clar:
                print(clarification_text(clar))
            return 0
        _stage("4 answer")
        if profile.get("check_meaning") and not args.no_meaning:
            judge = meaning.Judge(lambda sent, cited, before: meaning.contradicted(url, model, num_ctx, sent, cited, before))
        shown = False
        if sys.stdout.isatty() if args.stream is None else args.stream:
            writer = Typewriter(sys.stdout) if sys.stdout.isatty() else None   # letter by letter where it can be corrected
            try:
                if writer:
                    for event in answer_events(url, model, num_ctx, answer_think, question, material, rel_lines, note, check, judge):
                        shown = True
                        if event[0] == "raw":
                            writer.echo(event[1])
                        else:
                            writer.fix(event[1], event[2])
                            LAST["answer"] = LAST.get("answer", "") + event[2]
                else:
                    for piece in answer_stream(url, model, num_ctx, answer_think, question, material, rel_lines, note, check, judge):
                        print(piece, end="", flush=True)
                        LAST["answer"] = LAST.get("answer", "") + piece
                        shown = True
                print()
            except (requests.RequestException, ValueError, OSError):
                if writer:
                    writer.drop_unchecked()     # never leave a sentence on screen that was not checked
                if shown:                       # part of the answer is on screen: say so, do not start again
                    print("\n[the answer stopped early: the model server did not finish]", file=sys.stderr)
                    outcome = "stopped early"
                    return 1
            except BaseException:
                if writer:
                    writer.drop_unchecked()
                raise
        if not shown:
            LAST["answer"] = answer_query(url, model, num_ctx, answer_think, question, material, rel_lines, note, check, judge)
            print(LAST["answer"])
        LAST["sources"] = [f"{c['title']} ({c['date']})" for c in chosen]
        outcome = f"answered, {len(LAST.get('answer', '').split())} words"
        if judge and judge.stopped:
            print(f"({judge.stopped} left out: the cited source says otherwise)", file=sys.stderr)
        if replycache.hits:
            print(f"({replycache.hits} model replies reused from the cache; --no-cache asks again)", file=sys.stderr)
        if args.timing:
            print("\nTiming:", file=sys.stderr)
            for st, ts in sorted(_TIMES.items()):
                print(f"  {st:16s} {len(ts):2d} model calls {sum(ts):6.1f} s", file=sys.stderr)
            print(f"  {'total':16s} {sum(len(t) for t in _TIMES.values()):2d} model calls "
                  f"{time.monotonic() - started:6.1f} s", file=sys.stderr)
        print("\nSources:")
        for c in chosen:
            print(f"[{numbers[c['id']]}] {c['date']} - {c['title']} - {c['source']} - {c['raw']}")
            print(f"    found by: {'; '.join(c['reasons'])}")
            if c.get("url"):
                print(f"    {c['url']}")
        return 0
    except requests.RequestException as ex:
        outcome = "failed"
        QLOG.error("model request failed at %s: %s", url, ex)
        print(f"Ollama request failed at {url}: {ex}", file=sys.stderr)
        return 1
    except (ValueError, KeyError, OSError) as ex:
        outcome = "failed"
        QLOG.exception("could not answer")
        print(f"Could not answer query: {ex}", file=sys.stderr)
        return 1
    finally:
        QLOG.info("%s in %.1f s", outcome, time.monotonic() - started)
        if judge:
            judge.close()
        replycache.use(None)
        idx.close()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logs.question_log(config_mod.load(ROOT).path("log_dir"))
    sys.exit(main())
