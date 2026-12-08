"""Names of organisations, people, products and laws, taken from keywords.yml.

The keyword lists are written for searching ("HDFC Bank + UPI", "Rahul Chari
PhonePe", "NPCI circular"); this module turns them into clean names
("HDFC Bank", "Rahul Chari", "NPCI") and finds them in text. Matching is
done with the same whole-word rules as the crawler, so the results are free,
fast and the same every time.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# keyword group -> kind of name it holds
ENTITY_GROUPS = {
    "npci_entity": "organisation",
    "ecosystem_companies_india": "organisation",
    "member_banks": "organisation",
    "bank_and_fintech_upi_apps": "product",
    "payment_infrastructure_vendors": "organisation",
    "global_card_networks_and_wallets": "organisation",
    "global_payment_companies": "organisation",
    "competition_and_alternatives": "organisation",
    "watchlist_companies": "organisation",
    "foreign_payment_systems_and_partners": "payment system",
    "central_banks_and_institutions": "regulator",
    "global_bodies_and_initiatives": "regulator",
    "regulator_core": "regulator",
    "npci_leadership": "person",
    "industry_leaders": "person",
    "regulators_and_officials": "person",
    "laws_and_legislation": "law",
}
# Trailing words that belong to the search, not to the name.
_TRAILING = {"UPI", "IPO", "UAE", "India", "payments", "payment", "digital", "app", "fintech",
             "POS", "NPCI", "NIPL", "NBBL", "NBSL", "NTSL", "RBI", "bank", "CEO", "MD", "CFO"}
_NOT_PEOPLE = re.compile(r"Minister|Parliament|Secretary|Committee|Aayog|^[A-Z][A-Za-z]*[A-Z]\w*$")
# One entity, several names. The longer names also stop "Reserve Bank of
# India" being read as the bank "Bank of India".
ALIASES = {
    "RBI": ["Reserve Bank of India", "Reserve Bank"],
    "NPCI": ["National Payments Corporation of India", "National Payments Corporation"],
    "NIPL": ["NPCI International Payments Limited", "NPCI International Payments", "NPCI International"],
    "NBBL": ["NPCI Bharat BillPay Limited", "NPCI Bharat BillPay"],
    "NBSL": ["NPCI BHIM Services Limited", "NPCI BHIM Services"],
    "NTSL": ["NPCI Tech Solutions Limited", "NPCI Tech Solutions"],
    "SBI": ["State Bank of India"],
    "SEBI": ["Securities and Exchange Board of India"],
    "NHAI": ["National Highways Authority of India"],
    "IMF": ["International Monetary Fund"],
    "BIS": ["Bank for International Settlements"],
    "ECB": ["European Central Bank"],
    "UPI": ["Unified Payments Interface"],
}
_ALIAS_TO = {a.lower(): canon for canon, names in ALIASES.items() for a in names}
_COMPANY_SUFFIX = re.compile(r"[\s,]+(?:Pvt\.?|Private|Ltd\.?|Limited|Inc\.?|plc|Corp\.?|Corporation|LLP)\b\.?",
                             re.I)
_PERSON_ORG_SUFFIX = re.compile(
    r"\s+(?:NPCI|NIPL|RBI|PhonePe|CRED|Cashfree|MobiKwik|Mswipe|Fino|Navi|Payments Council|"
    r"Airtel Payments Bank)$")
_MIN_LEN = 3


@dataclass
class Entity:
    name: str
    kind: str
    aliases: list[str] = field(default_factory=list)


def clean_name(term: str, kind: str) -> str | None:
    """Search keyword -> entity name, or None if the keyword isn't a name."""
    name = term.split(" + ")[0].strip()
    if not name or not name[0].isupper() and not name[0].isdigit():
        return None  # "regional rural bank UPI", "rate cut": topics, not names
    if kind == "person":
        name = _PERSON_ORG_SUFFIX.sub("", name)
        if len(name.split()) > 4:
            return None
    words = name.split()
    # Drop trailing lower-case words ("NPCI circular") and search qualifiers
    # ("Google Pay India", "PhonePe IPO"), but keep "Bank of India".
    while len(words) > 1 and (words[-1].islower() or words[-1] in _TRAILING or words[-1].isdigit()):
        if words[-1] == "India" and words[-2].lower() == "of":
            break
        words.pop()
    name = " ".join(words)
    if len(name) < _MIN_LEN and not name.isupper():
        return None
    return name


