"""Offline test of the letter-by-letter answer: the events from `answer_events` replayed through the
Typewriter on a small terminal emulator. No model needed."""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wiki import query as wiki_query  # noqa: E402
from wiki.typewriter import Typewriter, advance  # noqa: E402


class Term:
    """Enough of a terminal for the Typewriter: wrapping, newlines, cursor up (ESC[nA), to column
    (ESC[nG) and clear to the end of the screen (ESC[J)."""

    def __init__(self, width: int):
        self.width, self.rows, self.wrapped, self.r, self.c = width, [[]], [False], 0, 0
        self.log: list[str] = []

    def _row(self, r: int) -> None:
        while len(self.rows) <= r:
            self.rows.append([])
            self.wrapped.append(False)

    def write(self, text: str) -> None:
        self.log.append(text)
        i = 0
        while i < len(text):
            ch = text[i]
            m = re.match(r"\x1b\[(\d*)([AGJ])", text[i:]) if ch == "\x1b" else None
            if m:
                n = int(m.group(1) or 1)
                if m.group(2) == "A":
                    self.r = max(0, self.r - n)
                elif m.group(2) == "G":
                    self.c = n - 1
                else:
                    self.rows[self.r] = self.rows[self.r][:self.c]
                    del self.rows[self.r + 1:], self.wrapped[self.r + 1:]
                i += len(m.group(0))
                continue
            if ch == "\n":
                self.r, self.c = self.r + 1, 0
                self._row(self.r)
            else:
                if self.c >= self.width:
                    self.r, self.c = self.r + 1, 0
                    self._row(self.r)
                    self.wrapped[self.r] = True
                row = self.rows[self.r]
                row[self.c:self.c + 1] = [ch]
                self.c += 1
            i += 1

    def flush(self) -> None:
        pass

    def text(self) -> str:
        out = ""
        for r, row in enumerate(self.rows):
            out += ("" if self.wrapped[r] else ("\n" if r else "")) + "".join(row)
        return out


MATS = ["[1] RBI fines Paytm Payments Bank | 2026-12-07\nThe RBI fined Paytm Payments Bank Rs 5.39 crore on 11 December.",
        "[2] Zomato results | 2026-12-08\nZomato reported a profit of Rs 211 crore. See https://example.com/x for more."]
REPLIES = {
    "plain": "The RBI fined Paytm Payments Bank Rs 5.39 crore [1]. Zomato made Rs 211 crore [2].",
    "dropped": "The RBI fined Paytm Payments Bank Rs 5.39 crore [1]. It also fined Zomato Rs 99 crore [1]. Done [2].",
    "wrong source": "Zomato reported a profit of Rs 211 crore [1]. The RBI fined Paytm Payments Bank Rs 5.39 crore [2].",
    "lists": "The RBI acted.\n\n- It fined Paytm Payments Bank Rs 5.39 crore [1].\n- Zomato made Rs 211 crore [2].\n\nMore text.",
    "sources list": "The RBI fined Paytm Payments Bank Rs 5.39 crore [1].\n\nSources:\n[1] 2026-12-07 - RBI fines Paytm. More.",
    "link": "Zomato made Rs 211 crore [2], see https://example.com/x. And [link](https://evil.example/y) ends.",
    "nothing kept": "Nvidia made Rs 77 crore [1]. Apple made Rs 88 crore [2].",
    "no final stop": "The RBI fined Paytm Payments Bank Rs 5.39 crore [1]. Zomato made Rs 211 crore [2]",
    "starts with space": "\n  The RBI fined Paytm Payments Bank Rs 5.39 crore [1].\n\n",
    "word like sources": "Sourcing is hard. The RBI fined Paytm Payments Bank Rs 5.39 crore [1]. Sources of funds were Rs 211 crore [2].",
}


def main() -> None:
    assert advance(0, "abc", 10) == (0, 3) and advance(8, "abcd", 10) == (1, 2) and advance(3, "a\nb", 10) == (1, 1)
    assert advance(0, "x" * 10, 10) == (0, 10) and advance(0, "x" * 11, 10) == (1, 1)     # a full row wraps on the next letter
    real = wiki_query.replycache.stream
    try:
        for name, text in REPLIES.items():
            want = wiki_query.guardrails.strip_output(
                wiki_query.scrub_citations(wiki_query._cut_source_list(text.strip()), MATS))
            for size in (1, 2, 5, 400):
                for width in (20, 37, 200):
                    wiki_query.replycache.stream = lambda url, body, timeout, text=text, size=size: iter(
                        [text[i:i + size] for i in range(0, len(text), size)])
                    term = Term(width)
                    tw = Typewriter(term, width)
                    for kind, *rest in wiki_query.answer_events("u", "m", 8192, False, "q", MATS, []):
                        tw.echo(rest[0]) if kind == "raw" else tw.fix(*rest)
                    assert tw.pending == "", (name, size, width, tw.pending)
                    assert term.text() == want, (name, size, width, term.text(), want)
        # letters arrive one at a time, long before the reply ends
        text = REPLIES["plain"]
        wiki_query.replycache.stream = lambda url, body, timeout: iter(list(text))
        events = list(wiki_query.answer_events("u", "m", 8192, False, "q", MATS, []))
        raws = [e[1] for e in events if e[0] == "raw"]
        assert len(raws) > 40 and events[0] == ("raw", "T"), raws[:5]
        # a model that stops half way leaves nothing unchecked on screen
        term = Term(30)
        tw = Typewriter(term, 30)
        tw.echo("The RBI fined Paytm Payments Bank Rs 5.39 crore [1]. Zomato made Rs 2")
        tw.fix("The RBI fined Paytm Payments Bank Rs 5.39 crore [1].", "The RBI fined Paytm Payments Bank Rs 5.39 crore [1].")
        tw.drop_unchecked()
        assert term.text() == "The RBI fined Paytm Payments Bank Rs 5.39 crore [1].", term.text()
    finally:
        wiki_query.replycache.stream = real
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
