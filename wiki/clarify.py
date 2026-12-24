"""Two small helpers around a question: extra search terms from the model (--rewrite), and the
"did you mean" prompt shown when the archive does not clearly cover the question."""
from __future__ import annotations

import re

import requests

from wiki import newsindex
from wiki.model import request_json as _request_json


REWRITE_SYSTEM = (
    "You help search an archive of finance and payments news. Given a question, list words that "
    "articles answering it would use but the question does not: other words for the same thing "
    "(halted for suspended, penalty for fine), full names of acronyms, the name of the regulator "
    "or product involved. Do not repeat words of the question. Do not answer the question. "
    "At most 6 short terms, each one to three words, lower case.")
REWRITE_SCHEMA = {"type": "object", "properties": {"terms": {"type": "array", "items": {"type": "string"}}},
                  "required": ["terms"]}
REWRITE_MAX = 6


def clean_terms(terms, question: str, limit: int = REWRITE_MAX) -> list[str]:
    """The model's extra search terms, kept only if short, plain words that are not already in the
    question. Names and dates of the question are never touched: terms are only ever added."""
    have = newsindex._stems(question)
    out: list[str] = []
    for t in terms if isinstance(terms, list) else []:
        t = " ".join(re.findall(r"[A-Za-z0-9]+", str(t))).lower()
        words = t.split()
        if not re.search(r"[a-z]", t) or len(words) > 3 or len(t) > 40 or t in out:
            continue
        if all(newsindex.stem(w) in have or w in newsindex.STOP_WORDS for w in words):
            continue             # nothing new
        out.append(t)
        if len(out) >= limit:
            break
    return out


def rewrite_terms(url: str, model: str, num_ctx: int, question: str) -> list[str]:
    """Extra search terms for the question from the model; [] when the call or its reply fails,
    so a failure leaves the search as it was."""
    try:
        reply = _request_json(url, model, num_ctx, REWRITE_SYSTEM, question, False, REWRITE_SCHEMA, 200)
    except (requests.RequestException, ValueError, KeyError, OSError):
        return []
    return clean_terms(reply.get("terms"), question)


CLARIFY_SYSTEM = (
    "A user asked a question that an archive of news articles could not answer clearly. Below are the "
    "closest stories, numbered. For each, write what it is about in at most 10 plain words (who and what "
    "happened), in your own words, not a copy of a headline. Then write one short question (at most 20 "
    "words, ending with a question mark) asking which of them the user means. Do not repeat or answer "
    "the user's question.\n"
    'Example reply: {"question": "Do you mean the court case or the fine?", "choices": '
    '["a court case over the data leak", "the fine the regulator imposed"]}')
CLARIFY_SCHEMA = {"type": "object", "required": ["question", "choices"], "properties": {
    "question": {"type": "string"}, "choices": {"type": "array", "items": {"type": "string"}}}}


def similar_stories(question: str, short: list[dict], names: list[dict] = (), limit: int = 3,
                    need: int = 2) -> list[dict]:
    """Up to `limit` candidates, best first and one per story, that share `need` words with the question
    and, when the question names someone, mention one of the names."""
    words = newsindex._stems(question)
    named = [e["name"].lower() for e in names]
    seen, out = set(), []
    for c in short:
        text = f"{c.get('title') or ''} {c.get('summary') or ''}"
        if len(words & newsindex._stems(text)) < need or (named and not any(n in text.lower() for n in named)):
            continue
        key = c.get("story_id") or c["id"]
        if key not in seen:
            seen.add(key)
            out.append(c)
        if len(out) >= limit:
            break
    return out


def clarification(url: str, model: str, num_ctx: int, question: str, names: list[dict],
                  similar: list[dict]) -> dict | None:
    """What to ask the user when the archive does not clearly cover the question, or None.
    {"kind": "detail", "text"}                      nothing similar and no name in the question
    {"kind": "confirm"|"choice", "text", "choices": [{"label", "id"}]}   one or several similar stories
    The choices are short plain descriptions of the subject, never headlines or lists of names."""
    if not similar:
        return None if names else {"kind": "detail", "text": "Which company, organisation or product do you mean?"}
    text, labels = "", []
    try:
        listing = "\n".join(f"{n}. {c.get('title')}. {str(c.get('summary') or '')[:200]}"
                            for n, c in enumerate(similar, 1))
        reply = _request_json(url, model, num_ctx, CLARIFY_SYSTEM,
                              f"Question: {question}\n\nStories:\n{listing}", False, CLARIFY_SCHEMA, 300)
        text = " ".join(str(reply.get("question") or "").split())
        labels = [" ".join(str(x).split()) for x in (reply.get("choices") or [])]
        copied = any(len(newsindex._stems(l)) >= 3 and len(newsindex._stems(l) & newsindex._stems(c.get("title") or ""))
                     >= 0.7 * len(newsindex._stems(l)) for l, c in zip(labels, similar))   # a headline, not a description
        if (len(labels) != len(similar) or not text or any(not l or len(l) > 100 for l in labels)
                or len(text) > 200 or not text.endswith("?") or text.lower() == question.lower() or copied):
            raise ValueError("unusable clarification")
    except (requests.RequestException, ValueError, KeyError, OSError):
        labels = [(str(c.get("summary") or c.get("topic") or "news")[:80].rsplit(" ", 1)[0] + "...")
                  if len(str(c.get("summary") or "")) > 80 else str(c.get("summary") or c.get("topic") or "news")
                  for c in similar]
        text = "Do you mean this?" if len(similar) == 1 else "Which of these do you mean?"
    return {"kind": "confirm" if len(similar) == 1 else "choice", "text": text,
            "choices": [{"label": l, "id": c["id"]} for l, c in zip(labels, similar)]}


def clarification_text(clar: dict) -> str:
    """The same prompt as plain lines, for a run that cannot ask."""
    lines = [clar["text"]]
    lines += [f"  {n}. {c['label']}" for n, c in enumerate(clar.get("choices") or [], 1)]
    return "\n".join(lines) + "\nAsk again naming the subject, and the archive will be searched for it."