class EntityFinder:
    def __init__(self, cfg):
        self.context = {k.lower(): [w.lower() for w in v] for k, v in (cfg.context_required or {}).items()}
        found: dict[str, Entity] = {}

        def add(name: str, kind: str, aliases=()):
            name = _ALIAS_TO.get(name.lower(), name)
            if kind == "person" and _NOT_PEOPLE.search(name):
                kind = "regulator"       # "Finance Minister", "MeitY", "Parliament"
            aliases = [*aliases, *ALIASES.get(name, [])]
            key = name.lower()
            if key not in found:
                found[key] = Entity(name, kind, [])
            for a in aliases:
                if a.lower() != key and a not in found[key].aliases:
                    found[key].aliases.append(a)

        groups = cfg.keywords.get("all") or {}
        for group, kind in ENTITY_GROUPS.items():
            terms = groups.get(group) or []
            if isinstance(terms, dict):
                terms = terms.get("terms") or []
            for term in terms:
                name = clean_name(str(term), kind)
                if name:
                    add(name, kind)
        for name, aliases in cfg.tag_map("entities").items():          # NPCI group companies
            add(name, "npci group", aliases)
        for name, aliases in cfg.business_lines.items():               # NPCI products
            add(name, "npci product", aliases)
        self.entities = list(found.values())
        self.by_name = {e.name.lower(): e for e in self.entities}
        for e in self.entities:
            for a in e.aliases:
                self.by_name.setdefault(a.lower(), e)
        # Two combined patterns, longest names first, so each text is scanned
        # once and "Reserve Bank of India" wins over "Bank of India".
        exact, loose = [], []
        for word in sorted(self.by_name, key=len, reverse=True):
            original = next((w for e in [self.by_name[word]] for w in [e.name, *e.aliases]
                             if w.lower() == word), word)
            (exact if original.isupper() and len(original) <= 5 else loose).append(re.escape(original))
        self._exact = re.compile(rf"(?<![\w&])(?:{'|'.join(exact)})(?![\w&])") if exact else None
        self._loose = re.compile(rf"(?<![\w&])(?:{'|'.join(loose)})(?![\w&])", re.I) if loose else None

    def find(self, text: str) -> list[Entity]:
        """Entities named in the text, in order of first mention."""
        hits: list[tuple[int, int, Entity]] = []
        for pat in (self._exact, self._loose):
            if pat:
                hits.extend((m.start(), m.end(), self.by_name[m.group(0).lower()]) for m in pat.finditer(text))
        hits.sort(key=lambda h: (h[0], -(h[1] - h[0])))
        low = text.lower()
        out: list[Entity] = []
        end = -1
        for s, t, e in hits:
            if s < end:
                continue    # inside a longer name found by the other pattern
            end = t
            words = self.context.get(e.name.lower())
            if words and not any(w in low for w in words):
                continue    # "Visa" without payment words is a travel visa
            if e not in out:
                out.append(e)
        return out

    def resolve(self, name: str) -> Entity | None:
        """A name written by the model -> the known entity, if any."""
        name = _COMPANY_SUFFIX.sub("", " ".join(str(name).split())).strip(" ,.")
        e = self.by_name.get(name.lower())
        if e:
            return e
        found = self.find(name)
        if len(found) == 1 and len(found[0].name) >= 0.6 * len(name):
            return found[0]
        return None
