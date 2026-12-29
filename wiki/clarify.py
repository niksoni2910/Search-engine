"""Helpers around a question: a follow-up made complete from the conversation, extra search terms from
the model (--rewrite), and the "did you mean" prompt shown when the archive does not clearly cover the question."""
from __future__ import annotations

import re

import requests

from wiki import newsindex
from wiki import update as wiki_update
from wiki.model import request_json as _request_json


FOLLOW_SYSTEM = (
    "A user is asking an archive of news articles a series of questions. You get the conversation so far, "
    "oldest first, and the user's new message. The archive sees only one question at a time, so write the "
    "new message as one question that can be understood without the conversation. Put in what it leaves out "
    "or points to with words such as it, they, that, the second one: the company, person, product, event, "
    "place or period meant, named as in the conversation. A position (\"the second one\", \"the last bank\") counts the items of the latest answer from the top: put in that item's name, never the position. When the message only swaps one thing (\"and X?\"), "
    "ask the previous question again about the new thing. Usually the latest exchange is the one meant. "
    "A request about the last answer itself (shorter, simpler, in another language, more detail) becomes "
    "that same request about the subject of the answer. Write in English, whatever language the reply should be in. "
    "Keep what the user asks for, and add no facts, answers or guesses. If the message already names what it "
    "is about, or starts another subject, set refers_back to false and return it word for word.\n"
    'Example: after "Why did Acme raise its card fees?", the message "and Beta?" becomes '
    '{"refers_back": true, "question": "Why did Beta raise its card fees?"}, and the message "Who runs Gamma '
    'Bank?" stays {"refers_back": false, "question": "Who runs Gamma Bank?"}.')
FOLLOW_SCHEMA = {"type": "object", "required": ["refers_back", "question"],
                 "properties": {"refers_back": {"type": "boolean"}, "question": {"type": "string"}}}


def conversation(history: list[dict], room: int) -> str:
    """The exchanges as text for the model, oldest first: as many of the newest as fit in `room` characters.
    Source numbers are dropped, so that they are not taken for positions; the titles behind them are listed."""
    out: list[str] = []
    for turn in reversed(history):
        answer = re.sub(r"[ \t]*\[\d+\]", "", str(turn.get("answer") or "")).strip()     # line breaks stay: "the second one" counts them
        text = f"User: {turn['question']}\nAnswer: {answer or '(the archive had no answer)'}"
        titles = [str(t) for t in turn.get("sources") or []][:8]
        if titles:
            text += "\nArticles used: " + "; ".join(titles)
        room -= len(text) + 2
        if room < 0:
            break
        out.append(text)
    return "\n\n".join(reversed(out))


def complete_question(url: str, model: str, num_ctx: int, question: str, history: list[dict]) -> str:
    """The question with what it leaves to the conversation filled in ("and HDFC?"). The question as typed
    when it stands alone, when the call fails, or when the model puts in a name or figure nobody mentioned."""
    # One character per token of the window: about a third of it. Reading articles is a call of its own.
    said = conversation(history, num_ctx)
    if not said:
        return question
    try:
        reply = _request_json(url, model, num_ctx, FOLLOW_SYSTEM,
                              f"Conversation:\n{said}\n\nNew message: {question}", False, FOLLOW_SCHEMA, 300)
    except (requests.RequestException, ValueError, KeyError, OSError):
        return question
    full = " ".join(str(reply.get("question") or "").split())
    if reply.get("refers_back") is not True or not full or len(full) > 600:
        return question
    return question if wiki_update._ungrounded(full, f"{said}\n{question}") else full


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


SAME_SYSTEM = (
    "A user asked a question about the news. Below are stories from an archive, numbered. Be strict: list a "
    "story only if it is about the specific thing the question is about, the same company, person, product, "
    "place or event. A story on another subject is not a match, even in the same field or with a word in "
    "common (a different trial, another bank, a different year). It is normal that none matches: then return "
    "an empty list. Do not answer the question.\n"
    'Example: question "What did Acme announce about fees?" and stories 1 "Beta cuts fees" and 2 "Acme '
    'raises card fees": reply {"same_subject": [2]}.')
SAME_SCHEMA = {"type": "object", "required": ["same_subject"],
               "properties": {"same_subject": {"type": "array", "items": {"type": "integer"}}}}

COVER_SYSTEM = (
    "A user asked a question about the news. Below are the articles found for it: title, date, summary and "
    "the start of the text. Decide whether they can answer the question, fully or in part. Answer false only "
    "when they are clearly about a different subject, event or period than the question asks, or the "
    "question assumes something that none of them reports, or the question asks what will happen later "
    "(a future decision, result or event) and the articles only report what already happened. "
    "Answer true when the subject matches, even if "
    "you are not sure that every detail is there. Use only the articles, not what you know.")
# the reason comes first so the verdict follows from it (written the other way round, the model decides and then justifies)
COVER_SCHEMA = {"type": "object", "required": ["reason", "covered"],
                "properties": {"reason": {"type": "string"}, "covered": {"type": "boolean"}}}


def covers(url: str, model: str, num_ctx: int, question: str, briefs: list[str]) -> bool:
    """Does the model think the chosen articles are about what the question asks? True when it cannot
    tell (the call or its reply fails), so this can only stop an answer, never break one."""
    if not briefs:
        return False
    try:
        listing = "\n\n".join(f"[{n}] {b}" for n, b in enumerate(briefs, 1))
        reply = _request_json(url, model, num_ctx, COVER_SYSTEM,
                              f"Question: {question}\n\nArticles:\n{listing}", False, COVER_SCHEMA, 400)     # room for a long reason: cut off, there is no verdict
        return reply.get("covered") is not False
    except (requests.RequestException, ValueError, KeyError, OSError):
        return True


def brief(article: dict, text: str = "", chars: int = 2000) -> str:
    """One article as the model sees it when judging coverage. With only a few lines of text (500 characters) the
    model takes a detail it cannot see for one the article does not have, and stops questions it could answer."""
    summary = str(article.get("summary") or "")[:300]
    return f"{article.get('title') or ''} ({article.get('date') or ''}). {summary}\n{' '.join(text.split())[:chars]}".strip()


def similar_stories(url: str, model: str, num_ctx: int, question: str, short: list[dict],
                    limit: int = 3, pool: int = 8) -> list[dict]:
    """Up to `limit` of the top `pool` candidates, one per story, that the model says are about the question's
    own subject. [] when none is, or when the call fails (then the user is asked for a detail instead)."""
    cands = short[:pool]
    if not cands:
        return []
    try:
        listing = "\n".join(f"{n}. {c.get('title')}. {str(c.get('summary') or '')[:200]}"
                            for n, c in enumerate(cands, 1))
        reply = _request_json(url, model, num_ctx, SAME_SYSTEM, f"Question: {question}\n\nStories:\n{listing}",
                              False, SAME_SCHEMA, 100)
        picked = [n for n in reply.get("same_subject") or [] if isinstance(n, int) and 1 <= n <= len(cands)]
    except (requests.RequestException, ValueError, KeyError, OSError):
        return []
    seen, out = set(), []
    for n in dict.fromkeys(picked):
        c = cands[n - 1]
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
