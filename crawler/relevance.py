"""Decide whether an article is relevant, using the rules in keywords.yml."""
from __future__ import annotations

import datetime as dt
import re

from . import language
from .config import Config


def _pattern(term: str) -> re.Pattern:
    # Whole-word match, case-insensitive. "UPI" must not match "cupid".
    return re.compile(r"(?<![\w])" + re.escape(term) + r"(?![\w])", re.IGNORECASE | re.UNICODE)


_INDIA = _pattern("India")
_INDIA_SUFFIX = re.compile(r"\s+(in\s+)?India$", re.IGNORECASE)


def age_limit(filt: dict) -> dt.timedelta:
    """How old an article may be. max_age_hours wins over max_age_days."""
    if filt.get("max_age_hours") is not None:
        return dt.timedelta(hours=float(filt["max_age_hours"]))
    return dt.timedelta(days=float(filt.get("max_age_days", 3)))


class _Term:
    """A keyword matcher. "Apple Pay India" matches an article containing
    "Apple Pay" anywhere and "India" anywhere, not only the exact phrase."""

    def __init__(self, term: str):
        # "A + B": every part must appear somewhere in the text.
        parts = [p.strip() for p in term.split(" + ")] if " + " in term else [term]
        self.parts = []
        for part in parts:
            base = _INDIA_SUFFIX.sub("", part)
            needs_india = base != part and len(base) >= 3
            self.parts.append((_pattern(base if needs_india else part), needs_india))

    def search(self, text: str) -> bool:
        for pat, needs_india in self.parts:
            if not pat.search(text) or (needs_india and not _INDIA.search(text)):
                return False
        return True


class Relevance:
    def __init__(self, cfg: Config):
        self.tier_of = cfg.tier_of_term()
        for t in cfg.hindi_terms:
            self.tier_of.setdefault(t.lower(), "hindi")
        self.terms = [(t, _Term(t)) for t in cfg.all_terms() if "{" not in t]
        self.groups = cfg.term_groups()
        self.impact_group_names = set(cfg.keywords.get("impact_groups") or [])
        self.lines = [(name, [_pattern(w) for w in words]) for name, words in cfg.business_lines.items()]
        self.entities = [(name, [_pattern(w) for w in words]) for name, words in cfg.tag_map("entities").items()]
        self.npci = _pattern("NPCI"), _pattern("National Payments Corporation")
        self.negative = [(t, _pattern(t)) for t in cfg.negative_keywords]
        self.off_topic = [(t, _pattern(t)) for t in cfg.negative_topics]
        self.context = [(w, _pattern(w), [_pattern(c) for c in ctx]) for w, ctx in cfg.context_required.items()]
        self.junk = [re.compile(str(p), re.IGNORECASE) for p in cfg.keywords.get("junk_titles") or []]
        self.junk_unless = [_pattern(str(w)) for w in cfg.keywords.get("junk_titles_unless") or []]
        self.allow_hindi = bool((cfg.settings.get("hindi") or {}).get("enabled"))
        # Weak words: each line is one family ("bank|banks|banking").
        self.weak = []
        for line in cfg.keywords.get("weak_terms") or []:
            words = [w.strip() for w in str(line).split("|") if w.strip()]
            if words:
                self.weak.append((words[0], [_pattern(w) for w in words]))
        f = cfg.settings.get("filter", {})
        self.weak_needed = f.get("weak_terms_needed", 2)
        self.max_age = age_limit(f)
        self.min_words = int(f.get("min_words", 150))
        self.min_words_official = int(f.get("min_words_official", self.min_words))

    def too_old(self, published: dt.datetime | None, since: dt.datetime | None = None) -> bool:
        """Older than the look-back window of the search that found it (`since`,
        itself limited to max_age_hours before that run started), or without
        one, older than that limit now. Judging by the window means an article
        does not become too old while it waits for a slow or interrupted run."""
        if not published:
            return False  # unknown date -> give it the benefit of the doubt
        if since is not None:
            return published < since
        return dt.datetime.now(dt.timezone.utc) - published > self.max_age

    def negative_hit(self, title: str, text: str = "", keep_all: bool = False) -> str | None:
        """The word that rules an article out, if any: a negative_keywords entry anywhere, or a
        negative_topics entry when neither the headline nor the feed shows the story is relevant."""
        whole = f"{title} {text}"
        for t, p in self.negative:
            if p.search(whole):
                return t
        if keep_all:
            return None
        topic = self.off_topic_word(whole)
        if topic is None:
            return None
        named = self.matched(title)
        # Before the download (no text) an ambiguous headline word gets the benefit of the doubt.
        return None if named and not (text and self.context_problem(whole, named)) else topic

    def off_topic_word(self, text: str) -> str | None:
        return next((t for t, p in self.off_topic if p.search(text)), None)

    def words_needed(self, source_type: str = "", keep_all: bool = False) -> int:
        """Fewest words an article may have. Official notices are often short."""
        official = keep_all or source_type in ("official", "official_global")
        return self.min_words_official if official else self.min_words

    def junk_title(self, title: str) -> str | None:
        """Headline pattern from junk_titles (RBI tables, IPO allotment pages,
        job ads, travel visas ...), unless it names an NPCI product."""
        for p in self.junk:
            if p.search(title):
                if any(u.search(title) for u in self.junk_unless):
                    return None
                return p.pattern
        return None

    def language_problem(self, title: str, text: str = "") -> str | None:
        return language.problem(title, text, allow_devanagari=self.allow_hindi)

    def matched(self, text: str) -> list[str]:
        """Keywords found in the text, most specific (longest) first."""
        hits = [t for t, p in self.terms if p.search(text)]
        hits.sort(key=len, reverse=True)
        # Drop a hit if a longer hit already contains it ("UPI" inside "UPI fraud").
        out: list[str] = []
        for h in hits:
            if not any(h.lower() in o.lower() for o in out):
                out.append(h)
        return out

    def weak_hits(self, text: str) -> list[str]:
        """Which weak-word families appear (one entry per family)."""
        return [name for name, pats in self.weak if any(p.search(text) for p in pats)]

    def context_problem(self, text: str, matched: list[str]) -> str | None:
        """Ambiguous word present without any context word -> reason string."""
        for word, wp, ctx in self.context:
            if wp.search(text) and not any(c.search(text) for c in ctx):
                # Only reject if the ambiguous word is the *only* reason we matched.
                others = [m for m in matched if not wp.search(m)]
                if not others:
                    return f"'{word}' without context"
        return None

    def best_tier(self, matched: list[str]) -> str:
        if not matched:
            return ""
        tiers = {self.tier_of.get(term.lower(), "all") for term in matched}
        for tier in ("hot", "all", "hindi"):
            if tier in tiers:
                return tier
        return ""

    def impact_areas(self, text: str) -> list[str]:
        """Impact keyword groups whose terms appear in the text."""
        areas: list[str] = []
        for t, p in self.terms:
            for _, group in self.groups.get(t.lower(), ()):
                if group in self.impact_group_names and group not in areas and p.search(text):
                    areas.append(group)
        return areas

    def business_lines(self, text: str) -> list[str]:
        return [name for name, pats in self.lines if any(p.search(text) for p in pats)]

    def npci_entities(self, text: str) -> list[str]:
        return [name for name, pats in self.entities if any(p.search(text) for p in pats)]

    def npci_mentioned(self, text: str) -> bool:
        return any(p.search(text) for p in self.npci)

    def word_count(self, text: str) -> int:
        return len(text.split())
