"""Decide whether an article is relevant, using the rules in keywords.yml."""
from __future__ import annotations

import datetime as dt
import re

from .config import Config


def _pattern(term: str) -> re.Pattern:
    # Whole-word match, case-insensitive. "UPI" must not match "cupid".
    return re.compile(r"(?<![\w])" + re.escape(term) + r"(?![\w])", re.IGNORECASE | re.UNICODE)


_INDIA = _pattern("India")
_INDIA_SUFFIX = re.compile(r"\s+(in\s+)?India$", re.IGNORECASE)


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
        self.lines = [(name, [_pattern(w) for w in words]) for name, words in cfg.business_lines.items()]
        self.entities = [(name, [_pattern(w) for w in words]) for name, words in cfg.tag_map("entities").items()]
        self.npci = _pattern("NPCI"), _pattern("National Payments Corporation")
        self.negative = [(t, _pattern(t)) for t in cfg.negative_keywords]
        self.context = [(w, _pattern(w), [_pattern(c) for c in ctx]) for w, ctx in cfg.context_required.items()]
        # Weak words: each line is one family ("bank|banks|banking").
        self.weak = []
        for line in cfg.keywords.get("weak_terms") or []:
            words = [w.strip() for w in str(line).split("|") if w.strip()]
            if words:
                self.weak.append((words[0], [_pattern(w) for w in words]))
        f = cfg.settings.get("filter", {})
        self.weak_needed = f.get("weak_terms_needed", 2)
        self.max_age = dt.timedelta(days=f.get("max_age_days", 3))
        self.min_words = f.get("min_words", 150)

    def too_old(self, published: dt.datetime | None) -> bool:
        if not published:
            return False  # unknown date -> give it the benefit of the doubt
        return dt.datetime.now(dt.timezone.utc) - published > self.max_age

    def negative_hit(self, text: str) -> str | None:
        for t, p in self.negative:
            if p.search(text):
                return t
        return None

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
        order = {"tier1": 0, "tier2": 1, "npci_matrix": 2, "impact": 3, "impact_global": 4, "global": 5, "tier3": 6, "hindi": 7}
        tiers = [self.tier_of.get(m.lower(), "tier3") for m in matched]
        return min(tiers, key=lambda t: order.get(t, 9)) if tiers else ""

    def impact_areas(self, text: str) -> list[str]:
        """Impact-tier groups whose terms appear in the text."""
        areas: list[str] = []
        for t, p in self.terms:
            for tier, group in self.groups.get(t.lower(), ()):
                if tier in ("impact", "impact_global") and group not in areas and p.search(text):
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
