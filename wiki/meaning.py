"""Does the cited source say what the sentence says? The check on names and figures (wiki/query.py) cannot tell
"approved" from "rejected"; here the model compares the sentence with the passages it rests on. Only a sentence
the source contradicts is stopped: one that is merely worded differently, or adds a detail, is left alone."""
from __future__ import annotations

import re
from concurrent.futures import Future, ThreadPoolExecutor

import requests

from wiki import guardrails, newsindex
from wiki.model import request_json as _request_json

WHOLE = 4000            # a source up to this many characters is shown whole
PASSAGE = 900           # a longer one is cut into passages of about this size ...
BEST = 3                # ... and the ones sharing most with the sentence are shown, with their neighbours
SOURCES = 4             # cited sources looked at for one sentence

SYSTEM = (
    "You check one sentence of an answer against the news text it cites. First write, in one short sentence, what "
    "the text says about the same matter. Then give the verdict. contradicted: the text says the opposite or "
    "something that cannot be true together with the sentence, for example another outcome or decision, a rise "
    "where the sentence says a fall, a refusal where it says approval, a thing done where it says not done, or the "
    "roles of two parties exchanged. supported: the text says the same, in any words. unclear: the text says "
    "nothing about it, or only part of it. A sentence that leaves something out, rounds a figure, sums up, or "
    "uses other words is not contradicted. A number in square brackets is the number of a source. When the text itself reports several stages or views, the sentence is "
    "contradicted only if none of them agrees with it. " + guardrails.DATA_RULE)
SCHEMA = {"type": "object", "required": ["text_says", "verdict"], "properties": {
    "text_says": {"type": "string"},
    "verdict": {"type": "string", "enum": ["supported", "contradicted", "unclear"]}}}


def passages(sentence: str, source: str) -> str:
    """The parts of a source that a sentence most likely rests on, in their own order."""
    if len(source) <= WHOLE:
        return source
    cuts, start = [], 0
    while start < len(source):
        end = min(start + PASSAGE, len(source))
        if end < len(source):
            stop = max(source.rfind(mark, start + PASSAGE // 2, end) for mark in ("\n", ". "))
            end = stop + 1 if stop > 0 else end
        cuts.append(source[start:end])
        start = end
    words = newsindex._stems(sentence)
    have = [newsindex._stems(c) for c in cuts]
    rare = {w: 1 / (1 + sum(w in h for h in have)) for w in words}
    best = sorted(range(len(cuts)), key=lambda i: -sum(rare[w] for w in words & have[i]))[:BEST]
    keep = sorted({0} | {j for i in best for j in (i - 1, i, i + 1) if 0 <= j < len(cuts)})
    return "".join(("" if n and keep[n - 1] == i - 1 else "\n...\n" if n else "") + cuts[i] for n, i in enumerate(keep))


class Judge:
    """Runs the check beside the answer: a sentence is handed in when it is complete, and its verdict is ready
    by the time the next ones are written. `ask(sentence, sources, before)` returns True to stop a sentence."""

    def __init__(self, ask, at_once: int = 2):          # the answer itself takes a place on the model server too
        self.ask, self.stopped = ask, 0
        self.pool = ThreadPoolExecutor(at_once)

    def start(self, sentence: str | None, materials: list[str], before: str) -> Future | None:
        """None when there is nothing to judge: no source cited, or only a piece of a sentence."""
        cited = [materials[n - 1] for n in dict.fromkeys(int(n) for n in re.findall(r"\[(\d+)\]", sentence or ""))
                 if 1 <= n <= len(materials)]
        text = re.sub(r"\[\d+\]", "", sentence or "").strip(" -\n")
        if not cited or not text or text[0].islower() or text[0].isdigit():
            return None
        return self.pool.submit(self.ask, sentence, cited, re.sub(r"\s*\[\d+\]", "", before).strip())

    def stops(self, verdict: Future | None) -> bool:
        bad = bool(verdict and verdict.result())
        self.stopped += bad
        return bad

    def close(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)


def contradicted(url: str, model: str, num_ctx: int, sentence: str, sources: list[str], before: str = "") -> bool:
    """True only when the model finds that the cited sources say otherwise. `before` is the sentence ahead of it, for
    words like "it". A call that fails counts as no objection: this check can remove a sentence, never break an answer."""
    text = "\n\n".join(guardrails.fence(passages(sentence, s)) for s in sources[:SOURCES])
    plain = sentence.strip(" -")            # source numbers stay: a sentence may be about the sources themselves
    lead = f"The sentence before it, only to show what it refers to: {before}\n\n" if before else ""
    try:
        reply = _request_json(url, model, num_ctx, SYSTEM, f"{text}\n\n{lead}Sentence to check: {plain}", False, SCHEMA, 250)
    except (requests.RequestException, ValueError, KeyError, OSError):
        return False
    return reply.get("verdict") == "contradicted"
