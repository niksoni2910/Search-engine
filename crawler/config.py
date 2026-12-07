"""Load settings.yml and keywords.yml and expose helpers."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path

import yaml

# Order = priority when the per-run search budget is tight.
TIERS = ("tier1", "tier2", "impact", "npci_matrix", "impact_global", "global", "tier3")


@dataclass
class Config:
    root: Path
    settings: dict
    keywords: dict

    # ---------- paths ----------
    def path(self, key: str) -> Path:
        p = Path(self.settings[key])
        return p if p.is_absolute() else (self.root / p)

    # ---------- keywords ----------
    def matrix_terms(self) -> list[str]:
        """subject x angle combinations, minus any already used in another tier."""
        m = self.keywords.get("matrix") or {}
        other = set()
        for tier in TIERS:
            if tier != "npci_matrix":
                other |= {t.lower() for t in self.tier_terms(tier)}
        out = []
        for subject in m.get("subjects") or []:
            for angle in m.get("angles") or []:
                term = f"{subject} {angle}"
                if term.lower() not in other:
                    out.append(term)
        return _unique(out)

    def tier_terms(self, tier: str) -> list[str]:
        """All search terms of one tier, in file order, with {month}/{year} filled."""
        if tier == "npci_matrix":
            if not hasattr(self, "_matrix_cache"):
                self._matrix_cache = self.matrix_terms()
            return self._matrix_cache
        groups = self.keywords.get(tier) or {}
        terms: list[str] = []
        for group in groups.values():
            if isinstance(group, dict):  # e.g. watchlist_companies: {enabled, terms}
                if not group.get("enabled", False):
                    continue
                group = group.get("terms") or []
            for t in group or []:
                terms.append(fill_date(str(t)))
        return _unique(terms)

    def all_terms(self) -> list[str]:
        """Every keyword (all tiers + Hindi), used for relevance matching."""
        terms: list[str] = []
        for tier in TIERS:
            terms += self.tier_terms(tier)
        terms += [str(t) for t in self.keywords.get("hindi_terms") or []]
        terms += self.match_only
        return _unique(terms)

    @property
    def match_only(self) -> list[str]:
        return [str(t) for t in self.keywords.get("match_only") or []]

    def tier_of_term(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for tier in TIERS:
            for t in self.tier_terms(tier):
                out.setdefault(t.lower(), tier)
        for t in self.match_only:
            out.setdefault(t.lower(), "tier1")
        return out

    def term_groups(self) -> dict[str, set[tuple[str, str]]]:
        """lower(term) -> {(tier, group), ...} for every tier term."""
        out: dict[str, set[tuple[str, str]]] = {}
        for t in self.tier_terms("npci_matrix"):
            out.setdefault(t.lower(), set()).add(("npci_matrix", "matrix"))
        for tier in TIERS:
            for group, terms in (self.keywords.get(tier) or {}).items():
                if isinstance(terms, dict):
                    if not terms.get("enabled", False):
                        continue
                    terms = terms.get("terms") or []
                for t in terms or []:
                    out.setdefault(fill_date(str(t)).lower(), set()).add((tier, group))
        return out

    def tag_map(self, key: str) -> dict[str, list[str]]:
        """A name -> [words] mapping from keywords.yml (business_lines, entities)."""
        return {str(k): [str(x) for x in v] for k, v in (self.keywords.get(key) or {}).items()}

    @property
    def business_lines(self) -> dict[str, list[str]]:
        return self.tag_map("business_lines")

    @property
    def hindi_terms(self) -> list[str]:
        return [str(t) for t in self.keywords.get("hindi_terms") or []]

    @property
    def negative_keywords(self) -> list[str]:
        return [str(t) for t in self.keywords.get("negative_keywords") or []]

    @property
    def context_required(self) -> dict[str, list[str]]:
        return {str(k): [str(x) for x in v] for k, v in (self.keywords.get("context_required") or {}).items()}

    def is_blocked(self, host: str) -> bool:
        host = (host or "").lower().split(":")[0]
        for d in self.keywords.get("blocked_domains") or []:
            d = str(d).lower()
            if host == d or host.endswith("." + d):
                return True
        return False

    def domain_type(self, host: str) -> str:
        """official / indian_business_news / fintech_trade / global_wires / other"""
        host = (host or "").lower()
        if host.startswith("www."):
            host = host[4:]
        for group, domains in (self.keywords.get("domains") or {}).items():
            for d in domains or []:
                d = str(d).lower()
                if host == d or host.endswith("." + d):
                    return group
        return "other"


def fill_date(term: str) -> str:
    """{month} {year} -> the previous month, since monthly figures come out
    early the next month (in December you want November's numbers)."""
    last_month = dt.date.today().replace(day=1) - dt.timedelta(days=1)
    return term.replace("{month}", last_month.strftime("%B")).replace("{year}", str(last_month.year))


def _unique(items: list[str]) -> list[str]:
    seen, out = set(), []
    for i in items:
        k = i.strip().lower()
        if k and k not in seen:
            seen.add(k)
            out.append(i.strip())
    return out


def load(root: Path, config_dir: Path | None = None) -> Config:
    cdir = config_dir or (root / "config")
    with open(cdir / "settings.yml", encoding="utf-8") as f:
        settings = yaml.safe_load(f)
    with open(cdir / "keywords.yml", encoding="utf-8") as f:
        keywords = yaml.safe_load(f)
    return Config(root=root, settings=settings, keywords=keywords)
